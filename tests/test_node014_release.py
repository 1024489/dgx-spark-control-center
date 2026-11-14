"""0.14完整发布来源及各固定通道的兼容边界；不连接设备。"""
import copy
import hashlib
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from agents.download_control import CONTROL_FILES, component_pins
from controller.download_transport import DownloadControlTransport
from controller.maintenance_tasks import MaintenanceStore
from controller.maintenance_transport import MaintenanceControlTransport
from controller.model_transport import ModelControlTransport
from controller.power_transport import PowerControlTransport, fingerprint
from controller.runtime import ConfiguredModeFactory
from controller.runtime_transport import RuntimeControlTransport
from core.database import canonical
import test_provision_controls as provisioning
import test_power_transport as power
import test_power_completion_transport as completion
import test_maintenance_prepared_plan as prepared


class Node014ReleaseTests(unittest.TestCase):
    def fixture(self, kind):
        value=kind();value.setUp();self.addCleanup(value.doCleanups);return value

    def test_default_bootstrap_supplies_complete_015_bundle_and_keeps_gates_closed(self):
        f=self.fixture(provisioning.ProvisionControlTests)
        provisioning.provision.provision_controls(f.config,f.control,f.invoke)
        bundles=[r['bundle'] for _,r in f.calls if r['action']=='install_control']
        expected=set(CONTROL_FILES)|{'agents/maintenance_recovery.py','agents/power_control.py','agents/maintenance_control.py','agents/ingress_control.py','core/ingress_gates.py','core/ingress_legacy.py','agents/ingress_migration.py'}
        self.assertEqual(len(expected),30)
        for bundle in bundles:
            self.assertEqual(bundle['version'],'0.16.0');self.assertEqual(set(bundle['files']),expected)
            self.assertEqual(bundle['digest'],hashlib.sha256(canonical(bundle['files']).encode()).hexdigest())
            self.assertIs(bundle['policy']['enabled'],False);self.assertIs(bundle['policy']['downloads']['enabled'],False);self.assertIs(bundle['policy']['power']['enabled'],False)

    def test_014_download_pins_cover_both_new_modules_and_reject_late_source_changes(self):
        project=Path(__file__).parents[1]
        names=CONTROL_FILES+('agents/power_control.py','agents/maintenance_control.py','agents/ingress_control.py','core/ingress_gates.py','core/ingress_legacy.py','agents/ingress_migration.py')
        contents={name:(project/name).read_text() for name in names};digest=hashlib.sha256(canonical(contents).encode()).hexdigest()
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory).resolve();root.chmod(0o700)
            for name,raw in dict(contents,**{'release.json':canonical(dict(version='0.14.0',digest=digest))}).items():
                target=root/name;target.parent.mkdir(exist_ok=True,mode=0o700);target.write_text(raw);target.chmod(0o600)
            node=SimpleNamespace(component_root=root,policy=dict(downloads=dict(component_digest=digest)))
            for name in ('core/ingress_legacy.py','agents/ingress_migration.py'):
                check=component_pins(node);self.assertTrue(check())
                target=root/name;target.write_text(contents[name]+'\n# 来源改变\n')
                with self.assertRaises(ValueError):check()
                with self.assertRaises(ValueError):component_pins(node)
                target.write_text(contents[name])
            (root/'release.json').write_text(canonical(dict(version='0.17.0',digest=digest)))
            with self.assertRaises(ValueError):component_pins(node)

    def test_all_fixed_channels_accept_014_but_reject_unknown_versions_and_closed_gates(self):
        roles=dict(head='head',worker='worker',business='business')
        control=dict(roles=roles,generation='owner-one',runtime_probes=True,model_probes=True,downloads=True,power_maintenance=True)
        caps=dict(component_version='0.14.0',component_digest='a'*64,enabled=True,writer=dict(prepared=True,owner='manager',generation='owner-one'),runtime_probe_protocol=1,runtime_probes=True,model_probe_protocol=1,model_validation_bindings=['qwen'],model_probes=True,download_protocol=1,downloads=True,download_features=['catalog','verify','close','ordered_reports','resume_cas'],power_protocol=1,power_maintenance=True,maintenance_protocol=1,maintenance_preparation=True)
        client=SimpleNamespace(control=control,capabilities=lambda _:dict(caps))
        for kind,gate in [(RuntimeControlTransport,'runtime_probes'),(ModelControlTransport,'model_probes'),(DownloadControlTransport,'downloads'),(PowerControlTransport,'power_maintenance'),(MaintenanceControlTransport,'power_maintenance')]:
            with self.subTest(channel=kind.__name__):
                transport=object.__new__(kind)
                self.assertEqual(transport.capabilities(client,'worker',True)['component_version'],'0.14.0')
                for version in ('0.14.1','0.17.0','99.0.0'):
                    caps['component_version']=version
                    with self.assertRaises(ValueError):transport.capabilities(client,'worker',False)
                caps['component_version']='0.14.0';control[gate]=False
                with self.assertRaises(ValueError):transport.capabilities(client,'worker',True)
                control[gate]=True
                caps['writer']['owner']='legacy'
                with self.assertRaises(ValueError):transport.capabilities(client,'worker',True)
                caps['writer']['owner']='manager'
        factory=object.__new__(ConfiguredModeFactory);factory.control=control;factory.generation='owner-one';factory.check_nodes(client)
        caps['component_version']='0.17.0'
        with self.assertRaises(ValueError):factory.check_nodes(client)

    def test_014_original_cancel_retains_full_request_after_power_gate_closes(self):
        f=self.fixture(power.PowerTransportTests);f.version='0.14.0';spec=f.spec()
        f.control['power_maintenance']=False;f.write('control.json',f.control)
        self.assertTrue(f.transport.exchange('worker',f.request('power.cancel'),spec)['ok'])
        sent=[r for _,r,_ in f.calls if r['method']=='power.cancel']
        self.assertEqual(sent,[dict(f.request('power.cancel'),params=f.params())])

    def test_014_power_completion_preserves_original_source_and_false_service_claims(self):
        f=self.fixture(completion.PowerCompletionTransportTests);f.version='0.14.0';f.original['component_version']='0.14.0'
        result=f.exchange();self.assertTrue(result['ok']);self.assertFalse(result['result']['services_restored'])
        f.digest='f'*64
        with self.assertRaises(ValueError):f.exchange()

    def test_014_v2_plan_retains_all_three_sources_and_rejects_unknown_version(self):
        f=self.fixture(prepared.PreparedPlanTests);report=f.report()
        for spec in list(report['nodes'].values())+list(report['preparation']['nodes'].values()):spec['component_version']='0.14.0'
        plan=f.store.create_preview('admin',f.request,report,'head',f.authority)
        MaintenanceStore.validate_plan(plan)
        for node in plan['preparation']['nodes']:
            bad=copy.deepcopy(plan);bad['preparation']['nodes'][node]['component_version']='0.17.0'
            bad['plan_sha256']=fingerprint({k:v for k,v in bad.items() if k!='plan_sha256'})
            with self.subTest(node=node),self.assertRaises(ValueError):MaintenanceStore.validate_plan(bad)
