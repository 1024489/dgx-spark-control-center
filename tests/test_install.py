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
        return subprocess.CompletedProcess(args, 3 if 'is-active' in args else 0, '', '')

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
        def active(args, **kwargs): return subprocess.CompletedProcess(args, 0, '', '')
        with self.assertRaisesRegex(ValueError, '运行'):
            installer.install_bundle(payload(), self.home, active)
        self.assertEqual((self.home / '.local/share/sparkmanager/current').readlink(), previous)
