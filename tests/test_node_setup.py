"""节点组件安装范围、独立只读身份与原授权保留合约。"""
import hashlib
import contextlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from pathlib import Path

spec = importlib.util.spec_from_file_location('node_setup', Path(__file__).resolve().parents[1] / 'scripts/node_setup_remote.py')
setup = importlib.util.module_from_spec(spec); spec.loader.exec_module(setup)


class NodeSetupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.calls = []
        self.policy = {'node_id': 'worker'}
        files = {'agents/node_rpc.py': '# 节点只读入口\n', 'agents/readonly_probe.py': '# 资源探针\n'}
        encoded = json.dumps(files, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()
        self.bundle = {'version': '0.3.0', 'files': files, 'digest': hashlib.sha256(encoded).hexdigest(), 'policy': self.policy}
        self.public = 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMTEzQ40H4YTQxKE4sMEXV8RV2RSxowpcGZ1tqrLhGQz sparkmanager-readonly'

    def runner(self, args, **kwargs):
        self.calls.append((args, kwargs))
        response = {'version': 1, 'ok': True, 'result': {'node_id': 'worker', 'online': True, 'services': {}}}
        return subprocess.CompletedProcess(args, 0, json.dumps(response), '')

    def test_install_only_node_files_and_verify_fixed_status(self):
        receipt = setup.install_node(self.bundle, self.home, run=self.runner)
        base = self.home / '.local/share/sparkmanager-node'
        self.assertTrue((base / 'current').is_symlink())
        self.assertEqual(receipt['node_id'], 'worker')
        self.assertFalse((self.home / '.config/systemd/user/spark-manager.service').exists())
        self.assertTrue(all(c[0][0] != 'systemctl' for c in self.calls))
        self.assertEqual(json.loads(self.calls[-1][1]['input'])['method'], 'status')
        self.assertEqual((self.home / '.local/state/sparkmanager-node/policy.json').stat().st_mode & 0o777, 0o600)
        setup.install_node(self.bundle, self.home, run=self.runner)

    def test_inventory_node_release_requires_its_fixed_module_and_accepts_no_other_file(self):
        bundle=dict(self.bundle,version='0.4.0')
        with self.assertRaises(ValueError): setup.install_node(bundle,self.home,run=self.runner)
        files=dict(self.bundle['files'],**{'agents/model_inventory.py':'# 模型资产只读投影\n'})
        bundle.update(files=files,digest=hashlib.sha256(json.dumps(files,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest())
        self.assertTrue(setup.install_node(bundle,self.home,run=self.runner)['readonly'])

    def test_weight_reader_release_requires_its_exact_fixed_module(self):
        files = dict(self.bundle['files'], **{'agents/model_inventory.py':'# 固定模型清单\n'})
        bundle = dict(self.bundle,version='0.7.0',files=files,digest=hashlib.sha256(json.dumps(files,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest())
        with self.assertRaises(ValueError): setup.install_node(bundle,self.home,run=self.runner)
        files['agents/weight_files.py']='# 固定权重清单与读取\n'
        bundle['digest']=hashlib.sha256(json.dumps(files,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
        self.assertTrue(setup.install_node(bundle,self.home,run=self.runner)['readonly'])

    def test_real_inventory_release_imports_all_modules_and_keeps_device_actions_absent(self):
        root=Path(__file__).resolve().parents[1]; legacy=self.home/'spark-mode'; legacy.mkdir()
        legacy.joinpath('remote_agent.py').write_text("import json\nprint(json.dumps({'files_match':True,'containers':{'model':{'running':False,'identity_matches':True}},'engines':{},'memory':{}}))\n")
        for name in ('resources.py','production_routes.py','power_control.py'): legacy.joinpath(name).write_text('# 固定只读夹具\n')
        legacy.joinpath('manifest.json').write_text('{"containers":{}}')
        policy={'version':1,'node_id':'head','kind':'spark','legacy_root':str(legacy),'observers':{},
            'files':{path.name:hashlib.sha256(path.read_bytes()).hexdigest() for path in legacy.glob('*.py')}}
        models=self.home.resolve()/'models';models.mkdir();(models/'weight').write_bytes(b'local-weights')
        policy['storage_roots']=setup.discover_storage_roots({'models':dict(category='model_weights',path=str(models))})['roots']
        files={name:(root/name).read_text() for name in ('agents/node_rpc.py','agents/readonly_probe.py','agents/model_inventory.py','agents/weight_files.py','agents/model_runtime.py','agents/storage_inventory.py','agents/system_inventory.py','core/__init__.py','core/system_versions.py')}
        bundle={'version':'0.11.1','files':files,'policy':policy,'digest':hashlib.sha256(json.dumps(files,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()}
        def run(command,**kwargs): return subprocess.run(command,env=dict(os.environ,HOME=str(self.home)),**kwargs)
        self.assertTrue(setup.install_node(bundle,self.home,run=run)['readonly'])
        entry=self.home/'.local/share/sparkmanager-node/current/spark_node.py'
        result=run([sys.executable,'-B',str(entry)],input=json.dumps({'version':1,'method':'inventory','params':{}}),capture_output=True,text=True,timeout=10)
        self.assertEqual(result.returncode,0,result.stderr)
        value=json.loads(result.stdout); self.assertTrue(value['ok'],value); self.assertEqual(value['result']['assets'],{})
        program="import sys;sys.path.insert(0,sys.argv[1]);from agents import storage_inventory;storage_inventory.read_docker_usage=lambda **kw:dict(LayersSize=0,Images=[]);from agents.node_rpc import main;main()"
        storage=run([sys.executable,'-I','-B','-c',program,str(entry.parent)],input=json.dumps({'version':1,'method':'storage.inventory','params':{}}),capture_output=True,text=True,timeout=10)
        self.assertEqual(storage.returncode,0,storage.stderr);report=json.loads(storage.stdout);self.assertTrue(report['ok'],report)
        self.assertEqual(report['result']['storage']['categories']['model_weights']['observed_logical_bytes'],len(b'local-weights'));self.assertNotIn('local-weights',storage.stdout)
        self.assertFalse((self.home/'.local/state/sparkmanager-control').exists())

    def test_runtime_release_requires_its_own_fixed_module(self):
        files=dict(self.bundle['files'],**{'agents/model_inventory.py':'# 固定清单\n','agents/weight_files.py':'# 固定读取\n'})
        bundle=dict(self.bundle,version='0.8.0',files=files,digest=hashlib.sha256(json.dumps(files,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest())
        with self.assertRaises(ValueError): setup.install_node(bundle,self.home,run=self.runner)
        files['agents/model_runtime.py']='# 固定运行时元数据\n'
        bundle['digest']=hashlib.sha256(json.dumps(files,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()
        self.assertTrue(setup.install_node(bundle,self.home,run=self.runner)['readonly'])

    def test_storage_release_requires_its_exact_fixed_module(self):
        files=dict(self.bundle['files'],**{name:'# 固定节点模块\n' for name in ['agents/model_inventory.py','agents/weight_files.py','agents/model_runtime.py']})
        bundle=dict(self.bundle,version='0.10.0',files=files,digest=hashlib.sha256(json.dumps(files,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest())
        with self.assertRaises(ValueError):setup.install_node(bundle,self.home,run=self.runner)
        files['agents/storage_inventory.py']='# 登记目录容量\n';bundle['digest']=hashlib.sha256(json.dumps(files,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
        self.assertTrue(setup.install_node(bundle,self.home,run=self.runner)['readonly'])

    def test_storage_root_discovery_is_pinned_and_metadata_only(self):
        root=self.home.resolve()/'models';root.mkdir();(root/'weight').write_bytes(b'private-sentinel')
        request={'model':dict(category='model_weights',path=str(root))};value=setup.discover_storage_roots(request)
        self.assertEqual(value['roots']['model']['identity'],dict(device=root.stat().st_dev,inode=root.stat().st_ino));self.assertNotIn('private-sentinel',str(value))
        for path in ['/','//',str(root/'../other')]:
            with self.assertRaises(ValueError):setup.discover_storage_roots({'bad':dict(category='node_logs',path=path)})
        link=self.home.resolve()/'linked';link.symlink_to(root,target_is_directory=True)
        with self.assertRaises(ValueError):setup.discover_storage_roots({'bad':dict(category='node_caches',path=str(link))})

    def test_fixed_discovery_process_has_no_policy_write_or_file_content_read(self):
        root=self.home.resolve()/'models';root.mkdir();(root/'weight').write_bytes(b'private-sentinel')
        command=[sys.executable,'-I','-B',str(Path(__file__).parents[1]/'scripts/node_setup_remote.py')]
        result=subprocess.run(command,input=json.dumps(dict(action='discover_storage_roots',roots={'model':dict(category='model_weights',path=str(root))})),capture_output=True,text=True,env=dict(os.environ,HOME=str(self.home)),timeout=5)
        self.assertEqual(result.returncode,0,result.stderr);self.assertEqual(json.loads(result.stdout)['roots']['model']['identity']['inode'],root.stat().st_ino)
        self.assertNotIn('private-sentinel',result.stdout);self.assertFalse((self.home/'.local').exists())

    def test_discovery_preserves_existing_and_protected_storage_roots(self):
        legacy=self.home/'spark-mode';legacy.mkdir()
        for name in ['remote_agent.py','resources.py','production_routes.py','power_control.py']:(legacy/name).write_text('# 原固定源码\n')
        roots={'logs':dict(category='node_logs',path='/registered-logs',identity=dict(device=1,inode=2))}
        policy=dict(version=1,node_id='worker',kind='spark',legacy_root=str(legacy),files={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in legacy.glob('*.py')},observers={},storage_roots=roots)
        state=self.home/'.local/state/sparkmanager-node';state.mkdir(parents=True,mode=0o700);(state/'policy.json').write_text(json.dumps(policy));(state/'policy.json').chmod(0o600);read=Path.read_text
        def fixed_key(path,*args,**kwargs):return self.public if str(path)=='/etc/ssh/ssh_host_ed25519_key.pub' else read(path,*args,**kwargs)
        with patch.object(Path,'read_text',fixed_key):
            self.assertEqual(setup.discover(self.home,'worker','spark',{})['policy']['storage_roots'],roots)
            with patch.object(setup,'prepared_reader_policy',return_value=contextlib.nullcontext(json.dumps(policy))):self.assertEqual(setup.discover(self.home,'worker','spark',{})['policy'],policy)

    def test_foreign_current_symlink_and_arbitrary_bundle_path_are_rejected(self):
        base = self.home / '.local/share/sparkmanager-node'; base.mkdir(parents=True, mode=0o700)
        (base / 'current').symlink_to(self.home)
        with self.assertRaises(ValueError): setup.install_node(self.bundle, self.home, run=self.runner)
        self.bundle['files']['../outside.py'] = 'bad'
        with self.assertRaises(ValueError): setup.install_node(self.bundle, self.home, run=self.runner)

    def test_failed_node_verification_restores_previous_policy_and_entry(self):
        setup.install_node(self.bundle, self.home, run=self.runner)
        base = self.home / '.local/share/sparkmanager-node'; old = (base / 'current').readlink()
        self.bundle['policy'] = {'node_id': 'unexpected'}
        with self.assertRaises(RuntimeError): setup.install_node(self.bundle, self.home, run=self.runner)
        self.assertEqual((base / 'current').readlink(), old)
        self.assertEqual(json.loads((self.home / '.local/state/sparkmanager-node/policy.json').read_text()), self.policy)

    def test_authorization_preserves_existing_keys_and_is_idempotent(self):
        ssh = self.home / '.ssh'; ssh.mkdir(mode=0o700)
        keys = ssh / 'authorized_keys'; keys.write_text('ssh-rsa existing administrator\n'); keys.chmod(0o600)
        setup.authorize_reader(self.public, self.home)
        first = keys.read_text()
        self.assertTrue(first.startswith('ssh-rsa existing administrator\n'))
        self.assertIn('restrict,command="', first)
        self.assertIn('sparkmanager-node/current/spark_node.py', first)
        setup.authorize_reader(self.public, self.home)
        self.assertEqual(keys.read_text(), first)
        self.assertEqual(keys.stat().st_mode & 0o777, 0o600)

    def test_existing_owned_ssh_directory_is_tightened_without_losing_keys(self):
        ssh = self.home / '.ssh'; ssh.mkdir(); ssh.chmod(0o775)
        keys = ssh / 'authorized_keys'; keys.write_text('ssh-rsa existing administrator\n'); keys.chmod(0o600)
        result = setup.authorize_reader(self.public, self.home)
        self.assertEqual(ssh.stat().st_mode & 0o777, 0o700)
        self.assertEqual(result['directory_mode_before'], 0o775)
        self.assertTrue(keys.read_text().startswith('ssh-rsa existing administrator\n'))

    def test_same_key_with_unrestricted_access_or_symlink_is_rejected(self):
        ssh = self.home / '.ssh'; ssh.mkdir(mode=0o700)
        keys = ssh / 'authorized_keys'; keys.write_text(self.public + '\n'); keys.chmod(0o600)
        with self.assertRaises(ValueError): setup.authorize_reader(self.public, self.home)
        self.assertEqual(keys.read_text(), self.public + '\n')
        keys.unlink(); outside = self.home / 'other'; outside.write_text('untouched')
        keys.symlink_to(outside)
        with self.assertRaises(ValueError): setup.authorize_reader(self.public, self.home)
        self.assertEqual(outside.read_text(), 'untouched')

    def test_private_reader_config_preserves_private_identity(self):
        state = self.home / '.local/state/sparkmanager'; state.mkdir(parents=True, mode=0o700)
        ssh = state / 'ssh'; ssh.mkdir(mode=0o700)
        key = ssh / 'readonly_ed25519'; key.write_text('private material must stay remote'); key.chmod(0o600)
        fleet = {'version': 1, 'local_node': 'head', 'peers': {'worker': {'host': '192.0.2.12', 'user': 'spark', 'port': 22}}}
        setup.configure_reader(fleet, ['192.0.2.12 ' + self.public.rsplit(' ', 1)[0]], self.home)
        self.assertEqual(key.read_text(), 'private material must stay remote')
        self.assertEqual((state / 'fleet.json').stat().st_mode & 0o777, 0o600)
        self.assertEqual((ssh / 'known_hosts').stat().st_mode & 0o777, 0o600)

    def test_wide_authorization_with_tabs_or_spaces_is_detected(self):
        ssh = self.home / '.ssh'; ssh.mkdir(mode=0o700)
        keys = ssh / 'authorized_keys'
        for separator in ('\t', '   '):
            content = self.public.replace(' ', separator, 1) + '\n'
            keys.write_text(content); keys.chmod(0o600)
            with self.assertRaises(ValueError): setup.authorize_reader(self.public, self.home)
            self.assertEqual(keys.read_text(), content)

    def test_authorization_does_not_replace_another_open_writer_inode(self):
        ssh = self.home / '.ssh'; ssh.mkdir(mode=0o700)
        keys = ssh / 'authorized_keys'; keys.write_text('ssh-rsa original\n'); keys.chmod(0o600)
        with keys.open('a') as other_writer:
            setup.authorize_reader(self.public, self.home)
            other_writer.write('ssh-rsa concurrent-administrator\n')
        self.assertIn('concurrent-administrator', keys.read_text())
        self.assertIn('restrict,command=', keys.read_text())

    def test_stale_switch_never_changes_visible_policy(self):
        setup.install_node(self.bundle, self.home, run=self.runner)
        base = self.home / '.local/share/sparkmanager-node'
        (base / 'current.next').symlink_to('interrupted-install')
        self.bundle['policy'] = {'node_id': 'new-node'}
        with self.assertRaises((ValueError, RuntimeError)):
            setup.install_node(self.bundle, self.home, run=self.runner)
        self.assertEqual(json.loads((self.home / '.local/state/sparkmanager-node/policy.json').read_text()), self.policy)

    def test_concurrent_node_install_is_rejected_until_verification_finishes(self):
        entered = threading.Event(); release = threading.Event(); errors = []
        def blocking(args, **kwargs):
            entered.set(); release.wait(timeout=5)
            return self.runner(args, **kwargs)
        def install_first():
            try: setup.install_node(self.bundle, self.home, run=blocking)
            except Exception as exc: errors.append(exc)
        thread = threading.Thread(target=install_first); thread.start()
        try:
            self.assertTrue(entered.wait(timeout=3))
            changed = dict(self.bundle, version='0.3.1')
            with self.assertRaises(ValueError): setup.install_node(changed, self.home, run=self.runner)
        finally:
            release.set(); thread.join(timeout=5)
        self.assertEqual(errors, [])

    def test_invalid_fleet_and_partial_update_preserve_previous_pair(self):
        fleet = {'version': 1, 'local_node': 'head', 'peers': {'worker': {'host': '192.0.2.12', 'user': 'spark', 'port': 22}}}
        hosts = ['192.0.2.12 ' + self.public.rsplit(' ', 1)[0]]
        setup.configure_reader(fleet, hosts, self.home)
        state = self.home / '.local/state/sparkmanager'
        before = ((state / 'fleet.json').read_text(), (state / 'ssh/known_hosts').read_text())
        invalid = dict(fleet, peers={'worker': {'host': '-oProxyCommand=bad', 'user': 'spark', 'port': 22}})
        with self.assertRaises(ValueError): setup.configure_reader(invalid, hosts, self.home)
        (state / 'fleet.json.next').write_text('interrupted')
        with self.assertRaises((ValueError, OSError)):
            setup.configure_reader(fleet, [hosts[0].replace('192.0.2.12', '192.0.2.13')], self.home)
        self.assertEqual(((state / 'fleet.json').read_text(), (state / 'ssh/known_hosts').read_text()), before)

    def test_failed_second_config_write_restores_both_files(self):
        fleet = {'version': 1, 'local_node': 'head', 'peers': {'worker': {'host': '192.0.2.12', 'user': 'spark', 'port': 22}}}
        hosts = ['192.0.2.12 ' + self.public.rsplit(' ', 1)[0]]
        setup.configure_reader(fleet, hosts, self.home)
        state = self.home / '.local/state/sparkmanager'; before = (state / 'ssh/known_hosts').read_text()
        original_write = setup.write_private; failed = [False]
        def fail_once(path, content):
            if path.name == 'fleet.json' and not failed[0]:
                failed[0] = True; raise OSError('注入落盘失败')
            original_write(path, content)
        with patch.object(setup, 'write_private', side_effect=fail_once):
            with self.assertRaises((OSError, RuntimeError)):
                setup.configure_reader(dict(fleet, peers={'worker': {'host': '192.0.2.13', 'user': 'spark', 'port': 22}}), [hosts[0].replace('192.0.2.12', '192.0.2.13')], self.home)
        self.assertEqual((state / 'ssh/known_hosts').read_text(), before)

    def test_single_node_reader_needs_no_remote_trust_entries(self):
        result = setup.configure_reader({'version': 1, 'local_node': 'head', 'peers': {}}, [], self.home)
        self.assertTrue(result['configured'])
