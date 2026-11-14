"""Node0.13完整只读预检查包与既有控制通道兼容。"""
import hashlib
import json
import subprocess
import unittest
from pathlib import Path

import test_power_control_release as power
import test_power_transport as transport
import test_power_completion_transport as completion
import test_maintenance_prepared_rpc as preparation

ROOT=Path(__file__).resolve().parents[1]
NEW={'agents/ingress_control.py','core/ingress_gates.py'}


class IngressPrecheckReleaseTests(unittest.TestCase):
    def test_latest_provision_is_complete_014_and_all_writers_stay_closed(self):
        fixture=power.provisioning.ProvisionControlTests();fixture.setUp();power.provisioning.provision.provision_controls(fixture.config,fixture.control,fixture.invoke)
        bundles=[request['bundle'] for _,request in fixture.calls if request['action']=='install_control'];self.assertEqual(len(bundles),3)
        for bundle in bundles:
            self.assertEqual(bundle['version'],'0.15.0');self.assertEqual(len(bundle['files']),29);self.assertTrue(NEW<=set(bundle['files']));self.assertFalse(bundle['policy']['enabled']);self.assertFalse(bundle['policy']['power']['enabled'])
        self.assertEqual(len(power.setup.control_files('0.12.0')),25);self.assertEqual(set(power.setup.control_files('0.13.0'))-set(power.setup.control_files('0.12.0')),NEW)

    def bundle(self):
        fixture=power.PowerControlReleaseTests();fixture.setUp();self.addCleanup(fixture.doCleanups)
        bundle=fixture.bundle;bundle['version']='0.13.0';bundle['files'].update({name:(ROOT/name).read_text() for name in NEW})
        bundle['digest']=hashlib.sha256(power.canonical(bundle['files']).encode()).hexdigest();bundle['policy']['downloads']['component_digest']=bundle['digest']
        return fixture,bundle

    def test_actual_complete_installed_worker_advertises_no_ingress_mutation(self):
        fixture,bundle=self.bundle();value=power.setup.install_control(bundle,fixture.home,fixture.fixture.run_entry);self.assertEqual(value['version'],'0.13.0')
        caps=power.setup.control_caps(fixture.home,'worker','owner-one',bundle['digest'],fixture.fixture.run_entry)
        self.assertIsNone(caps['ingress_precheck_protocol']);self.assertIs(caps['ingress_precheck'],False);self.assertIs(caps['ingress_migration'],False)

    def test_actual_complete_installed_head_only_advertises_read_protocol(self):
        fixture,bundle=self.bundle();bundle['policy']['role']='head';power.setup.install_control(bundle,fixture.home,fixture.fixture.run_entry)
        caps=power.setup.control_caps(fixture.home,'worker','owner-one',bundle['digest'],fixture.fixture.run_entry)
        self.assertEqual(caps['ingress_precheck_protocol'],1);self.assertIs(caps['ingress_precheck'],True);self.assertIs(caps['ingress_migration'],False);self.assertIs(caps['enabled'],False)

    def test_installer_refuses_open_ingress_migration_claim(self):
        fixture,bundle=self.bundle()
        def runner(args,**kwargs):
            result=fixture.fixture.run_entry(args,**kwargs);value=json.loads(result.stdout);value['result']['ingress_migration']=True;return subprocess.CompletedProcess(args,result.returncode,json.dumps(value),result.stderr)
        with self.assertRaises(RuntimeError):power.setup.install_control(bundle,fixture.home,runner)
        self.assertFalse((fixture.home/'.local/share/sparkmanager-control/current').exists())

    def test_installer_requires_typed_read_only_capabilities(self):
        for role,change in (('worker',dict(ingress_migration=0)),('worker',dict(ingress_precheck=0)),('head',dict(ingress_precheck=1)),('head',dict(ingress_precheck_protocol=True))):
            fixture,bundle=self.bundle();bundle['policy']['role']=role
            def runner(args,**kwargs):
                result=fixture.fixture.run_entry(args,**kwargs);value=json.loads(result.stdout);value['result'].update(change);return subprocess.CompletedProcess(args,result.returncode,json.dumps(value),result.stderr)
            with self.subTest(role=role,change=change),self.assertRaises(RuntimeError):power.setup.install_control(bundle,fixture.home,runner)

    def test_013_keeps_power_and_maintenance_preparation_protocols(self):
        fixture=transport.PowerTransportTests();fixture.setUp();self.addCleanup(fixture.doCleanups);fixture.version='0.13.0';spec=fixture.spec();self.assertTrue(fixture.transport.exchange('worker',fixture.request(),spec)['ok']);self.assertTrue(fixture.transport.exchange('worker',fixture.request('power.cancel'),spec)['ok'])
        fixture=preparation.PreparedRPCTests();fixture.setUp();self.addCleanup(fixture.doCleanups);fixture.bad={node:dict(component_version='0.13.0') for node in ('head','worker','business')};value=fixture.call();self.assertTrue(value['ok'],value)

    def test_013_keeps_original_interlock_completion(self):
        fixture=completion.PowerCompletionTransportTests();fixture.setUp();self.addCleanup(fixture.doCleanups);fixture.version='0.13.0';fixture.original['component_version']='0.13.0'
        self.assertTrue(fixture.transport.exchange('worker',fixture.request(),fixture.original)['ok'])

    def test_013_keeps_cpu_gpu_download_and_mode_protocols(self):
        for kind in ('cpu','gpu','download','mode'):
            with self.subTest(kind=kind):
                if kind=='cpu':
                    fixture=power.cpu.RuntimeTransportTests();fixture.setUp();self.addCleanup(fixture.doCleanups);fixture.component_version='0.13.0';self.assertTrue(fixture.transport.exchange('worker',fixture.request(),fixture.spec())['ok'])
                elif kind=='gpu':
                    fixture=power.gpu.ModelTransportTests();fixture.setUp();self.addCleanup(fixture.doCleanups);fixture.component_version='0.13.0';self.assertTrue(fixture.transport.exchange('worker',fixture.request(),fixture.spec())['ok'])
                elif kind=='download':
                    fixture=power.downloads.DownloadTransportTests();fixture.setUp();self.addCleanup(fixture.doCleanups);original=fixture.transport.runner
                    def runner(args,**kwargs):
                        result=original(args,**kwargs);value=json.loads(result.stdout)
                        if json.loads(kwargs['input'])['method']=='capabilities':value['result']['component_version']='0.13.0'
                        return subprocess.CompletedProcess(args,result.returncode,json.dumps(value),result.stderr)
                    fixture.transport.runner=runner;self.assertTrue(fixture.transport.exchange('worker',fixture.request(),fixture.spec())['ok'])
                else:
                    fixture=power.modes.RuntimeTests();fixture.setUp();self.addCleanup(fixture.doCleanups);fixture.defects={node:dict(component_version='0.13.0') for node in ('head','worker','business')};fixture.runtime.configure_execution(fixture.service,fixture.root,home=fixture.home,runner=fixture.runner);self.assertIsNotNone(fixture.service.mode_adapter_factory)
