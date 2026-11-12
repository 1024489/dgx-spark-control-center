"""节点组件安装的路径、完整性和已有服务保护。"""
import hashlib
import importlib.util
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location('install_remote', Path(__file__).parents[1] / 'scripts/install_remote.py')
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


def payload():
    files = {'core/database.py': '# 核心\n', 'controller/daemon.py': '# 服务\n', 'controller/client.py': '# 入口\n', 'agents/readonly_probe.py': '# 只读\n'}
    digest = hashlib.sha256(json.dumps(files, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    return {'version': '0.2.0', 'digest': digest, 'files': files}


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.calls = []

    def run_command(self, args, **kwargs):
        self.calls.append(args)
        if args[-1].endswith('spark_rpc.py'):
            metadata = json.loads((Path(args[-1]).parent / 'release.json').read_text())
            response = {'version': 1, 'id': 'installation-check', 'ok': True,
                        'result': {'component_digest': metadata['digest'], 'server_version': metadata['version'],
                                   'execute_modes': False, 'worker': {'alive': True}}}
            return subprocess.CompletedProcess(args, 0, json.dumps(response), '')
        return subprocess.CompletedProcess(args, 3 if 'is-active' in args else 0, 'ActiveState=inactive\nMainPID=0\n' if 'show' in args else '', '')

    def test_first_install_is_private_and_only_touches_own_service(self):
        result = installer.install_bundle(payload(), self.home, self.run_command)
        base = self.home / '.local/share/sparkmanager'
        self.assertTrue((base / 'current/controller/daemon.py').exists())
        self.assertTrue((base / 'current/spark_rpc.py').exists())
        self.assertEqual(base.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.home / '.config/systemd/user/spark-manager.service').stat().st_mode & 0o777, 0o600)
        self.assertEqual(result['production_execution'], False)
        self.assertFalse(any('docker' in c or 'sudo' in c for c in self.calls))

    def test_modified_payload_is_rejected_before_writes(self):
        data = payload(); data['files']['core/database.py'] += 'changed'
        with self.assertRaises(ValueError): installer.install_bundle(data, self.home, self.run_command)
        self.assertFalse((self.home / '.local/share/sparkmanager').exists())

    def test_path_escape_is_rejected(self):
        data = payload(); data['files']['../../forbidden'] = 'bad'
        with self.assertRaises(ValueError): installer.install_bundle(data, self.home, self.run_command)
        self.assertFalse((self.home / 'forbidden').exists())

    def test_foreign_unit_is_not_overwritten(self):
        unit = self.home / '.config/systemd/user/spark-manager.service'
        unit.parent.mkdir(parents=True); unit.write_text('other application')
        with self.assertRaisesRegex(ValueError, '自有'):
            installer.install_bundle(payload(), self.home, self.run_command)
        self.assertEqual(unit.read_text(), 'other application')

    def test_live_existing_service_is_not_replaced(self):
        installer.install_bundle(payload(), self.home, self.run_command)
        previous = (self.home / '.local/share/sparkmanager/current').readlink()
        def active(args, **kwargs): return subprocess.CompletedProcess(args, 0, 'ActiveState=active\nMainPID=123\n', '')
        with self.assertRaisesRegex(ValueError, '运行'):
            installer.install_bundle(payload(), self.home, active)
        self.assertEqual((self.home / '.local/share/sparkmanager/current').readlink(), previous)


    def test_transitional_or_unknown_service_state_is_not_treated_as_stopped(self):
        installer.install_bundle(payload(), self.home, self.run_command)
        for state in ['activating', 'deactivating', 'unknown']:
            def transitional(args, **kwargs):
                return subprocess.CompletedProcess(args, 3 if 'is-active' in args else 0, 'ActiveState=' + state + '\nMainPID=123\n', '')
            with self.assertRaisesRegex(ValueError, '状态'): installer.install_bundle(payload(), self.home, transitional)
        def bus_failure(args, **kwargs): return subprocess.CompletedProcess(args, 1, '', 'Failed to connect to bus')
        with self.assertRaisesRegex(ValueError, '状态'): installer.install_bundle(payload(), self.home, bus_failure)

    def test_reload_failure_restores_previous_entry_and_unit_and_allows_retry(self):
        installer.install_bundle(payload(), self.home, self.run_command)
        current = self.home / '.local/share/sparkmanager/current'
        unit = self.home / '.config/systemd/user/spark-manager.service'
        before = (current.readlink(), unit.read_text())
        changed = payload(); changed['files']['core/database.py'] += '# 新版\n'
        changed['digest'] = hashlib.sha256(json.dumps(changed['files'], ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        def failing(args, **kwargs):
            if 'daemon-reload' in args: raise subprocess.CalledProcessError(1, args)
            return self.run_command(args, **kwargs)
        with self.assertRaises((RuntimeError, subprocess.SubprocessError)):
            installer.install_bundle(changed, self.home, failing)
        self.assertEqual((current.readlink(), unit.read_text()), before)
        installer.install_bundle(changed, self.home, self.run_command)
        self.assertNotEqual(current.readlink(), before[0])

    def test_repeat_stopped_install_reuses_verified_release(self):
        installer.install_bundle(payload(), self.home, self.run_command)
        installer.install_bundle(payload(), self.home, self.run_command)

    def test_started_service_must_report_the_installed_component_digest(self):
        def wrong_component(args, **kwargs):
            if args[-1].endswith('spark_rpc.py'):
                return subprocess.CompletedProcess(args, 0, '{"version":1,"id":"installation-check","ok":true,"result":{"component_digest":"wrong","server_version":"0.2.0","execute_modes":false,"worker":{"alive":true}}}', '')
            return self.run_command(args, **kwargs)
        with self.assertRaisesRegex(RuntimeError, '安装未完成'):
            installer.install_bundle(payload(), self.home, wrong_component)
        self.assertFalse((self.home / '.local/share/sparkmanager/current').exists())
