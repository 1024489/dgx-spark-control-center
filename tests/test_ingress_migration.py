"""固定五配置及旧实现交接基线的持久迁移；仅私有本机文件与Docker读取夹具。"""
import copy
import fcntl
import hashlib
import importlib.util
import json
import os
import subprocess
import stat
from pathlib import Path
import unittest
from unittest.mock import patch

from core.database import canonical
from agents.control_rpc import ControlNode, SCHEMA
from agents.writer_guard import render_wrapper, writer_access
import test_ingress_precheck as precheck
from test_ingress_legacy import SOURCE

PROJECT=Path(__file__).resolve().parents[1]
ID='1234567890abcdef1234567890abcdef'
BOOT=precheck.BOOT
def sha(raw):return hashlib.sha256(raw).hexdigest()
def text(value):return json.dumps(value,ensure_ascii=False,sort_keys=True)


class IngressMigrationTests(unittest.TestCase):
    def setUp(self):
        from agents.ingress_migration import IngressMigration, COMPONENT_FILES
        self.cls=IngressMigration;self.fixture=precheck.IngressPrecheckTests();self.fixture.setUp();self.addCleanup(self.fixture.doCleanups);f=self.fixture
        for name in COMPONENT_FILES:
            path=f.node.component_root/name;path.parent.mkdir(parents=True,exist_ok=True,mode=0o700);path.write_bytes((PROJECT/name).read_bytes());path.chmod(0o600)
        self.component_digest=sha(canonical({name:(PROJECT/name).read_text() for name in COMPONENT_FILES}).encode())
        (f.node.component_root/'release.json').write_text(text(dict(version='0.14.0',digest=self.component_digest)))
        (f.root/'spark_legacy_remote.py').write_bytes(SOURCE)
        guard=(f.node.component_root/'agents/writer_guard.py').read_bytes();(f.root/'remote_agent.py').write_text(render_wrapper('head','head',sha(SOURCE),sha(guard)))
        f.policy['files'].update({name:sha((f.root/name).read_bytes()) for name in ('spark_legacy_remote.py','remote_agent.py')});f.owner='handoff';f.sync()
        record=json.loads((f.state/'takeover.json').read_text());before=dict(record['after'],writer=None,implementation=None,entry=SOURCE.decode())
        manifest=json.loads(before['manifest']);manifest['files'].pop(str(f.root/'spark_legacy_remote.py'));manifest['files'][str(f.root/'remote_agent.py')]=sha(SOURCE);before['manifest']=text(manifest)
        policy=json.loads(before['control_policy']);policy['files'].pop('spark_legacy_remote.py');policy['files']['remote_agent.py']=sha(SOURCE);policy['manifest_sha256']=sha(before['manifest'].encode());before['control_policy']=text(policy)
        reader=json.loads(before['readonly_policy']);reader['files']=dict(policy['files']);before['readonly_policy']=text(reader);record['before']=before
        (f.state/'takeover.json').write_text(text(record));self.original_takeover=(f.state/'takeover.json').read_bytes()
        for item in f.items.values():item['State']['Running']=False
        self.migration=self.cls(f.node,self.component_digest);self.boot=BOOT
        from agents import ingress_control, ingress_migration
        for module in (ingress_control,ingress_migration):
            for name,value in [('read_boot_id',lambda:self.boot),('read_docker_json',f.docker)]:
                p=patch.object(module,name,side_effect=value);p.start();self.addCleanup(p.stop)
        self.plan_path=f.state/'ingress-migration.plan.json';self.active=f.state/'ingress-migration.active.json'
    def preview(self):
        value=self.fixture.node.handle(dict(version=1,id='pre-migration',method='ingress.describe',params={}));self.assertTrue(value['ok'],value);return value['result']
    def prepare(self):
        self.precheck=self.preview();self.prepared=self.migration.prepare(ID,self.precheck['source_sha256'],self.boot);return self.prepared
    def saved(self):return json.loads(self.plan_path.read_text())
    def targets(self):
        f=self.fixture;return dict(f.paths,implementation=f.root/'spark_legacy_remote.py',entry=f.root/'remote_agent.py',manifest=f.root/'manifest.json',readonly_policy=f.reader,control_policy=f.state/'policy.json',takeover=f.state/'takeover.json',writer=f.state/'writer.json')
    def contents(self):return {key:path.read_bytes() for key,path in self.targets().items()}
    def apply(self):return self.migration.apply(ID,self.prepared['plan_sha256'],self.boot)

    def test_prepare_durably_saves_original_whole_group_and_fences_without_file_migration(self):
        before=self.contents();value=self.prepare();self.assertEqual(self.contents(),before);self.assertTrue(self.active.is_file());self.assertEqual(self.plan_path.stat().st_mode&0o777,0o600)
        plan=self.saved();self.assertEqual(plan['before'],{k:v.decode() for k,v in before.items()});self.assertEqual(plan['migration_id'],ID);self.assertEqual(plan['node_id'],'head');self.assertEqual(plan['original_boot'],BOOT)
        self.assertEqual(value['phase'],'prepared');self.assertFalse(value['installed']);self.assertFalse(value['mutations_available']);self.assertFalse((self.fixture.state/'actions.sqlite').exists())
    def test_apply_changes_all_five_configs_and_both_takeover_baselines(self):
        before=self.contents();self.prepare();plan=self.saved();backup=self.plan_path.read_bytes();value=self.apply()
        self.assertEqual(value['phase'],'installed_closed');self.assertTrue(value['installed']);self.assertFalse(self.active.exists());self.assertEqual(self.plan_path.read_bytes(),backup)
        after=self.contents();self.assertEqual(after,{k:v.encode() for k,v in plan['after'].items()})
        for mode in self.fixture.paths:self.assertIn(b'spark-manager-ingress-allow-v1',after[mode]);self.assertNotEqual(after[mode],before[mode])
        takeover=json.loads(after['takeover']);self.assertIn('_spark_ingress_start',takeover['before']['entry']);self.assertIsNone(takeover['before']['implementation']);self.assertEqual(takeover['after']['implementation'],after['implementation'].decode())
        for phase in ('before','after'):
            manifest=json.loads(takeover[phase]['manifest']);policy=json.loads(takeover[phase]['control_policy']);reader=json.loads(takeover[phase]['readonly_policy'])
            self.assertEqual(policy['manifest_sha256'],sha(takeover[phase]['manifest'].encode()));self.assertEqual(policy['files'],reader['files'])
            for mode in ('head','production'):self.assertEqual(manifest['production']['routes'][mode],sha(after['embedding-'+mode]))
        self.assertEqual(json.loads(after['writer'])['owner'],'handoff');self.assertIs(json.loads(after['control_policy'])['enabled'],False)
        for key in ('services_restored','business_verified','runtime_config_confirmed','mutations_available'):self.assertIs(value[key],False)
    def test_same_original_apply_is_idempotent_without_rewriting_files(self):
        self.prepare();self.apply();before={k:(p.stat().st_ino,p.stat().st_mtime_ns) for k,p in self.targets().items()};self.apply();self.assertEqual(before,{k:(p.stat().st_ino,p.stat().st_mtime_ns) for k,p in self.targets().items()})
    def test_each_file_boundary_resumes_original_after_independent_object_reopen(self):
        self.prepare();labels=list(self.saved()['after'])
        for label in labels:
            with self.subTest(label=label):
                self.migration.rollback(ID,self.prepared['plan_sha256'],self.boot)
                self.migration.fault=lambda stage:(_ for _ in ()).throw(InterruptedError(label)) if stage=='after:'+label else None
                with self.assertRaises(InterruptedError):self.apply()
                self.assertTrue(self.active.exists());self.migration=self.cls(self.fixture.node,self.component_digest);self.assertTrue(self.apply()['installed'])
        self.assertEqual(self.plan_path.read_bytes(),canonical(self.saved()).encode())
    def test_explicit_rollback_restores_original_full_group_not_only_current_configs(self):
        before=self.contents();self.prepare();backup=self.plan_path.read_bytes();self.apply();value=self.migration.rollback(ID,self.prepared['plan_sha256'],self.boot)
        self.assertEqual(value['phase'],'rolled_back');self.assertEqual(self.contents(),before);self.assertEqual(self.plan_path.read_bytes(),backup);self.assertFalse(self.active.exists())
    def test_known_staged_file_after_fsync_is_recoverable_but_unknown_file_is_not_overwritten(self):
        self.prepare();self.migration.fault=lambda stage:(_ for _ in ()).throw(InterruptedError()) if stage=='before_replace:qwen' else None
        with self.assertRaises(InterruptedError):self.apply()
        stage=self.fixture.paths['qwen'].with_name('dify-nginx.conf.spark-ingress-next');self.assertTrue(stage.exists());self.migration=self.cls(self.fixture.node,self.component_digest);self.apply();self.assertFalse(stage.exists())
        self.migration.rollback(ID,self.prepared['plan_sha256'],self.boot);stage.write_text('外部未知内容');stage.chmod(0o600)
        with self.assertRaises(ValueError):self.apply()
        self.assertEqual(stage.read_text(),'外部未知内容')
    def test_partial_migration_keeps_legacy_and_manager_and_setup_writers_fenced(self):
        self.prepare()
        for owner in ('manager','legacy'):
            f=self.fixture;original=(f.state/'writer.json').read_bytes();value=json.loads(original);value['owner']=owner;(f.state/'writer.json').write_text(text(value))
            with self.subTest(owner=owner),self.assertRaises(ValueError):
                with writer_access(f.state,'head',f.policy['generation'] if owner=='manager' else None):self.fail('不应取得旧入口写权')
            (f.state/'writer.json').write_bytes(original)
        spec=importlib.util.spec_from_file_location('migration_setup',PROJECT/'scripts/node_setup_remote.py');setup=importlib.util.module_from_spec(spec);spec.loader.exec_module(setup)
        with self.assertRaises(ValueError):setup.restore_writer(self.fixture.home,'head',self.fixture.policy['generation'])
    def test_normal_manager_requires_no_active_migration_even_with_original_pins(self):
        f=self.fixture;f.owner='manager';f.sync();self.active.write_text('{}');self.active.chmod(0o600)
        with self.assertRaises(ValueError):f.node.require_writer()
    def test_stopped_bindings_original_boot_component_and_source_are_required_before_intent(self):
        preview=self.preview();identity=next(iter(self.fixture.items));self.fixture.items[identity]['State']['Running']=True
        with self.assertRaises(ValueError):self.migration.prepare(ID,preview['source_sha256'],self.boot)
        self.assertFalse(self.plan_path.exists());self.fixture.items[identity]['State']['Running']=False
        for proposed,boot in [('f'*64,self.boot),(preview['source_sha256'],'22222222-2222-4222-8222-222222222222')]:
            with self.subTest(boot=boot),self.assertRaises(ValueError):self.migration.prepare(ID,proposed,boot)
        self.assertFalse(self.plan_path.exists())
    def test_group_write_is_reported_but_cannot_be_migrated_or_silently_fixed(self):
        path=self.fixture.paths['qwen'];path.chmod(0o664);preview=self.preview();self.assertTrue(preview['permission_review_required'])
        with self.assertRaises(ValueError):self.migration.prepare(ID,preview['source_sha256'],self.boot)
        self.assertEqual(path.stat().st_mode&0o777,0o664);self.assertFalse(self.plan_path.exists())
    def test_outstanding_original_node_actions_prevent_new_migration(self):
        f=self.fixture
        with f.node.journal().connect(write=True) as db:db.execute('INSERT INTO node_actions VALUES (?,?,?,?)',('original',canonical(dict(kind='power.schedule')),'running',None))
        with self.assertRaises(ValueError):self.prepare()
        self.assertFalse(self.plan_path.exists())
    def test_unknown_external_file_or_permission_change_prevents_resume_and_rollback(self):
        self.prepare();self.apply();path=self.fixture.paths['embedding-head'];path.write_text('foreign')
        for method in (self.migration.apply,self.migration.rollback):
            with self.assertRaises(ValueError):method(ID,self.prepared['plan_sha256'],self.boot)
        self.assertEqual(path.read_text(),'foreign')
    def test_current_boot_must_be_explicit_for_resume_after_host_restart(self):
        self.prepare();old=self.boot;self.boot='22222222-2222-4222-8222-222222222222'
        with self.assertRaises(ValueError):self.migration.apply(ID,self.prepared['plan_sha256'],old)
        self.assertTrue(self.migration.apply(ID,self.prepared['plan_sha256'],self.boot)['installed'])
    def test_container_restart_during_write_leaves_intent_fenced_and_never_claims_installed(self):
        self.prepare();identity=next(iter(self.fixture.items));self.migration.fault=lambda stage:self.fixture.items[identity]['State'].update(Running=True) if stage=='after:qwen' else None
        with self.assertRaises(ValueError):self.apply()
        self.assertTrue(self.active.exists());self.assertFalse(self.migration.status(ID,self.prepared['plan_sha256'])['installed'])
    def test_wrong_id_digest_tampered_backup_or_different_component_never_resumes(self):
        self.prepare();before=self.contents()
        for migration_id,digest in [('a'*32,self.prepared['plan_sha256']),(ID,'f'*64)]:
            with self.subTest(id=migration_id),self.assertRaises(ValueError):self.migration.apply(migration_id,digest,self.boot)
        damaged=self.saved();damaged['after']['qwen']='arbitrary';self.plan_path.write_text(canonical(damaged))
        with self.assertRaises(ValueError):self.apply()
        self.assertEqual(self.contents(),before)
    def test_completed_rebased_takeover_can_unprepare_without_restoring_incompatible_old_code(self):
        self.prepare();self.apply();spec=importlib.util.spec_from_file_location('migration_handback',PROJECT/'scripts/node_setup_remote.py');setup=importlib.util.module_from_spec(spec);spec.loader.exec_module(setup)
        self.assertEqual(len(setup.control_files('0.14.0')),29)
        base=self.fixture.home/'.local/share/sparkmanager-control';base.mkdir(parents=True,mode=0o700);(base/'current').symlink_to(self.fixture.node.component_root)
        def caps(args,**kwargs):
            request=json.loads(kwargs['input']);policy=json.loads((self.fixture.state/'policy.json').read_text());owner=json.loads((self.fixture.state/'writer.json').read_text())
            return subprocess.CompletedProcess(args,0,text(dict(version=1,id=request['id'],ok=True,result=dict(node_id='head',generation=policy['generation'],enabled=policy['enabled'],component_version='0.14.0',component_digest=self.component_digest,writer=dict(prepared=True,owner=owner['owner'],generation=policy['generation'])))),'')
        setup.transition_writer(self.fixture.home,'head',self.fixture.policy['generation'],self.component_digest,'handoff','legacy',caps)
        value=setup.restore_writer(self.fixture.home,'head',self.fixture.policy['generation']);self.assertTrue(value['restored']);self.assertIn('_spark_ingress_start',(self.fixture.root/'remote_agent.py').read_text());self.assertFalse((self.fixture.root/'spark_legacy_remote.py').exists())
        manifest=json.loads((self.fixture.root/'manifest.json').read_text())
        for name,digest in manifest['files'].items():self.assertEqual(sha(Path(name).read_bytes()),digest)
        self.assertIn(b'spark-manager-ingress-allow-v1',self.fixture.paths['embedding-production'].read_bytes())
    def test_readable_business_file_keeps_0644_mode_and_known_staged_write_can_resume(self):
        path=self.fixture.paths['qwen'];path.chmod(0o644);self.prepare();self.migration.fault=lambda stage:(_ for _ in ()).throw(InterruptedError()) if stage=='before_replace:qwen' else None
        with self.assertRaises(InterruptedError):self.apply()
        self.migration=self.cls(self.fixture.node,self.component_digest);self.apply();self.assertEqual(path.stat().st_mode&0o777,0o644)
    def test_busy_original_locks_cannot_prepare_or_write_any_source(self):
        preview=self.preview();before=self.contents()
        for name in ('operation.lock','writer.lock'):
            with (self.fixture.state/name).open('r') as stream:
                fcntl.flock(stream,fcntl.LOCK_EX|fcntl.LOCK_NB)
                with self.assertRaises(ValueError):self.migration.prepare(ID,preview['source_sha256'],self.boot)
        self.assertEqual(self.contents(),before);self.assertFalse(self.plan_path.exists())
    def test_reopen_must_retry_directory_fsync_after_rename_before_clearing_fence(self):
        self.prepare();directory=self.fixture.paths['qwen'].parent.stat();original=os.fsync;seen=[]
        def fail(descriptor):
            info=os.fstat(descriptor)
            if (info.st_dev,info.st_ino)==(directory.st_dev,directory.st_ino):seen.append(True);raise OSError('隔离目录落盘失败')
            return original(descriptor)
        with patch('os.fsync',side_effect=fail):
            with self.assertRaises(OSError):self.apply()
            self.assertTrue(self.active.exists());self.migration=self.cls(self.fixture.node,self.component_digest)
            with self.assertRaises(OSError):self.apply()
            self.assertTrue(self.active.exists());self.assertGreaterEqual(len(seen),2)
        self.assertTrue(self.apply()['installed'])
    def test_reverse_rollback_cleans_known_forward_stage_before_releasing_fence(self):
        self.prepare();self.migration.fault=lambda stage:(_ for _ in ()).throw(InterruptedError()) if stage=='before_replace:qwen' else None
        with self.assertRaises(InterruptedError):self.apply()
        stage=self.fixture.paths['qwen'].with_name('dify-nginx.conf.spark-ingress-next');self.assertTrue(stage.exists())
        self.migration=self.cls(self.fixture.node,self.component_digest);self.migration.rollback(ID,self.prepared['plan_sha256'],self.boot);self.assertFalse(stage.exists());self.assertFalse(self.active.exists())
    def test_unknown_stage_beside_already_completed_destination_is_never_ignored(self):
        self.prepare();self.apply();stage=self.fixture.paths['qwen'].with_name('dify-nginx.conf.spark-ingress-next');stage.write_text('外部暂存');stage.chmod(0o600)
        with self.assertRaises(ValueError):self.apply()
        self.assertEqual(stage.read_text(),'外部暂存')
    def test_failed_active_unlink_directory_sync_keeps_original_fence_for_explicit_retry(self):
        self.prepare();original=os.fsync;state=self.fixture.state.stat()
        def fail(descriptor):
            info=os.fstat(descriptor)
            if (info.st_dev,info.st_ino)==(state.st_dev,state.st_ino) and not self.active.exists():raise OSError('隔离取消fence目录同步失败')
            return original(descriptor)
        with patch('os.fsync',side_effect=fail):
            with self.assertRaises(OSError):self.apply()
        self.assertTrue(self.active.exists());self.migration=self.cls(self.fixture.node,self.component_digest);self.assertTrue(self.apply()['installed'])
    def test_status_does_not_claim_verified_current_group_after_permission_drift(self):
        self.prepare();self.apply();self.fixture.paths['qwen'].chmod(0o664)
        self.assertFalse(self.migration.status(ID,self.prepared['plan_sha256'])['installed'])
    def test_large_settled_node_history_is_not_loaded_as_a_small_configuration_file(self):
        with self.fixture.node.journal().connect(write=True) as connection:
            connection.execute('CREATE TABLE historical_notes(body TEXT)');connection.execute('INSERT INTO historical_notes VALUES (?)',('x'*(1024*1024),))
        self.assertTrue(self.prepare()['phase']=='prepared')
    def test_before_bytes_cannot_adopt_a_late_edit_after_the_approved_source_snapshot(self):
        preview=self.preview();path=self.fixture.paths['qwen'];before=path.read_bytes();original=self.migration.read;changed=[]
        def read(target,**kwargs):
            if target==path and not changed:path.write_bytes(before+b'# late external edit\n');changed.append(True)
            return original(target,**kwargs)
        with patch.object(self.migration,'read',side_effect=read):
            with self.assertRaises(ValueError):self.migration.prepare(ID,preview['source_sha256'],self.boot)
        self.assertEqual(changed,[True]);self.assertFalse(self.plan_path.exists());self.assertFalse(self.active.exists());self.assertEqual(path.read_bytes(),before+b'# late external edit\n')
    def test_original_group_read_boundary_is_saved_and_preserved_in_both_directions(self):
        path=self.fixture.paths['qwen'];groups=[gid for gid in os.getgroups() if gid!=path.parent.stat().st_gid];gid=groups[0] if groups else os.getegid();os.chown(path,-1,gid);path.chmod(0o640)
        self.prepare();self.assertEqual(self.saved()['gids']['qwen'],gid);original=os.fchown
        with patch('os.fchown',wraps=original) as chown:
            self.apply();self.assertEqual(path.stat().st_gid,gid);self.assertEqual(path.stat().st_mode&0o777,0o640)
            self.migration.rollback(ID,self.prepared['plan_sha256'],self.boot);self.assertEqual(path.stat().st_gid,gid);self.assertTrue(any(call.args[1:]==(-1,gid) for call in chown.call_args_list))
    def test_two_consecutive_sync_failures_leave_metadata_stage_fenced_not_installed(self):
        self.prepare();original=os.fsync;state=self.fixture.state.stat();failed=[];stage=self.active.with_name(self.active.name+'.spark-ingress-next')
        def fail(descriptor):
            info=os.fstat(descriptor)
            if (info.st_dev,info.st_ino)==(state.st_dev,state.st_ino) and not self.active.exists():failed.append(True);raise OSError('隔离清标记同步失败')
            if failed and stat.S_ISREG(info.st_mode) and stage.exists() and (info.st_dev,info.st_ino)==(stage.stat().st_dev,stage.stat().st_ino):raise OSError('隔离重留标记文件同步失败')
            return original(descriptor)
        with patch('os.fsync',side_effect=fail):
            with self.assertRaises(OSError):self.apply()
        self.assertFalse(self.active.exists());self.assertTrue(stage.exists());self.assertFalse(self.migration.status(ID,self.prepared['plan_sha256'])['installed'])
        self.migration=self.cls(self.fixture.node,self.component_digest);self.assertTrue(self.apply()['installed']);self.assertFalse(stage.exists())
    def test_metadata_only_stage_fences_manager_legacy_and_setup_without_opening_it(self):
        f=self.fixture;f.owner='manager';f.sync();spec=importlib.util.spec_from_file_location('metadata_fence_setup',PROJECT/'scripts/node_setup_remote.py');setup=importlib.util.module_from_spec(spec);spec.loader.exec_module(setup)
        for name in ('ingress-migration.active.json.spark-ingress-next','ingress-migration.plan.json.spark-ingress-next'):
            path=f.state/name;path.write_text('{}');path.chmod(0o600)
            with self.subTest(name=name):
                with self.assertRaises(ValueError):f.node.require_writer()
                with self.assertRaises(ValueError):
                    with writer_access(f.state,'head',f.policy['generation']):self.fail('元数据暂存不能放行写入')
                with self.assertRaises(ValueError):setup.writer_context(f.home,'head',f.policy['generation'],allow_enabled=True)
            path.unlink()
    def test_rebased_legacy_unprepare_also_keeps_original_group_permissions(self):
        path=self.fixture.root/'remote_agent.py';groups=[gid for gid in os.getgroups() if gid!=path.parent.stat().st_gid];gid=groups[0] if groups else os.getegid();os.chown(path,-1,gid);path.chmod(0o640)
        self.prepare();self.apply();record=json.loads((self.fixture.state/'takeover.json').read_text());self.assertEqual(record['gids']['entry'],gid)
        spec=importlib.util.spec_from_file_location('group_handback_setup',PROJECT/'scripts/node_setup_remote.py');setup=importlib.util.module_from_spec(spec);spec.loader.exec_module(setup)
        base=self.fixture.home/'.local/share/sparkmanager-control';base.mkdir(parents=True,mode=0o700);(base/'current').symlink_to(self.fixture.node.component_root)
        def caps(args,**kwargs):
            request=json.loads(kwargs['input']);policy=json.loads((self.fixture.state/'policy.json').read_text());owner=json.loads((self.fixture.state/'writer.json').read_text())
            return subprocess.CompletedProcess(args,0,text(dict(version=1,id=request['id'],ok=True,result=dict(node_id='head',generation=policy['generation'],enabled=policy['enabled'],component_version='0.14.0',component_digest=self.component_digest,writer=dict(prepared=True,owner=owner['owner'],generation=policy['generation'])))),'')
        setup.transition_writer(self.fixture.home,'head',self.fixture.policy['generation'],self.component_digest,'handoff','legacy',caps)
        replace=os.replace
        def interrupt(source,target,*args,**kwargs):
            if Path(source)==path.with_name(path.name+'.next') and Path(target)==path:raise InterruptedError('隔离entry归还重命名前中断')
            return replace(source,target,*args,**kwargs)
        with patch.object(setup.os,'replace',side_effect=interrupt):
            with self.assertRaises(InterruptedError):setup.restore_writer(self.fixture.home,'head',self.fixture.policy['generation'])
        self.assertEqual(path.with_name(path.name+'.next').stat().st_mode&0o777,0o600)
        setup.restore_writer(self.fixture.home,'head',self.fixture.policy['generation']);self.assertEqual(path.stat().st_gid,gid);self.assertEqual(path.stat().st_mode&0o777,0o640);self.assertFalse(path.with_name(path.name+'.next').exists())
