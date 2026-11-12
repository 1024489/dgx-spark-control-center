"""节点组件安装范围、独立只读身份与原授权保留合约。"""
import hashlib
import importlib.util
import json
import subprocess
import tempfile
import unittest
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
