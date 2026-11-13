"""本地可审阅安装包，构建不调用sudo或部署设备。"""
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT = Path(__file__).parents[1]


class PowerHelperPackageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='power-package-'); self.addCleanup(self.tmp.cleanup)
        self.output = Path(self.tmp.name)/'待审批安装包'
    def run_package(self):
        return subprocess.run([sys.executable, '-I', '-B', str(PROJECT/'scripts/package-power-helper.py'), '--output-dir', str(self.output)], cwd=self.tmp.name, capture_output=True, text=True, timeout=10)
    def build(self):
        result = self.run_package(); self.assertEqual(result.returncode, 0, result.stderr); return json.loads(result.stdout)
    def test_package_contains_exact_helper_installer_and_independent_checksums(self):
        result = self.build(); self.assertEqual(set(path.name for path in self.output.iterdir()), {'component.json','install-power-helper.py','README.md','manifest.json'})
        bundle = json.loads((self.output/'component.json').read_text()); self.assertEqual(bundle['source'], (PROJECT/'agents/power_worker.py').read_text())
        self.assertEqual(bundle['sha256'], hashlib.sha256((PROJECT/'agents/power_worker.py').read_bytes()).hexdigest())
        self.assertEqual((self.output/'install-power-helper.py').read_bytes(), (PROJECT/'scripts/power_helper_install.py').read_bytes())
        manifest = json.loads((self.output/'manifest.json').read_text())
        self.assertEqual(manifest['component_digest'], bundle['digest']); self.assertEqual(result['component_digest'], bundle['digest'])
        for name, sha in manifest['files'].items(): self.assertEqual(hashlib.sha256((self.output/name).read_bytes()).hexdigest(), sha)
        self.assertIn(bundle['digest'], (self.output/'README.md').read_text()); self.assertIn('默认关闭', (self.output/'README.md').read_text())
    def test_same_package_rebuild_does_not_change_existing_bytes(self):
        first = self.build(); before = {path.name:path.read_bytes() for path in self.output.iterdir()}
        second = self.build(); self.assertEqual(first, second); self.assertEqual(before, {path.name:path.read_bytes() for path in self.output.iterdir()})
    def test_modified_or_extra_file_is_preserved_and_rebuild_refused(self):
        self.build(); file = self.output/'install-power-helper.py'; file.write_text('管理员修改')
        result = self.run_package(); self.assertNotEqual(result.returncode, 0); self.assertEqual(file.read_text(), '管理员修改')
        note = self.output/'other.txt'; note.write_text('其他文件'); result = self.run_package()
        self.assertNotEqual(result.returncode, 0); self.assertEqual(note.read_text(), '其他文件')
    def test_symlink_output_is_not_followed(self):
        target = Path(self.tmp.name)/'other'; target.mkdir(); self.output.symlink_to(target, target_is_directory=True)
        result = self.run_package(); self.assertNotEqual(result.returncode, 0); self.assertEqual(list(target.iterdir()), [])
