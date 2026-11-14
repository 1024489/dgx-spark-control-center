"""0.15 节点包完整、能力严格且保留已有固定协议；设备均为夹具。"""
import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from core.database import canonical
from agents.download_control import component_pins
from controller.download_transport import DownloadControlTransport
from controller.maintenance_transport import MaintenanceControlTransport
from controller.model_transport import ModelControlTransport
from controller.power_transport import PowerControlTransport
from controller.runtime_transport import RuntimeControlTransport
from controller.runtime import ConfiguredModeFactory
import test_power_control_release as release
import test_provision_controls as provisioning
import test_ingress_migration as ingress

ROOT=Path(__file__).resolve().parents[1]

class Node015ReleaseTests(unittest.TestCase):
    def fixture(self,kind):
        f=kind();f.setUp();self.addCleanup(f.doCleanups);return f
    def bundle(self):
        f=self.fixture(release.PowerControlReleaseTests)
        files={name:(ROOT/name).read_text() for name in provisioning.provision.CONTROL_FILES if name != 'agents/maintenance_recovery.py'}
        digest=hashlib.sha256(canonical(files).encode()).hexdigest()
        bundle=dict(f.bundle,version='0.15.0',files=files,digest=digest,policy=dict(f.policy,downloads=dict(f.policy['downloads'],component_digest=digest)))
        return f,bundle
    def test_provision_supplies_new_version_with_exact_full_bundle(self):
        f=self.fixture(provisioning.ProvisionControlTests);provisioning.provision.provision_controls(f.config,f.control,f.invoke)
        bundles=[request['bundle'] for _,request in f.calls if request['action']=='install_control']
        self.assertEqual(len(bundles),3)
        for bundle in bundles:
            self.assertEqual(bundle['version'],'0.16.0');self.assertEqual(set(bundle['files']),set(provisioning.provision.CONTROL_FILES));self.assertFalse(bundle['policy']['enabled'])
            self.assertEqual(bundle['digest'],hashlib.sha256(canonical(bundle['files']).encode()).hexdigest())
    def test_real_closed_install_advertises_fence_and_rejects_wrong_type(self):
        f,bundle=self.bundle();value=release.setup.install_control(bundle,f.home,f.fixture.run_entry);self.assertEqual(value['version'],'0.15.0')
        caps=release.setup.control_caps(f.home,'worker','owner-one',bundle['digest'],f.fixture.run_entry)
        self.assertEqual(caps['power_completion_cancel_fence'],1);self.assertIs(type(caps['power_completion_cancel_fence']),int);self.assertFalse(caps['power_completion'])
        for bad in (None,True,False,2):
            f,bundle=self.bundle()
            def runner(args,**kwargs):
                result=f.fixture.run_entry(args,**kwargs);body=json.loads(result.stdout);body['result']['power_completion_cancel_fence']=bad
                return subprocess.CompletedProcess(args,result.returncode,json.dumps(body),result.stderr)
            with self.subTest(bad=bad),self.assertRaises(RuntimeError):release.setup.install_control(bundle,f.home,runner)
    def test_business_node_keeps_power_fence_unavailable(self):
        f,bundle=self.bundle();bundle['policy']['role']='business'
        path=Path(bundle['policy']['legacy_root'])/'dify_agent.py';path.write_text('# 业务节点夹具\n')
        bundle['policy']['files']=dict(bundle['policy']['files'],**{'dify_agent.py':hashlib.sha256(path.read_bytes()).hexdigest()})
        release.setup.install_control(bundle,f.home,f.fixture.run_entry)
        caps=release.setup.control_caps(f.home,'worker','owner-one',bundle['digest'],f.fixture.run_entry)
        self.assertIsNone(caps['power_completion_cancel_fence']);self.assertFalse(caps['power_completion'])

    def test_download_pin_covers_complete_015_sources(self):
        files={name:(ROOT/name).read_text() for name in provisioning.provision.CONTROL_FILES if name != 'agents/maintenance_recovery.py'};digest=hashlib.sha256(canonical(files).encode()).hexdigest()
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory).resolve();root.chmod(0o700)
            for name,raw in dict(files,**{'release.json':canonical(dict(version='0.15.0',digest=digest))}).items():
                path=root/name;path.parent.mkdir(parents=True,exist_ok=True,mode=0o700);path.write_text(raw);path.chmod(0o600)
            node=SimpleNamespace(component_root=root,policy=dict(downloads=dict(component_digest=digest)));self.assertTrue(component_pins(node)())
            target=root/'agents/power_control.py';target.write_text(files['agents/power_control.py']+'\n# 变化\n')
            with self.assertRaises(ValueError):component_pins(node)

    def test_all_fixed_channels_accept_015_and_unknown_still_rejected(self):
        control=dict(roles=dict(head='head',worker='worker',business='business'),generation='owner-one',runtime_probes=True,model_probes=True,downloads=True,power_maintenance=True)
        caps=dict(component_version='0.15.0',component_digest='a'*64,enabled=True,writer=dict(prepared=True,owner='manager',generation='owner-one'),runtime_probe_protocol=1,runtime_probes=True,model_probe_protocol=1,model_validation_bindings=['qwen'],model_probes=True,download_protocol=1,downloads=True,download_features=['catalog','verify','close','ordered_reports','resume_cas'],power_protocol=1,power_maintenance=True,maintenance_protocol=1,maintenance_preparation=True)
        client=SimpleNamespace(control=control,capabilities=lambda _:dict(caps))
        for kind in (RuntimeControlTransport,ModelControlTransport,DownloadControlTransport,PowerControlTransport,MaintenanceControlTransport):
            obj=object.__new__(kind)
            with self.subTest(kind=kind.__name__):self.assertEqual(obj.capabilities(client,'worker',True)['component_version'],'0.15.0')
        factory=object.__new__(ConfiguredModeFactory);factory.control=control;factory.generation='owner-one';factory.check_nodes(client)
    def test_ingress_original_component_015_supports_exact_digest(self):
        f=self.fixture(ingress.IngressMigrationTests);path=f.fixture.node.component_root/'release.json'
        path.write_text(canonical(dict(version='0.15.0',digest=f.component_digest)))
        self.assertTrue(f.migration.component())
        before=f.preview();self.assertEqual(before['component_version'],'0.15.0');self.assertEqual(before['ingress_migration_protocol'],2)

if __name__=='__main__':unittest.main()
