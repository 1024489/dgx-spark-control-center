"""完整入口迁移来源的只读Node预检查；Docker与boot是夹具。"""
import copy
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from agents.control_rpc import ControlNode
from writer_fixture import prepare_writer
from test_ingress_gates import configuration

BOOT='11111111-1111-4111-8111-111111111111'


def sha(raw):return hashlib.sha256(raw).hexdigest()
def text(value):return json.dumps(value,ensure_ascii=False,sort_keys=True)


class IngressPrecheckTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.home=Path(self.temp.name).resolve()
        self.root=self.home/'spark-mode';self.root.mkdir(mode=0o700)
        self.state=self.home/'.local/state/sparkmanager-control';self.state.mkdir(parents=True,mode=0o700)
        self.reader=self.home/'.local/state/sparkmanager-node/policy.json';self.reader.parent.mkdir(parents=True,mode=0o700)
        self.paths={'qwen':self.home/'vllm-spark/dify-nginx.conf','deepseek':self.home/'deepseek-dify-20261024/deepseek-nginx.conf',
                    'embedding':self.root/'production/nginx/active.conf','embedding-head':self.root/'production/route-head.conf','embedding-production':self.root/'production/route-production.conf'}
        for label,path in self.paths.items():
            path.parent.mkdir(parents=True,exist_ok=True,mode=0o700);path.write_bytes(configuration('embedding' if label.startswith('embedding') else label)+(b'# production\n' if label=='embedding-production' else b''));path.chmod(0o600)
        self.main=self.root/'production/nginx/nginx.conf';self.main.write_text('events {}\nhttp {\n  include /config/active.conf;\n}\n')
        names=('remote_agent.py','resources.py','production_routes.py','power_control.py')
        for name in names:(self.root/name).write_text('# fixture-private-source\n')
        self.items={};containers={}
        for index,(label,name) in enumerate((('qwen','spark-vllm-dify-proxy'),('deepseek','spark-deepseek-dify-proxy'),('embedding','spark-production-router')),1):
            source=self.paths[label] if label!='embedding' else self.main.parent
            destination='/etc/nginx/conf.d/default.conf' if label!='embedding' else '/config'
            item=dict(Id=str(index)*64,Name='/'+name,Image='sha256:'+'a'*64,Config=dict(Image='fixture'),HostConfig=dict(RestartPolicy=dict(Name='unless-stopped',MaximumRetryCount=0)),State=dict(Running=True,Paused=False,Restarting=False),Mounts=[dict(Type='bind',Source=str(source),Destination=destination,RW=False)])
            self.items[item['Id']]=item;containers[name]=dict(id=item['Id'],image=item['Image'],config_sha256=sha(json.dumps([item['Config'],item['HostConfig']],sort_keys=True).encode()))
        self.manifest=dict(role='head',containers=containers,files={},production=dict(routes={}))
        self.policy=dict(version=1,node_id='head',role='head',legacy_root=str(self.root),files={name:sha((self.root/name).read_bytes()) for name in names},manifest_sha256='a'*64,generation='ingress-generation',enabled=False)
        self.reader_value=dict(version=1,node_id='head',kind='spark',legacy_root=str(self.root),files=dict(self.policy['files']),observers={})
        prepare_writer(self.policy,self.state)
        self.owner='manager';self.calls=[];self.hook=lambda count:None;self.sync()
        for name in ('operation.lock','writer.lock'):(self.state/name).touch(mode=0o600)
        self.node=ControlNode(self.policy,self.state,runner=lambda *_a,**_k:self.fail('预检查不应启动子进程'))
        self.node.component_root=self.home/'component';self.node.component_root.mkdir();(self.node.component_root/'release.json').write_text(text(dict(version='0.13.0',digest='c'*64)))
        (self.node.component_root/'release.json').chmod(0o600)
        from agents import writer_guard
        (self.node.component_root/'agents').mkdir();(self.node.component_root/'agents/writer_guard.py').write_bytes(Path(writer_guard.__file__).read_bytes())
        (self.node.component_root/'agents/writer_guard.py').chmod(0o600)

    def sync(self):
        self.policy['enabled']=self.owner=='manager'
        for path in [*self.paths.values(),self.main,*[self.root/name for name in self.policy['files']]]:
            if path!=self.paths['embedding']:self.manifest['files'][str(path)]=sha(path.read_bytes())
        self.manifest['production']['routes']={mode:sha(self.paths['embedding-'+mode].read_bytes()) for mode in ('head','production')}
        manifest=text(self.manifest);(self.root/'manifest.json').write_text(manifest)
        self.policy['manifest_sha256']=sha(manifest.encode());self.reader_value['files']=dict(self.policy['files']);self.reader.write_text(text(self.reader_value));self.reader.chmod(0o600)
        base=dict(self.policy,enabled=False);owner=dict(version=1,node_id='head',generation=self.policy['generation'],owner='legacy')
        after=dict(writer=text(owner),entry=(self.root/'remote_agent.py').read_text(),implementation=(self.root/'spark_legacy_remote.py').read_text(),manifest=manifest,readonly_policy=self.reader.read_text(),control_policy=text(base))
        before=dict(after,writer=None,implementation=None)
        record=dict(version=1,node_id='head',generation=self.policy['generation'],role='head',phase='prepared',before=before,after=after,modes={name:0o600 for name in after})
        (self.state/'takeover.json').write_text(text(record));(self.state/'takeover.json').chmod(0o600)
        (self.state/'writer.json').write_text(text(dict(owner,owner=self.owner)));(self.state/'writer.json').chmod(0o600)
        (self.state/'policy.json').write_text(text(self.policy));(self.state/'policy.json').chmod(0o600)
        if hasattr(self,'node'):self.node.policy=dict(self.policy)

    def docker(self,kind,identity,**kwargs):
        self.assertEqual(kind,'container');self.calls.append(identity);self.hook(len(self.calls));return copy.deepcopy(self.items[identity])

    def call(self,params=None):
        from agents import ingress_control
        with patch.object(ingress_control,'read_boot_id',return_value=BOOT),patch.object(ingress_control,'read_docker_json',side_effect=self.docker):
            return self.node.handle(dict(version=1,id='ingress-preview',method='ingress.describe',params={} if params is None else params))

    def test_complete_five_sources_and_three_bindings_without_any_write(self):
        before={p:p.read_bytes() for p in self.home.rglob('*') if p.is_file()};value=self.call();self.assertTrue(value['ok'],value);result=value['result']
        self.assertEqual(set(result['configurations']),set(self.paths));self.assertEqual(set(result['containers']),{'qwen','deepseek','embedding'})
        self.assertEqual(result['active_mode'],'head');self.assertEqual(result['boot_id'],BOOT);self.assertEqual(len(self.calls),6)
        self.assertEqual(result['component_version'],'0.13.0');self.assertEqual(len(result['source_sha256']),64)
        for key in ('mutations_available','migration_ready','installed','services_restored','business_verified','runtime_config_confirmed'):self.assertIs(result[key],False)
        self.assertEqual({p:p.read_bytes() for p in self.home.rglob('*') if p.is_file()},before);self.assertFalse((self.state/'actions.sqlite').exists())
        self.assertNotIn('fixture-private-source',json.dumps(result));self.assertNotIn(str(self.home),json.dumps(result))

    def test_closed_legacy_or_stable_handoff_can_read_but_cannot_execute(self):
        for owner in ('legacy','handoff'):
            self.owner=owner;self.sync()
            with self.subTest(owner=owner):value=self.call();self.assertTrue(value['ok'],value);self.assertFalse(value['result']['mutations_available']);self.assertEqual(value['result']['writer']['owner'],owner)

    def test_unknown_fields_roles_and_open_action_are_rejected(self):
        self.assertFalse(self.call(dict(path='/elsewhere'))['ok'])
        self.node.policy['role']='worker';self.assertFalse(self.call()['ok'])
        self.assertFalse(self.node.handle(dict(version=1,id='no-write',method='ingress.migrate',params={}))['ok'])

    def test_unregistered_changed_or_missing_source_rejected(self):
        for label in ('qwen','embedding-head','embedding-production'):
            path=self.paths[label];raw=path.read_bytes();path.write_bytes(raw+b'# changed\n')
            with self.subTest(label=label):self.assertFalse(self.call()['ok'])
            path.write_bytes(raw)
        self.paths['embedding-head'].unlink();self.assertFalse(self.call()['ok'])

    def test_active_route_must_be_exact_known_template(self):
        self.paths['embedding'].write_bytes(configuration('embedding')+b'# unknown active\n');self.assertFalse(self.call()['ok'])

    def test_main_include_and_registered_dependency_are_bound(self):
        self.main.write_text('events {}\nhttp { include /other.conf; }\n');self.sync();self.assertFalse(self.call()['ok'])
        self.main.write_text('events {}\nhttp {\n include /config/active.conf;\n}\n');self.sync()
        path=self.home/'other-protected';path.write_text('registered');self.manifest['files'][str(path)]=sha(path.read_bytes());self.sync();path.write_text('changed');self.assertFalse(self.call()['ok'])

    def test_writer_takeover_and_reader_mismatch_are_rejected(self):
        for name in ('writer.json','takeover.json'):
            path=self.state/name;raw=path.read_bytes();value=json.loads(raw);value['generation']='other';path.write_text(text(value))
            with self.subTest(name=name):self.assertFalse(self.call()['ok'])
            path.write_bytes(raw)
        self.reader.write_text(text(dict(self.reader_value,files={})));self.assertFalse(self.call()['ok'])

    def test_partial_handoff_never_looks_like_stable_scope(self):
        owner=json.loads((self.state/'writer.json').read_text());(self.state/'writer.json').write_text(text(dict(owner,owner='handoff')))
        self.assertFalse(self.call()['ok'])

    def test_leaf_parent_links_fifo_and_foreign_file_permissions_are_rejected(self):
        path=self.paths['qwen'];raw=path.read_bytes();target=self.home/'target.conf';target.write_bytes(raw);path.unlink();path.symlink_to(target)
        self.assertFalse(self.call()['ok']);path.unlink();os.mkfifo(path);self.assertFalse(self.call()['ok']);path.unlink();path.write_bytes(raw);path.chmod(0o666);self.assertFalse(self.call()['ok']);path.chmod(0o600)
        parent=path.parent;saved=parent.with_name('saved');parent.rename(saved);parent.symlink_to(saved,target_is_directory=True);self.assertFalse(self.call()['ok'])

    def test_known_pending_file_or_busy_writer_lock_is_not_a_clean_preview(self):
        for path in (self.paths['qwen'].with_name('dify-nginx.conf.next'),(self.root/'manifest.json').with_name('manifest.json.next'),self.state/'takeover.json.next'):
            path.write_text('pending')
            with self.subTest(name=path.name):self.assertFalse(self.call()['ok'])
            path.unlink()
        with (self.state/'writer.lock').open('r') as stream:
            fcntl.flock(stream,fcntl.LOCK_EX|fcntl.LOCK_NB);self.assertFalse(self.call()['ok'])

    def test_container_identity_restart_or_mount_mismatch_is_not_adopted(self):
        identity=next(iter(self.items));item=self.items[identity]
        for key,change in (('Image','sha256:'+'b'*64),('Mounts',[dict(Type='bind',Source='/other',Destination='/etc/nginx/conf.d/default.conf',RW=False)]),('Mounts',[dict(item['Mounts'][0],RW=True)]),('HostConfig',dict(RestartPolicy=dict(Name='always',MaximumRetryCount=0)))):
            previous=copy.deepcopy(item[key]);item[key]=change
            with self.subTest(key=key,change=change):self.assertFalse(self.call()['ok'])
            item[key]=previous

    def test_late_source_or_writer_changes_during_docker_reads_are_rejected(self):
        raw=self.paths['qwen'].read_bytes();self.hook=lambda count:self.paths['qwen'].write_bytes(raw+b'# late\n') if count==6 else None
        self.assertFalse(self.call()['ok']);self.paths['qwen'].write_bytes(raw);self.calls=[]
        self.hook=lambda count:(self.state/'writer.json').write_text('null') if count==6 else None;self.assertFalse(self.call()['ok'])

    def test_boot_change_is_not_reported_as_stable(self):
        from agents import ingress_control
        with patch.object(ingress_control,'read_boot_id',side_effect=[BOOT,'22222222-2222-4222-8222-222222222222']),patch.object(ingress_control,'read_docker_json',side_effect=self.docker):
            value=self.node.handle(dict(version=1,id='boot-drift',method='ingress.describe',params={}));self.assertFalse(value['ok'])

    def test_fifo_locks_manifest_and_legacy_source_are_bounded_in_real_process(self):
        for target in ('operation.lock','writer.lock','manifest','source'):
            with self.subTest(target=target):
                code=('import sys,tempfile,os\nfrom pathlib import Path\nsys.path[:0]='+repr([str(Path(__file__).resolve().parents[1]),str(Path(__file__).resolve().parent)])+'\n'
                      'tempfile.tempdir='+repr(str(self.home))+'\nfrom test_ingress_precheck import IngressPrecheckTests\n'
                      'case=IngressPrecheckTests();case.setUp()\ntry:\n'
                      ' target='+repr(target)+'\n p=case.root/"manifest.json" if target=="manifest" else case.root/"resources.py" if target=="source" else case.state/target\n'
                      ' p.unlink();os.mkfifo(p)\n value=case.call();assert value["ok"] is False,value\n assert not (case.state/"actions.sqlite").exists()\n print("bounded-rejection")\n'
                      'finally:case.doCleanups()\n')
                result=subprocess.run([sys.executable,'-I','-B','-c',code],capture_output=True,text=True,timeout=2)
                self.assertEqual(result.returncode,0,result.stderr);self.assertEqual(result.stdout.strip(),'bounded-rejection')

    def test_precheck_never_uses_unbounded_legacy_pin_or_owner_readers(self):
        with patch.object(self.node,'check_pins',side_effect=AssertionError('不能无界读来源')),patch.object(self.node,'writer_state',side_effect=AssertionError('不能无界读归属')):
            value=self.call();self.assertTrue(value['ok'],value)

    def test_writable_home_root_is_not_a_verified_source_anchor(self):
        self.home.chmod(0o777)
        try:self.assertFalse(self.call()['ok'])
        finally:self.home.chmod(0o700)

    def test_escaped_extra_main_include_is_not_a_complete_source_group(self):
        self.main.write_text('events {}\nhttp {\n include /config/active.conf;\n incl\\ude /config/extra.conf;\n}\n');self.sync()
        self.assertFalse(self.call()['ok'])

    def test_unknown_image_identity_and_boolean_takeover_version_are_refused(self):
        identity=next(iter(self.items));self.items[identity]['Image']=None
        self.manifest['containers']['spark-vllm-dify-proxy']['image']=None;self.sync();self.assertFalse(self.call()['ok'])
        self.items[identity]['Image']='sha256:'+'a'*64;self.manifest['containers']['spark-vllm-dify-proxy']['image']=self.items[identity]['Image'];self.sync()
        path=self.state/'takeover.json';value=json.loads(path.read_text());value['version']=True;path.write_text(text(value));self.assertFalse(self.call()['ok'])

    def test_writer_and_guard_metadata_keep_the_real_private_permission_contract(self):
        for path,mode in ((self.state/'writer.json',0o644),(self.state,0o755),(self.reader,0o644),(self.state/'takeover.json',0o644)):
            previous=path.stat().st_mode&0o777;path.chmod(mode)
            try:
                with self.subTest(path=path.name):self.assertFalse(self.call()['ok'])
            finally:path.chmod(previous)

    def test_boolean_writer_version_cannot_become_prepared_by_matching_baseline(self):
        path=self.state/'takeover.json';record=json.loads(path.read_text());owner=json.loads(record['after']['writer']);owner['version']=True;record['after']['writer']=text(owner);path.write_text(text(record))
        (self.state/'writer.json').write_text(text(dict(owner,owner='manager')))
        self.assertFalse(self.call()['ok'])

    def test_existing_group_writable_business_source_is_reported_without_permission_change(self):
        path=self.root/'manifest.json';path.chmod(0o664);value=self.call();self.assertTrue(value['ok'],value)
        self.assertIs(value['result']['permission_review_required'],True);self.assertIs(value['result']['source_write_guards_satisfied'],False)
        self.assertFalse(value['result']['migration_ready']);self.assertEqual(path.stat().st_mode&0o777,0o664)

    def test_group_writable_business_directory_is_reported_without_becoming_ready(self):
        self.paths['qwen'].parent.chmod(0o775);value=self.call();self.assertTrue(value['ok'],value)
        self.assertTrue(value['result']['permission_review_required']);self.assertFalse(value['result']['mutations_available'])

    def test_permission_evidence_changes_source_fingerprint_even_with_same_bytes(self):
        path=self.paths['qwen'];path.chmod(0o600);first=self.call();self.assertTrue(first['ok'],first)
        path.chmod(0o644);second=self.call();self.assertTrue(second['ok'],second)
        self.assertNotEqual(first['result']['source_sha256'],second['result']['source_sha256'])
        self.assertFalse(second['result']['permission_review_required']);self.assertTrue(second['result']['source_write_guards_satisfied'])

    def test_component_guard_and_release_metadata_still_require_private_files(self):
        for path in (self.node.component_root/'release.json',self.node.component_root/'agents/writer_guard.py'):
            path.chmod(0o644)
            try:
                with self.subTest(path=path.name):self.assertFalse(self.call()['ok'])
            finally:path.chmod(0o600)
