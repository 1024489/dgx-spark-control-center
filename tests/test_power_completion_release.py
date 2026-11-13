"""Node0.12完整包、默认关闭收尾协议及既有控制兼容。"""
import json
import subprocess
import unittest
import test_power_control_release as power
import test_power_transport as transport
import test_maintenance_prepared_rpc as preparation


class PowerCompletionReleaseTests(unittest.TestCase):
    def test_latest_provision_is_012_with_closed_completion_protocol(self):
        fixture=power.provisioning.ProvisionControlTests();fixture.setUp();power.provisioning.provision.provision_controls(fixture.config,fixture.control,fixture.invoke)
        bundles=[request['bundle'] for _,request in fixture.calls if request['action']=='install_control'];self.assertEqual(len(bundles),3);self.assertTrue(all(bundle['version']=='0.12.0' for bundle in bundles))
    def test_complete_installed_012_has_default_closed_completion_capability(self):
        fixture=power.PowerControlReleaseTests();fixture.setUp();self.addCleanup(fixture.doCleanups);fixture.bundle['version']='0.12.0';value=power.setup.install_control(fixture.bundle,fixture.home,fixture.fixture.run_entry);self.assertEqual(value['version'],'0.12.0')
        caps=power.setup.control_caps(fixture.home,'worker','owner-one',fixture.bundle['digest'],fixture.fixture.run_entry);self.assertEqual(caps['power_completion_protocol'],1);self.assertIs(caps['power_completion'],False)
    def test_012_still_accepts_original_power_schedule_and_full_cancel(self):
        fixture=transport.PowerTransportTests();fixture.setUp();self.addCleanup(fixture.doCleanups);fixture.version='0.12.0';spec=fixture.spec();self.assertTrue(fixture.transport.exchange('worker',fixture.request(),spec)['ok']);fixture.transport.exchange('worker',fixture.request('power.cancel'),spec)
        sent=[request for _,request,_ in fixture.calls if request['method']=='power.cancel'];self.assertEqual(sent[-1]['params'],fixture.params())
    def test_installer_refuses_wrong_or_open_completion_capability(self):
        for change in (dict(power_completion=True),dict(power_completion_protocol=None)):
            fixture=power.PowerControlReleaseTests();fixture.setUp();self.addCleanup(fixture.doCleanups);fixture.bundle['version']='0.12.0'
            def runner(command,**kwargs):
                result=fixture.fixture.run_entry(command,**kwargs);body=json.loads(result.stdout);body['result'].update(change);return subprocess.CompletedProcess(command,result.returncode,json.dumps(body),result.stderr)
            with self.subTest(change=change),self.assertRaises(RuntimeError):power.setup.install_control(fixture.bundle,fixture.home,runner)
            self.assertFalse((fixture.home/'.local/share/sparkmanager-control/current').exists())
    def test_012_maintains_preparation_and_persistent_full_plan(self):
        fixture=preparation.PreparedRPCTests();fixture.setUp();self.addCleanup(fixture.doCleanups);fixture.bad={node:dict(component_version='0.12.0') for node in ('head','worker','business')};value=fixture.call();self.assertTrue(value['ok'],value);self.assertEqual(value['result']['nodes']['worker']['component_version'],'0.12.0')
    def test_012_keeps_cpu_gpu_download_and_mode_protocols(self):
        for case in ('cpu','gpu','download','mode'):
            with self.subTest(case=case):
                if case=='cpu':
                    fixture=power.cpu.RuntimeTransportTests();fixture.setUp();self.addCleanup(fixture.doCleanups);fixture.component_version='0.12.0';self.assertTrue(fixture.transport.exchange('worker',fixture.request(),fixture.spec())['ok'])
                elif case=='gpu':
                    fixture=power.gpu.ModelTransportTests();fixture.setUp();self.addCleanup(fixture.doCleanups);fixture.component_version='0.12.0';self.assertTrue(fixture.transport.exchange('worker',fixture.request(),fixture.spec())['ok'])
                elif case=='download':
                    fixture=power.downloads.DownloadTransportTests();fixture.setUp();self.addCleanup(fixture.doCleanups);original=fixture.transport.runner
                    def runner(command,**kwargs):
                        response=original(command,**kwargs);body=json.loads(response.stdout)
                        if json.loads(kwargs['input'])['method']=='capabilities':body['result']['component_version']='0.12.0'
                        return subprocess.CompletedProcess(command,response.returncode,json.dumps(body),response.stderr)
                    fixture.transport.runner=runner;self.assertTrue(fixture.transport.exchange('worker',fixture.request(),fixture.spec())['ok'])
                else:
                    fixture=power.modes.RuntimeTests();fixture.setUp();self.addCleanup(fixture.doCleanups);fixture.defects={node:dict(component_version='0.12.0') for node in ('head','worker','business')};fixture.runtime.configure_execution(fixture.service,fixture.root,home=fixture.home,runner=fixture.runner);self.assertIsNotNone(fixture.service.mode_adapter_factory)
