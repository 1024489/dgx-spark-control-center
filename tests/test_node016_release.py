"""0.16 节点包携带只读恢复联锁，且旧组件摘要保持兼容。"""
import hashlib
import json
import subprocess
import tempfile
from types import SimpleNamespace
from agents.download_control import component_pins
import test_ingress_migration as ingress
from controller.runtime_transport import RuntimeControlTransport
from controller.model_transport import ModelControlTransport
from controller.download_transport import DownloadControlTransport
from controller.power_transport import PowerControlTransport
from controller.maintenance_transport import MaintenanceControlTransport
import unittest
from pathlib import Path
from core.database import canonical
import test_provision_controls as provisioning
import test_power_control_release as release

ROOT = Path(__file__).resolve().parents[1]

class Node016ReleaseTests(unittest.TestCase):
    def fixture(self, kind):
        f = kind(); f.setUp(); self.addCleanup(f.doCleanups); return f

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
            with self.subTest(bad=bad), self.assertRaises(RuntimeError):
                release.setup.install_control(bundle, f.home, runner)

    def test_component_pin_and_ingress_include_new_source(self):
        f, bundle = self.bundle016()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve(); root.chmod(0o700)
            for name, raw in dict(bundle['files'], **{'release.json': canonical(dict(version='0.16.0', digest=bundle['digest']))}).items():
                path = root / name; path.parent.mkdir(parents=True, exist_ok=True, mode=0o700); path.write_text(raw); path.chmod(0o600)
            node = SimpleNamespace(component_root=root, policy=dict(downloads=dict(component_digest=bundle['digest'])))
            self.assertTrue(component_pins(node)())
            target = root / 'agents/maintenance_recovery.py'; target.write_text(target.read_text() + '\n# 来源变化\n')
            with self.assertRaises(ValueError): component_pins(node)
        f = self.fixture(ingress.IngressMigrationTests)
        root = f.fixture.node.component_root
        target = root / 'agents/maintenance_recovery.py'; target.write_text((ROOT / 'agents/maintenance_recovery.py').read_text()); target.chmod(0o600)
        files = dict(f.migration.component(), **{'agents/maintenance_recovery.py': target.read_text()})
        digest = hashlib.sha256(canonical(files).encode()).hexdigest()
        (root / 'release.json').write_text(canonical(dict(version='0.16.0', digest=digest)))
        f.migration.expected_component = digest
        self.assertEqual(f.migration.component(), files)
        target.write_text(target.read_text() + '\n# 来源变化\n')
        with self.assertRaises(ValueError): f.migration.component()

    def test_existing_fixed_channels_accept_only_known_versions(self):
        control = dict(roles=dict(head='head', worker='worker', business='business'), generation='owner-one', runtime_probes=True, model_probes=True, downloads=True, power_maintenance=True)
        caps = dict(component_version='0.16.0', component_digest='a'*64, enabled=True, writer=dict(prepared=True, owner='manager', generation='owner-one'), runtime_probe_protocol=1, runtime_probes=True, model_probe_protocol=1, model_validation_bindings=['qwen'], model_probes=True, download_protocol=1, downloads=True, download_features=['catalog','verify','close','ordered_reports','resume_cas'], power_protocol=1, power_maintenance=True, maintenance_protocol=1, maintenance_preparation=True)
        client = SimpleNamespace(control=control, capabilities=lambda _: dict(caps))
        for kind in (RuntimeControlTransport, ModelControlTransport, DownloadControlTransport, PowerControlTransport, MaintenanceControlTransport):
            obj = object.__new__(kind)
            with self.subTest(kind=kind.__name__):
                self.assertEqual(obj.capabilities(client, 'worker', True)['component_version'], '0.16.0')
                caps['component_version'] = '0.17.0'
                with self.assertRaises(ValueError): obj.capabilities(client, 'worker', False)
                caps['component_version'] = '0.16.0'
