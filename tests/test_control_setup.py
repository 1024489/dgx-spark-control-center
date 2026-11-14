"""控制组件独立安装且保持关闭，不能复用或扩大既有只读公钥。"""
import hashlib
import importlib.util
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

spec = importlib.util.spec_from_file_location('control_setup', Path(__file__).resolve().parents[1] / 'scripts/node_setup_remote.py')
setup = importlib.util.module_from_spec(spec); spec.loader.exec_module(setup)


class ControlSetupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.policy = {'node_id': 'worker', 'role': 'worker', 'generation': 'owner-one', 'enabled': False}
        files = {'agents/__init__.py': '', 'agents/control_rpc.py': '# 固定控制入口\n', 'agents/writer_guard.py': '# 控制权保护\n', 'core/__init__.py': '', 'core/database.py': '# 私有动作记录\n'}
        digest = hashlib.sha256(json.dumps(files, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        self.bundle = {'version': '0.4.0', 'files': files, 'digest': digest, 'policy': self.policy}
        self.bad_capability = False; self.calls = []
        self.pub1 = 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMTEzQ40H4YTQxKE4sMEXV8RV2RSxowpcGZ1tqrLhGQz readonly'
        self.pub2 = 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMTEzQ40H4YTQxKE4sMEXV8RV2RSxowpcGZ1tqrLhGQy control'

    def runner(self, args, **kwargs):
        self.calls.append((args, kwargs))
        release = Path(args[-1]).parent; meta = json.loads((release / 'release.json').read_text())
        response = {'version': 1, 'id': 'node-installation-check', 'ok': True,
                    'result': {'node_id': 'worker', 'role': 'worker', 'generation': 'owner-one', 'enabled': self.bad_capability,
                               'component_digest': meta['digest'], 'component_version': meta['version']}}
        return subprocess.CompletedProcess(args, 0, json.dumps(response), '')

    def test_live_power_transport_refuses_control_bootstrap_before_discovery(self):
        state=self.home/'.local/state/sparkmanager';state.mkdir(parents=True,mode=0o700)
        with sqlite3.connect(state/'control.sqlite') as db:db.execute('CREATE TABLE tasks(status TEXT)')
        (state/'control.sqlite').chmod(0o600);path=state/'fleet.json';path.write_text(json.dumps(dict(version=1,local_node='head',peers={})));path.chmod(0o600)
        def run(args,**kwargs):
            request=json.loads(kwargs['input']);return subprocess.CompletedProcess(args,0,json.dumps(dict(version=1,id=request['id'],ok=True,result=dict(execute_modes=False,maintenance_transport_enabled=True,worker=dict(alive=True)))), '')
        with self.assertRaises(ValueError):setup.control_preflight(self.home,run)

    def test_preflight_checks_live_capability_and_entire_task_database(self):
        state = self.home / '.local/state/sparkmanager'; state.mkdir(parents=True, mode=0o700)
        database = state / 'control.sqlite'
        with sqlite3.connect(database) as db:
            db.execute('CREATE TABLE tasks(status TEXT)')
            db.execute("INSERT INTO tasks VALUES ('succeeded')")
        database.chmod(0o600)
        fleet = {'version': 1, 'local_node': 'head', 'peers': {'worker': {'host': '192.0.2.12', 'user': 'spark', 'port': 22}}}
        (state / 'fleet.json').write_text(json.dumps(fleet)); (state / 'fleet.json').chmod(0o600)
        caps = {'execute_modes': False, 'worker': {'alive': True}}
        def run(command, **kwargs):
            request = json.loads(kwargs['input'])
            self.assertEqual(request['method'], 'system.capabilities')
            return subprocess.CompletedProcess(command, 0, json.dumps({'version': 1, 'id': request['id'], 'ok': True, 'result': caps}), '')
        self.assertEqual(setup.control_preflight(self.home, run)['nonterminal_tasks'], 0)
        self.assertEqual(setup.control_preflight(self.home, run)['fleet'], fleet)
        with sqlite3.connect(database) as db:
            db.executemany('INSERT INTO tasks VALUES (?)', [('succeeded',)] * 205)
            db.execute("INSERT INTO tasks VALUES ('needs_attention')")
        with self.assertRaises(ValueError): setup.control_preflight(self.home, run)
        with sqlite3.connect(database) as db: db.execute("DELETE FROM tasks WHERE status='needs_attention'")
        caps['execute_modes'] = True
        with self.assertRaises(ValueError): setup.control_preflight(self.home, run)

    def test_real_closed_bundle_can_start_capabilities_and_reject_actions(self):
        import os
        root = Path(__file__).resolve().parents[1]; legacy = self.home / 'spark-mode'; legacy.mkdir()
        names = ('remote_agent.py', 'resources.py', 'production_routes.py', 'power_control.py')
        for name in (*names, 'manifest.json'): (legacy / name).write_text('{}')
        files = {name: (root / name).read_text() for name in ('agents/__init__.py', 'agents/control_rpc.py', 'agents/writer_guard.py', 'core/__init__.py', 'core/database.py')}
        policy = dict(self.policy, version=1, legacy_root=str(legacy), files={name: hashlib.sha256((legacy / name).read_bytes()).hexdigest() for name in names},
                      manifest_sha256=hashlib.sha256((legacy / 'manifest.json').read_bytes()).hexdigest())
        bundle = dict(self.bundle, policy=policy, files=files, digest=hashlib.sha256(json.dumps(files, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest())
        def run(command, **kwargs): return subprocess.run(command, env=dict(os.environ, HOME=str(self.home)), **kwargs)
        result = setup.install_control(bundle, self.home, run)
        self.assertFalse(result['control_enabled'])
        entry = self.home / '.local/share/sparkmanager-control/current/spark_control.py'
        request = {'version': 1, 'id': 'disabled-check', 'method': 'action', 'params': {}}
        response = run([sys.executable, '-B', str(entry)], input=json.dumps(request), capture_output=True, text=True, timeout=10)
        self.assertEqual(json.loads(response.stdout)['error']['code'], 'control_rejected')
        self.assertFalse((self.home / '.local/state/sparkmanager-control/actions.sqlite').exists())

    def test_ownership_preflight_requires_actual_disabled_control_configuration(self):
        state = self.home / '.local/state/sparkmanager'; state.mkdir(mode=0o700, parents=True)
        path = state / 'control.json'
        control = {'version': 1, 'enabled': False, 'generation': 'owner-one', 'roles': {'head': 'head', 'worker': 'worker', 'business': 'business'}}
        path.write_text(json.dumps(control)); path.chmod(0o600)
        snapshot = {'execute_modes': False, 'nonterminal_tasks': 0, 'worker_alive': True, 'fleet': {'local_node': 'head', 'peers': {}}}
        with patch.object(setup, 'control_preflight', return_value=snapshot):
            self.assertEqual(setup.ownership_preflight(self.home, control)['control'], control)
            for changed in (dict(control, enabled=True), dict(control, generation='other'), dict(control, roles=dict(control['roles'], head='worker'))):
                path.write_text(json.dumps(changed))
                with self.assertRaises(ValueError): setup.ownership_preflight(self.home, control)
            path.write_text(json.dumps(control)); path.chmod(0o644)
            with self.assertRaises(ValueError): setup.ownership_preflight(self.home, control)

    def test_ownership_accepts_absent_and_explicit_closed_runtime_profile(self):
        state = self.home / '.local/state/sparkmanager'; state.mkdir(mode=0o700, parents=True)
        path = state / 'control.json'
        base = {'version': 1, 'enabled': False, 'generation': 'owner-one', 'roles': {'head': 'head', 'worker': 'worker', 'business': 'business'}}
        with patch.object(setup, 'control_preflight', return_value={}):
            for actual, requested in ((dict(base, runtime_probes=False), base), (base, dict(base, runtime_probes=False))):
                path.write_text(json.dumps(actual)); path.chmod(0o600)
                self.assertEqual(setup.ownership_preflight(self.home, requested)['control'], actual)
            for invalid in (True, 0, None, 'false'):
                path.write_text(json.dumps(dict(base, runtime_probes=invalid)))
                with self.assertRaises(ValueError): setup.ownership_preflight(self.home, base)

    def test_closed_model_profile_is_normalized_without_granting_execution(self):
        base={'version':1,'enabled':False,'generation':'owner-one','roles':{'head':'head','worker':'worker','business':'business'}}
        self.assertEqual(setup.closed_control(base),setup.closed_control(dict(base,model_probes=False)))
        for value in (True,0,None,'false'):
            with self.subTest(value=value),self.assertRaises(ValueError):setup.closed_control(dict(base,model_probes=value))

    def test_completion_profile_is_closed_for_bootstrap(self):
        base={'version':1,'enabled':False,'generation':'owner-one','roles':{'head':'head','worker':'worker','business':'business'}}
        self.assertEqual(setup.closed_control(base),setup.closed_control(dict(base,completion_recovery=False)))
        for value in (True,0,None,'false'):
            with self.subTest(value=value),self.assertRaises(ValueError):setup.closed_control(dict(base,completion_recovery=value))

    def test_configure_preserves_closed_profile_and_refuses_active_or_invalid_profile(self):
        state = self.home / '.local/state/sparkmanager'; state.mkdir(mode=0o700, parents=True)
        fleet = {'version': 1, 'local_node': 'head', 'peers': {'worker': {}, 'business': {}}}
        (state / 'fleet.json').write_text(json.dumps(fleet))
        base = {'version': 1, 'enabled': False, 'generation': 'owner-one', 'roles': {'head': 'head', 'worker': 'worker', 'business': 'business'}}
        path = state / 'control.json'
        setup.configure_control(dict(base, runtime_probes=False), self.home)
        self.assertEqual(json.loads(path.read_text()), dict(base, runtime_probes=False))
        for invalid in (True, 0, None, 'false'):
            path.write_text(json.dumps(dict(base, runtime_probes=invalid))); before = path.read_bytes()
            with self.assertRaises(ValueError): setup.configure_control(base, self.home)
            self.assertEqual(path.read_bytes(), before)

    def test_control_preflight_rejects_live_runtime_verification_capability(self):
        state = self.home / '.local/state/sparkmanager'; state.mkdir(mode=0o700, parents=True)
        database = state / 'control.sqlite'
        with sqlite3.connect(database) as db: db.execute('CREATE TABLE tasks(status TEXT)')
        database.chmod(0o600)
        (state / 'fleet.json').write_text(json.dumps({'version': 1, 'local_node': 'head', 'peers': {}}))
        (state / 'fleet.json').chmod(0o600)
        def run(command, **kwargs):
            request = json.loads(kwargs['input'])
            return subprocess.CompletedProcess(command, 0, json.dumps({'version': 1, 'id': request['id'], 'ok': True,
                'result': {'execute_modes': False, 'verify_recipe_runtime': True, 'worker': {'alive': True}}}), '')
        with self.assertRaises(ValueError): setup.control_preflight(self.home, run)

    def test_installs_only_control_component_and_verifies_disabled_capabilities(self):
        result = setup.install_control(self.bundle, self.home, run=self.runner)
        self.assertFalse(result['control_enabled'])
        self.assertTrue((self.home / '.local/share/sparkmanager-control/current/spark_control.py').is_file())
        self.assertFalse((self.home / '.local/share/sparkmanager-node/current').exists())
        self.assertEqual(json.loads(self.calls[0][1]['input'])['method'], 'capabilities')
        self.assertTrue(all('systemctl' not in command for command, _ in self.calls))

    def test_unconfirmed_runtime_primary_blocks_component_replacement(self):
        setup.install_control(self.bundle, self.home, run=self.runner)
        folder = self.home/'.local/state/sparkmanager-control/runtime'; folder.mkdir(mode=0o700)
        path = folder/'runtime.sqlite'
        with sqlite3.connect(path) as db:
            db.execute('CREATE TABLE runtime_probes(result TEXT)'); db.execute('INSERT INTO runtime_probes VALUES (NULL)')
        path.chmod(0o600)
        with self.assertRaises(ValueError): setup.install_control(self.bundle, self.home, run=self.runner)

    def test_real_runtime_bundle_reports_closed_feature_and_denies_probe(self):
        import os
        root = Path(__file__).resolve().parents[1]; legacy = self.home/'spark-mode'; legacy.mkdir()
        names = ('remote_agent.py', 'resources.py', 'production_routes.py', 'power_control.py')
        for name in (*names, 'manifest.json'): (legacy/name).write_text('{}')
        paths = ('agents/__init__.py', 'agents/control_rpc.py', 'agents/writer_guard.py', 'core/__init__.py', 'core/database.py',
                 'agents/runtime_control.py', 'agents/runtime_sandbox.py', 'agents/model_runtime.py', 'agents/model_inventory.py')
        files = {name: (root/name).read_text() for name in paths}
        policy = dict(self.policy, version=1, legacy_root=str(legacy), files={name: hashlib.sha256((legacy/name).read_bytes()).hexdigest() for name in names},
                      manifest_sha256=hashlib.sha256((legacy/'manifest.json').read_bytes()).hexdigest())
        bundle = dict(self.bundle, version='0.6.0', files=files, policy=policy, digest=hashlib.sha256(json.dumps(files, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest())
        def run(command, **kwargs): return subprocess.run(command, env=dict(os.environ, HOME=str(self.home)), **kwargs)
        setup.install_control(bundle, self.home, run)
        entry = self.home/'.local/share/sparkmanager-control/current/spark_control.py'
        request = {'version': 1, 'id': 'runtime-caps', 'method': 'capabilities', 'params': {}}
        result = json.loads(run([sys.executable, '-B', str(entry)], input=json.dumps(request), capture_output=True, text=True, timeout=10).stdout)['result']
        self.assertEqual(result['runtime_probe_protocol'], 1); self.assertFalse(result['runtime_probes'])
        request.update(method='runtime.probe', params={})
        response = json.loads(run([sys.executable, '-B', str(entry)], input=json.dumps(request), capture_output=True, text=True, timeout=10).stdout)
        self.assertEqual(response['error']['code'], 'control_rejected')
        self.assertFalse((self.home/'.local/state/sparkmanager-control/actions.sqlite').exists())

    def test_installer_rejects_enabling_policy_and_unknown_code_paths(self):
        self.bundle['policy'] = dict(self.policy, enabled=True)
        with self.assertRaises(ValueError): setup.install_control(self.bundle, self.home, run=self.runner)
        self.bundle['policy'] = self.policy
        self.bundle['files']['../outside.py'] = '# 不受管路径'
        with self.assertRaises(ValueError): setup.install_control(self.bundle, self.home, run=self.runner)
        self.assertEqual(self.calls, [])

    def test_failure_restores_policy_and_release(self):
        setup.install_control(self.bundle, self.home, run=self.runner)
        current = self.home / '.local/share/sparkmanager-control/current'; before = current.readlink()
        self.bad_capability = True
        with self.assertRaises(RuntimeError): setup.install_control(dict(self.bundle, version='0.4.1'), self.home, run=self.runner)
        self.assertEqual(current.readlink(), before)
        self.assertEqual(json.loads((self.home / '.local/state/sparkmanager-control/policy.json').read_text()), self.policy)

    def test_enabled_policy_or_active_operation_prevents_replacement(self):
        setup.install_control(self.bundle, self.home, run=self.runner)
        state = self.home / '.local/state/sparkmanager-control'; policy = state / 'policy.json'
        policy.write_text(json.dumps(dict(self.policy, enabled=True)))
        with self.assertRaises(ValueError): setup.install_control(self.bundle, self.home, run=self.runner)
        policy.write_text(json.dumps(self.policy))
        with setup.setup_lock(state.resolve(), 'operation.lock'):
            with self.assertRaises(ValueError): setup.install_control(self.bundle, self.home, run=self.runner)

    def test_interrupted_node_action_prevents_install_even_without_live_lock(self):
        setup.install_control(self.bundle, self.home, run=self.runner)
        path = self.home / '.local/state/sparkmanager-control/actions.sqlite'
        with sqlite3.connect(path) as db:
            db.execute('CREATE TABLE node_actions(status TEXT)'); db.execute("INSERT INTO node_actions VALUES ('running')")
        for status in ('running', 'unconfirmed', 'unknown'):
            with self.subTest(status=status):
                with sqlite3.connect(path) as db: db.execute('UPDATE node_actions SET status=?', (status,))
                with self.assertRaises(ValueError): setup.install_control(self.bundle, self.home, run=self.runner)

    def test_same_generation_cannot_rebind_node_identity_or_role(self):
        setup.install_control(self.bundle, self.home, run=self.runner)
        state = self.home / '.local/state/sparkmanager-control'; policy = state / 'policy.json'
        current = self.home / '.local/share/sparkmanager-control/current'
        before = (policy.read_bytes(), current.readlink())
        database = state / 'actions.sqlite'
        with sqlite3.connect(database) as db:
            db.execute('CREATE TABLE node_actions(status TEXT,result TEXT)')
            db.execute("INSERT INTO node_actions VALUES ('succeeded','retained-receipt')")
        def accepts_new_identity(args, **kwargs):
            result = self.runner(args, **kwargs); value = json.loads(result.stdout)
            installed = json.loads(policy.read_text())
            value['result'].update(node_id=installed['node_id'], role=installed['role'])
            return subprocess.CompletedProcess(args, 0, json.dumps(value), '')
        for changed in ({'node_id': 'worker-renamed'}, {'role': 'head'}):
            with self.subTest(changed=changed):
                with self.assertRaises(ValueError):
                    setup.install_control(dict(self.bundle, policy=dict(self.policy, **changed)), self.home, run=accepts_new_identity)
                self.assertEqual((policy.read_bytes(), current.readlink()), before)
                with sqlite3.connect(database) as db:
                    self.assertEqual(db.execute('SELECT result FROM node_actions').fetchone()[0], 'retained-receipt')

    def test_control_authorization_cannot_reuse_readonly_public_key(self):
        setup.authorize_reader(self.pub1, self.home)
        keys = self.home / '.ssh/authorized_keys'; before = keys.read_text()
        with self.assertRaises(ValueError): setup.authorize_control(self.pub1, self.home)
        self.assertEqual(keys.read_text(), before)
        setup.authorize_control(self.pub2, self.home)
        self.assertTrue(keys.read_text().startswith(before)); self.assertIn('sparkmanager-control/current/spark_control.py', keys.read_text())
        once = keys.read_text(); setup.authorize_control(self.pub2, self.home); self.assertEqual(keys.read_text(), once)

    def test_coordinator_configuration_is_disabled_and_preserves_readonly_identity(self):
        state = self.home / '.local/state/sparkmanager'; state.mkdir(mode=0o700, parents=True)
        (state / 'ssh').mkdir(mode=0o700); key = state / 'ssh/readonly_ed25519'; key.write_text('must-stay'); key.chmod(0o600)
        fleet = {'version': 1, 'local_node': 'head', 'peers': {'worker': {'host': '192.0.2.12', 'user': 'spark', 'port': 22}, 'business': {'host': '192.0.2.13', 'user': 'spark', 'port': 22}}}
        (state / 'fleet.json').write_text(json.dumps(fleet)); (state / 'fleet.json').chmod(0o600)
        control = {'version': 1, 'enabled': False, 'generation': 'owner-one', 'roles': {'head': 'head', 'worker': 'worker', 'business': 'business'}}
        setup.configure_control(control, self.home)
        self.assertFalse(json.loads((state / 'control.json').read_text())['enabled']); self.assertEqual(key.read_text(), 'must-stay')
        with self.assertRaises(ValueError): setup.configure_control(dict(control, enabled=True), self.home)
        before = (state / 'control.json').read_bytes()
        with self.assertRaises(ValueError):
            setup.configure_control(dict(control, roles=dict(control['roles'], worker='business', business='worker')), self.home)
        self.assertEqual((state / 'control.json').read_bytes(), before)
