"""在临时节点准备/撤销旧入口保护，真实加载控制组件，失败保留原配置。"""
import hashlib
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import threading
import unittest
from unittest.mock import patch
from pathlib import Path
from agents.control_rpc import ControlNode

spec = importlib.util.spec_from_file_location('takeover_setup', Path(__file__).resolve().parents[1] / 'scripts/node_setup_remote.py')
setup = importlib.util.module_from_spec(spec); spec.loader.exec_module(setup)


class TakeoverTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve(); self.root = self.home / 'spark-mode'; self.root.mkdir()
        self.state = self.home / '.local/state/sparkmanager-control'
        self.entry = self.root / 'remote_agent.py'
        self.entry.write_text("import hashlib,json,sys,time\nfrom pathlib import Path\nr=Path(__file__).parent\nm=json.loads((r/'manifest.json').read_text())\nassert all(hashlib.sha256(Path(p).read_bytes()).hexdigest()==h for p,h in m['files'].items())\nif sys.argv[1]=='hold':\n    (r/'started').touch()\n    while not (r/'release').exists(): time.sleep(.02)\nif sys.argv[1]!='status': (r/'effect').write_text('effect')\nprint(json.dumps({'ok':True}))\n")
        for name in ('resources.py', 'production_routes.py', 'power_control.py'): (self.root / name).write_text('# 固定既有组件\n')
        files = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in self.root.glob('*.py')}
        self.manifest = self.root / 'manifest.json'; self.manifest.write_text(json.dumps({'role': 'head', 'files': {str(self.root / name): digest for name, digest in files.items()}}))
        policy = {'version': 1, 'node_id': 'head', 'role': 'head', 'legacy_root': str(self.root), 'files': files,
                  'manifest_sha256': hashlib.sha256(self.manifest.read_bytes()).hexdigest(), 'generation': 'owner-one', 'enabled': False}
        source = Path(__file__).resolve().parents[1]
        code = {name: (source / name).read_text() for name in ('agents/__init__.py', 'agents/control_rpc.py', 'agents/writer_guard.py', 'core/__init__.py', 'core/database.py')}
        self.digest = hashlib.sha256(json.dumps(code, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        setup.install_control({'version': '0.5.0', 'files': code, 'digest': self.digest, 'policy': policy}, self.home, self.runner)
        readonly = self.home / '.local/state/sparkmanager-node'; readonly.mkdir(mode=0o700)
        self.reader_policy = readonly / 'policy.json'; self.reader_policy.write_text(json.dumps({'version': 1, 'node_id': 'head', 'kind': 'spark', 'legacy_root': str(self.root), 'files': files, 'observers': {}})); self.reader_policy.chmod(0o600)
        self.before = {path: path.read_bytes() for path in (self.entry, self.manifest, self.reader_policy, self.state / 'policy.json')}

    def runner(self, command, **kwargs):
        return subprocess.run(command, env=dict(os.environ, HOME=str(self.home)), **kwargs)

    def prepare(self, run=None):
        return setup.prepare_writer(self.home, 'head', 'owner-one', self.digest, run or self.runner)

    def test_preparation_preserves_implementation_and_keeps_legacy_owner(self):
        result = self.prepare(); self.assertEqual(result['owner'], 'legacy'); self.assertTrue(result['prepared'])
        self.assertEqual((self.root / 'spark_legacy_remote.py').read_bytes(), self.before[self.entry])
        policy = json.loads((self.state / 'policy.json').read_text()); reader = json.loads(self.reader_policy.read_text())
        self.assertFalse(policy['enabled']); self.assertEqual(reader['files'], policy['files'])
        self.assertEqual(policy['manifest_sha256'], hashlib.sha256(self.manifest.read_bytes()).hexdigest())
        self.assertEqual(self.runner([sys.executable, '-B', str(self.entry), 'status'], capture_output=True, text=True, timeout=5).returncode, 0)
        once = {path: path.read_bytes() for path in self.before}; self.assertTrue(self.prepare()['prepared'])
        self.assertEqual({path: path.read_bytes() for path in self.before}, once)
        setup.restore_writer(self.home, 'head', 'owner-one')
        self.assertEqual({path: path.read_bytes() for path in self.before}, self.before)
        self.assertFalse((self.root / 'spark_legacy_remote.py').exists()); self.assertFalse((self.state / 'writer.json').exists())

    def test_unconfirmed_runtime_primary_blocks_writer_preparation(self):
        folder = self.state/'runtime'; folder.mkdir(mode=0o700)
        path = folder/'runtime.sqlite'
        with sqlite3.connect(path) as db:
            db.execute('CREATE TABLE runtime_probes(result TEXT)'); db.execute('INSERT INTO runtime_probes VALUES (NULL)')
        path.chmod(0o600)
        with self.assertRaises(ValueError): self.prepare()

    def test_postcheck_failure_restores_every_original_file(self):
        calls = [0]
        def failing(command, **kwargs):
            calls[0] += 1
            if calls[0] == 2: return subprocess.CompletedProcess(command, 0, '{}', '')
            return self.runner(command, **kwargs)
        with self.assertRaises(RuntimeError): self.prepare(failing)
        self.assertEqual({path: path.read_bytes() for path in self.before}, self.before)
        self.assertFalse((self.root / 'spark_legacy_remote.py').exists())
        self.assertEqual(json.loads((self.state / 'takeover.json').read_text())['phase'], 'restored')

    def test_source_drift_or_live_lock_does_not_change_files(self):
        with setup.setup_lock(self.state, 'operation.lock'):
            with self.assertRaises(ValueError): self.prepare()
        with setup.setup_lock(self.state, 'writer.lock'):
            with self.assertRaises(ValueError): self.prepare()
        self.assertEqual({path: path.read_bytes() for path in self.before}, self.before)
        self.entry.write_text('# 外部变更\n')
        with self.assertRaises(ValueError): self.prepare()
        self.assertEqual(self.entry.read_text(), '# 外部变更\n')

    def test_restoration_refuses_changed_owner_or_unexpected_external_content(self):
        self.prepare(); owner_path = self.state / 'writer.json'; owner = json.loads(owner_path.read_text())
        owner_path.write_text(json.dumps(dict(owner, owner='manager')))
        with self.assertRaises(ValueError): setup.restore_writer(self.home, 'head', 'owner-one')
        owner_path.write_text(json.dumps(owner)); self.manifest.write_text('{"outside":true}')
        with self.assertRaises(ValueError): setup.restore_writer(self.home, 'head', 'owner-one')
        self.assertEqual(self.manifest.read_text(), '{"outside":true}')

    def test_interrupted_partial_preparation_can_restore_only_known_files(self):
        self.prepare(); path = self.state / 'takeover.json'; transaction = json.loads(path.read_text())
        transaction['phase'] = 'preparing'; path.write_text(json.dumps(transaction))
        self.entry.write_bytes(self.before[self.entry])
        with self.assertRaises(ValueError): self.prepare()
        setup.restore_writer(self.home, 'head', 'owner-one')
        self.assertEqual({item: item.read_bytes() for item in self.before}, self.before)

    def test_fixed_bootstrap_protocol_prepares_and_restores_without_enabling_control(self):
        program = Path(__file__).resolve().parents[1] / 'scripts/node_setup_remote.py'
        request = {'action': 'prepare_writer', 'node_id': 'head', 'generation': 'owner-one', 'component_digest': self.digest}
        result = self.runner([sys.executable, '-B', str(program)], input=json.dumps(request), capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['owner'], 'legacy')
        self.assertFalse(json.loads((self.state / 'policy.json').read_text())['enabled'])
        request = {'action': 'restore_writer', 'node_id': 'head', 'generation': 'owner-one'}
        result = self.runner([sys.executable, '-B', str(program)], input=json.dumps(request), capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({path: path.read_bytes() for path in self.before}, self.before)

    def test_known_pending_files_and_phase_record_can_be_restored_after_crash(self):
        self.prepare(); transaction = self.state / 'takeover.json'; record = json.loads(transaction.read_text())
        record['phase'] = 'preparing'; transaction.write_text(json.dumps(record))
        self.entry.write_bytes(self.before[self.entry]); pending = self.entry.with_name(self.entry.name + '.next')
        pending.write_text(record['after']['entry']); pending.chmod(0o600)
        phase_pending = transaction.with_name('takeover.json.next')
        phase_pending.write_text(json.dumps(dict(record, phase='prepared'))); phase_pending.chmod(0o600)
        setup.restore_writer(self.home, 'head', 'owner-one')
        self.assertEqual({path: path.read_bytes() for path in self.before}, self.before)
        self.assertFalse(pending.exists()); self.assertFalse(phase_pending.exists())

    def test_initial_intent_pending_without_committed_record_can_restore(self):
        self.prepare(); transaction = self.state / 'takeover.json'; record = json.loads(transaction.read_text())
        setup.restore_writer(self.home, 'head', 'owner-one'); transaction.unlink()
        pending = transaction.with_name('takeover.json.next'); pending.write_text(json.dumps(dict(record, phase='preparing'))); pending.chmod(0o600)
        setup.restore_writer(self.home, 'head', 'owner-one')
        self.assertFalse(pending.exists()); self.assertEqual(json.loads(transaction.read_text())['phase'], 'restored')

    def test_unknown_pending_content_is_never_deleted_or_overwritten(self):
        self.prepare(); pending = self.entry.with_name(self.entry.name + '.next'); pending.write_text('external-content'); pending.chmod(0o600)
        with self.assertRaises(ValueError): setup.restore_writer(self.home, 'head', 'owner-one')
        self.assertEqual(pending.read_text(), 'external-content')

    def test_component_install_cannot_replace_prepared_policy_and_lose_recovery(self):
        self.prepare(); current = self.home / '.local/share/sparkmanager-control/current'
        names = ('agents/__init__.py', 'agents/control_rpc.py', 'agents/writer_guard.py', 'core/__init__.py', 'core/database.py')
        files = {name: (current / name).read_text() for name in names}
        path = self.state / 'policy.json'; before = path.read_bytes(); policy = json.loads(before)
        policy['files'].pop('spark_legacy_remote.py')
        with self.assertRaises(ValueError):
            setup.install_control({'version': '0.5.0', 'files': files, 'digest': self.digest, 'policy': policy}, self.home, self.runner)
        self.assertEqual(path.read_bytes(), before)
        setup.restore_writer(self.home, 'head', 'owner-one')

    def check_running_old_writer(self, argument):
        with subprocess.Popen([sys.executable, '-B', argument, 'hold'], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=self.root,
                              env=dict(os.environ, HOME=str(self.home))) as process:
            try:
                deadline = time.monotonic() + 3
                while not (self.root / 'started').exists() and time.monotonic() < deadline: time.sleep(.02)
                self.assertIsNone(process.poll()); self.assertTrue((self.root / 'started').exists())
                with self.assertRaises(RuntimeError): self.prepare()
                self.assertEqual({path: path.read_bytes() for path in self.before}, self.before)
                self.assertIsNone(process.poll())
            finally:
                (self.root / 'release').touch()
                process.communicate(timeout=3)

    def test_original_writer_already_running_prevents_preparation_success(self):
        self.check_running_old_writer(str(self.entry))

    def test_relative_old_writer_prevents_preparation_success(self):
        self.check_running_old_writer('remote_agent.py')

    def test_dot_relative_old_writer_prevents_preparation_success(self):
        self.check_running_old_writer('./remote_agent.py')

    def transition(self, expected, owner):
        return setup.transition_writer(self.home, 'head', 'owner-one', self.digest, expected, owner, self.runner)

    def test_ownership_cycle_blocks_both_during_handoff_and_restores_exact_prepared_files(self):
        self.prepare(); prepared = {path: path.read_bytes() for path in self.before}
        with self.assertRaises(ValueError): self.transition('legacy', 'manager')
        self.assertEqual(self.transition('legacy', 'handoff')['owner'], 'handoff')
        command = [sys.executable, '-B', str(self.entry), 'write']
        for generation in (None, 'owner-one'):
            env = dict(os.environ, HOME=str(self.home))
            if generation: env['SPARK_MANAGER_GENERATION'] = generation
            self.assertNotEqual(subprocess.run(command, env=env, capture_output=True, text=True, timeout=5).returncode, 0)
        self.assertFalse((self.root / 'effect').exists())
        value = self.transition('handoff', 'manager'); self.assertTrue(value['enabled'])
        self.assertEqual(self.transition('handoff', 'manager'), value)
        self.assertNotEqual(self.runner(command, capture_output=True, text=True, timeout=5).returncode, 0)
        result = subprocess.run(command, env=dict(os.environ, HOME=str(self.home), SPARK_MANAGER_GENERATION='owner-one'), capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stdout); self.assertTrue((self.root / 'effect').exists())
        self.transition('manager', 'handoff'); self.assertFalse(self.transition('handoff', 'legacy')['enabled'])
        self.assertEqual({path: path.read_bytes() for path in self.before}, prepared)
        setup.restore_writer(self.home, 'head', 'owner-one')
        self.assertEqual({path: path.read_bytes() for path in self.before}, self.before)

    def test_interrupted_manager_enable_remains_handoff_and_same_transition_resumes(self):
        self.prepare(); self.transition('legacy', 'handoff'); original = setup.write_durable_private
        def after_write(path, content, **metadata):
            original(path, content, **metadata)
            raise OSError('模拟第一份交接文件落盘后中断')
        with patch.object(setup, 'write_durable_private', side_effect=after_write):
            with self.assertRaises(OSError): self.transition('handoff', 'manager')
        self.assertEqual(json.loads((self.state / 'writer.json').read_text())['owner'], 'handoff')
        self.assertTrue(self.transition('handoff', 'manager')['enabled'])

    def test_interrupted_manager_revocation_blocks_already_loaded_enabled_policy(self):
        self.prepare(); self.transition('legacy', 'handoff'); self.transition('handoff', 'manager')
        policy = json.loads((self.state / 'policy.json').read_text())
        def device_runner(command, **kwargs):
            kwargs['env'] = dict(kwargs.get('env', os.environ), HOME=str(self.home))
            return subprocess.run(command, **kwargs)
        cached = ControlNode(policy, self.state, runner=device_runner, state_reader=lambda: {'boot_id': 'boot-one', 'blocked': True})
        original = setup.write_durable_private
        def after_first_write(path, content, **metadata):
            original(path, content, **metadata); raise OSError('模拟撤回第一份文件落盘后中断')
        with patch.object(setup, 'write_durable_private', side_effect=after_first_write):
            with self.assertRaises(OSError): self.transition('manager', 'handoff')
        response = cached.handle({'version': 1, 'id': 'cached-check', 'method': 'action', 'params': {
            'node_id': 'head', 'generation': 'owner-one', 'task_id': 'old-task', 'action_id': 'cached-action',
            'operation': 'stop', 'target': 'qwen', 'expected_boot': 'boot-one', 'require_blocked': True}})
        self.assertFalse(response['ok'], response); self.assertFalse((self.root / 'effect').exists())
        self.assertEqual(json.loads((self.state / 'writer.json').read_text())['owner'], 'handoff')
        self.assertEqual(self.transition('manager', 'handoff')['owner'], 'handoff')

    def test_transition_refuses_unknown_temporary_content_and_changed_protected_files(self):
        self.prepare(); pending = self.state / 'writer.json.next'; pending.write_text('external'); pending.chmod(0o600)
        before = (self.state / 'writer.json').read_bytes()
        with self.assertRaises(ValueError): self.transition('legacy', 'handoff')
        self.assertEqual(pending.read_text(), 'external'); self.assertEqual((self.state / 'writer.json').read_bytes(), before)
        pending.unlink(); self.entry.write_text('# 外部入口\n')
        with self.assertRaises(ValueError): self.transition('legacy', 'handoff')
        self.assertEqual((self.state / 'writer.json').read_bytes(), before)

    def test_transition_recovers_only_known_private_temporary_state(self):
        self.prepare(); path = self.state / 'writer.json'; value = json.loads(path.read_text())
        pending = self.state / 'writer.json.next'; pending.write_text(json.dumps(dict(value, owner='handoff'), sort_keys=True)); pending.chmod(0o600)
        self.assertEqual(self.transition('legacy', 'handoff')['owner'], 'handoff'); self.assertFalse(pending.exists())

    def test_transition_refuses_active_locks_unconfirmed_actions_and_wrong_identity(self):
        self.prepare()
        for name in ('operation.lock', 'writer.lock'):
            with setup.setup_lock(self.state, name):
                with self.assertRaises(ValueError): self.transition('legacy', 'handoff')
        for generation, digest in (('another-owner', self.digest), ('owner-one', '0'*64)):
            with self.assertRaises(ValueError): setup.transition_writer(self.home, 'head', generation, digest, 'legacy', 'handoff', self.runner)
        with sqlite3.connect(self.state / 'actions.sqlite') as db:
            db.execute('CREATE TABLE node_actions(status TEXT)'); db.execute("INSERT INTO node_actions VALUES ('needs_attention')")
        with self.assertRaises(ValueError): self.transition('legacy', 'handoff')
        self.assertEqual(json.loads((self.state / 'writer.json').read_text())['owner'], 'legacy')

    def test_fixed_bootstrap_protocol_transitions_only_prepared_ownership(self):
        self.prepare(); program = Path(__file__).resolve().parents[1] / 'scripts/node_setup_remote.py'
        request = {'action': 'transition_writer', 'node_id': 'head', 'generation': 'owner-one', 'component_digest': self.digest,
                   'expected_owner': 'legacy', 'owner': 'handoff'}
        result = self.runner([sys.executable, '-B', str(program)], input=json.dumps(request), capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr); self.assertEqual(json.loads(result.stdout)['owner'], 'handoff')

    def test_fixed_transition_check_reports_readiness_without_mutating_ownership(self):
        self.prepare(); before = (self.state / 'writer.json').read_bytes(); program = Path(__file__).resolve().parents[1] / 'scripts/node_setup_remote.py'
        request = {'action': 'check_writer_transition', 'node_id': 'head', 'generation': 'owner-one', 'component_digest': self.digest,
                   'expected_owner': 'legacy', 'owner': 'handoff'}
        result = self.runner([sys.executable, '-B', str(program)], input=json.dumps(request), capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        value = json.loads(result.stdout); self.assertEqual(value['ready_for_owner'], 'handoff'); self.assertEqual(value['owner'], 'legacy')
        self.assertEqual((self.state / 'writer.json').read_bytes(), before)

    def test_readonly_discovery_preserves_prepared_policy_and_rejects_source_drift(self):
        self.prepare(); before=json.loads(self.reader_policy.read_text()); original=Path.read_text
        def read(path,*args,**kwargs):
            if str(path)=='/etc/ssh/ssh_host_ed25519_key.pub': return 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMTEzQ40H4YTQxKE4sMEXV8RV2RSxowpcGZ1tqrLhGQz'
            return original(path,*args,**kwargs)
        with patch.object(Path,'read_text',autospec=True,side_effect=read):
            found=setup.discover(self.home,'head','spark',{})
            self.assertEqual(found['policy'],before); self.assertIn('spark_legacy_remote.py',found['policy']['files'])
            self.entry.write_text('# 外部漂移\n')
            with self.assertRaises(ValueError): setup.discover(self.home,'head','spark',{})

    def test_readonly_upgrade_must_preserve_prepared_baseline_and_allow_later_transition_restore(self):
        self.prepare(); baseline=self.reader_policy.read_bytes(); policy=json.loads(baseline)
        root=Path(__file__).resolve().parents[1]
        files={name:(root/name).read_text() for name in ('agents/node_rpc.py','agents/readonly_probe.py','agents/model_inventory.py')}
        bundle={'version':'0.4.0','files':files,'digest':hashlib.sha256(json.dumps(files,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest(),'policy':dict(policy,files={k:v for k,v in policy['files'].items() if k!='spark_legacy_remote.py'})}
        def readonly_ok(command,**kwargs): return subprocess.CompletedProcess(command,0,json.dumps({'version':1,'ok':True,'result':{'node_id':'head','online':True}}),'')
        with self.assertRaises(ValueError): setup.install_node(bundle,self.home,run=readonly_ok)
        self.assertEqual(self.reader_policy.read_bytes(),baseline)
        bundle['policy']=policy; self.assertTrue(setup.install_node(bundle,self.home,run=readonly_ok)['readonly'])
        self.assertEqual(self.reader_policy.read_bytes(),baseline)
        self.transition('legacy','handoff'); self.transition('handoff','manager'); self.transition('manager','handoff'); self.transition('handoff','legacy')
        setup.restore_writer(self.home,'head','owner-one')
        self.assertEqual(self.reader_policy.read_bytes(),self.before[self.reader_policy])

    def test_first_writer_preparation_cannot_race_readonly_install_policy_write(self):
        entered=threading.Event(); release=threading.Event(); failures=[]
        files={name:'# 只读安装夹具\n' for name in ('agents/node_rpc.py','agents/readonly_probe.py','agents/model_inventory.py')}
        policy=json.loads(self.reader_policy.read_text())
        bundle={'version':'0.4.0','files':files,'digest':hashlib.sha256(json.dumps(files,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest(),'policy':policy}
        original=setup.write_private
        def pause_policy(path,content):
            if path==self.reader_policy and threading.current_thread().name=='readonly-installer':
                entered.set()
                if not release.wait(5): raise RuntimeError('测试等待超时')
            return original(path,content)
        def install():
            try:
                setup.install_node(bundle,self.home,run=lambda command,**kwargs:subprocess.CompletedProcess(command,0,json.dumps({'version':1,'ok':True,'result':{'node_id':'head','online':True}}),''))
            except Exception as exc: failures.append(exc)
        with patch.object(setup,'write_private',side_effect=pause_policy):
            thread=threading.Thread(target=install,name='readonly-installer'); thread.start()
            try:
                self.assertTrue(entered.wait(3))
                with self.assertRaises(ValueError): self.prepare()
            finally: release.set(); thread.join(5)
        self.assertFalse(thread.is_alive()); self.assertEqual(failures,[])
        self.assertTrue(self.prepare()['prepared'])

    def test_control_discovery_does_not_treat_empty_request_as_removing_existing_observers(self):
        policy=json.loads(self.reader_policy.read_text()); policy['observers']={'protected.embedding':{'container':'vector-one','identity':{'id':'c'*64,'image':'sha256:'+'a'*64,'config_sha256':'b'*64},'probe':{'port':8005,'path':'/metrics'}}}
        self.reader_policy.write_text(json.dumps(policy)); self.prepare(); original=Path.read_text
        def read(path,*args,**kwargs):
            if str(path)=='/etc/ssh/ssh_host_ed25519_key.pub': return 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMTEzQ40H4YTQxKE4sMEXV8RV2RSxowpcGZ1tqrLhGQz'
            return original(path,*args,**kwargs)
        with patch.object(Path,'read_text',autospec=True,side_effect=read):
            result=setup.discover_control(self.home,'head','head','owner-one')
        self.assertIn('spark_legacy_remote.py',result['policy']['files'])
        setup.restore_writer(self.home,'head','owner-one')
        self.assertEqual(json.loads(self.reader_policy.read_text())['observers'],policy['observers'])
