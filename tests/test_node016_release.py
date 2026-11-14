"""0.16 节点包携带只读恢复联锁，且旧组件摘要保持兼容。"""
import hashlib
import json
import subprocess
import unittest
from pathlib import Path
from core.database import canonical
import test_node015_release as old
import test_provision_controls as provisioning
import test_power_control_release as release

ROOT = Path(__file__).resolve().parents[1]

class Node016ReleaseTests(old.Node015ReleaseTests):
    def bundle016(self):
        f = self.fixture(release.PowerControlReleaseTests)
        names = set(provisioning.provision.CONTROL_FILES) | {'agents/maintenance_recovery.py'}
        files = {name: (ROOT / name).read_text() for name in names}
        digest = hashlib.sha256(canonical(files).encode()).hexdigest()
        return f, dict(f.bundle, version='0.16.0', files=files, digest=digest,
                       policy=dict(f.policy, downloads=dict(f.policy['downloads'], component_digest=digest)))

    def test_new_provision_includes_recovery_source(self):
        f = self.fixture(provisioning.ProvisionControlTests)
        provisioning.provision.provision_controls(f.config, f.control, f.invoke)
        bundles = [request['bundle'] for _, request in f.calls if request['action'] == 'install_control']
        self.assertEqual(len(bundles), 3)
        for bundle in bundles:
            self.assertEqual(bundle['version'], '0.16.0')
            self.assertEqual(len(bundle['files']), 30)
            self.assertIn('agents/maintenance_recovery.py', bundle['files'])
            self.assertFalse(bundle['policy']['enabled'])
            self.assertEqual(bundle['digest'], hashlib.sha256(canonical(bundle['files']).encode()).hexdigest())

    def test_closed_install_requires_strict_recovery_protocol(self):
        f, bundle = self.bundle016()
        release.setup.install_control(bundle, f.home, f.fixture.run_entry)
        caps = release.setup.control_caps(f.home, 'worker', 'owner-one', bundle['digest'], f.fixture.run_entry)
        self.assertIs(type(caps['maintenance_recovery_interlock_protocol']), int)
        self.assertEqual(caps['maintenance_recovery_interlock_protocol'], 1)
        self.assertIs(caps['maintenance_recovery_interlocks'], False)
        for bad in (None, True, False, 2):
            f, bundle = self.bundle016()
            def runner(args, **kwargs):
                result = f.fixture.run_entry(args, **kwargs)
                body = json.loads(result.stdout)
                body['result']['maintenance_recovery_interlock_protocol'] = bad
                return subprocess.CompletedProcess(args, result.returncode, json.dumps(body), result.stderr)
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                release.setup.install_control(bundle, f.home, runner)
