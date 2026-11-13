"""GPU控制包在隔离安装后能导入完整驱动，并保持所有执行能力关闭。"""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import test_control_setup as installation
import test_provision_controls as provisioning


class ModelControlReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.home=Path(self.temp.name);self.project=Path(__file__).resolve().parents[1]
        self.legacy=self.home/'legacy';self.legacy.mkdir()
        names=('remote_agent.py','resources.py','production_routes.py','power_control.py')
        for name in names:(self.legacy/name).write_text('# 固定旧组件\n')
        (self.legacy/'manifest.json').write_text('{"role":"worker","containers":{}}')
        self.policy={'version':1,'node_id':'worker','role':'worker','generation':'owner-one','enabled':False,'legacy_root':str(self.legacy),
            'files':{name:hashlib.sha256((self.legacy/name).read_bytes()).hexdigest() for name in names},
            'manifest_sha256':hashlib.sha256((self.legacy/'manifest.json').read_bytes()).hexdigest()}
        files={name:(self.project/name).read_text() for name in installation.setup.control_files('0.8.0')}
        digest=hashlib.sha256(json.dumps(files,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
        self.bundle={'version':'0.8.0','files':files,'digest':digest,'policy':self.policy}

    def run_entry(self,command,**kwargs):
        return subprocess.run(command,env=dict(os.environ,HOME=str(self.home)),cwd=str(self.home),**kwargs)

    def test_new_control_release_includes_gpu_and_transitive_dependencies(self):
        fixture=provisioning.ProvisionControlTests();fixture.setUp()
        provisioning.provision.provision_controls(fixture.config,fixture.control,fixture.invoke)
        bundles=[request['bundle'] for _,request in fixture.calls if request['action']=='install_control']
        required={'agents/model_control.py','agents/model_sandbox.py','agents/model_inference.py','agents/weight_files.py',
                  'core/model_validation.py','core/model_sources.py','core/modes.py','core/runtime_requirements.py'}
        self.assertTrue(all(bundle['version']=='0.10.1' and required<=set(bundle['files']) for bundle in bundles))

    def test_actual_isolated_bundle_imports_model_entry_and_remains_closed(self):
        installation.setup.install_control(self.bundle,self.home,self.run_entry)
        entry=self.home/'.local/share/sparkmanager-control/current/spark_control.py'
        request={'version':1,'id':'model-caps','method':'capabilities','params':{}}
        def exchange():
            result=self.run_entry([sys.executable,'-B',str(entry)],input=json.dumps(request),capture_output=True,text=True,timeout=10)
            self.assertEqual(result.returncode,0,result.stderr)
            return json.loads(result.stdout)
        caps=exchange()['result'];self.assertEqual(caps['model_probe_protocol'],1)
        self.assertEqual(caps['model_validation_bindings'],['qwen']);self.assertIs(caps['model_probes'],False)
        self.assertIs(caps['runtime_probes'],False)
        for method in ('model.probe','model.recover'):
            request['method']=method;response=exchange()
            self.assertEqual(response['error']['code'],'control_rejected',response)
        self.assertFalse((self.home/'.local/state/sparkmanager-control/actions.sqlite').exists())
        caps=installation.setup.control_caps(self.home,'worker','owner-one',self.bundle['digest'],self.run_entry)
        self.assertEqual(caps['component_version'],'0.8.0')

    def test_installer_rejects_missing_or_enabled_model_capabilities(self):
        for change in ({'model_probes':True},{'model_probe_protocol':None},{'model_validation_bindings':[]}):
            with self.subTest(change=change):
                def runner(command,**kwargs):
                    result=self.run_entry(command,**kwargs);value=json.loads(result.stdout);value['result'].update(change)
                    return subprocess.CompletedProcess(command,result.returncode,json.dumps(value),result.stderr)
                with self.assertRaises(RuntimeError):installation.setup.install_control(self.bundle,self.home,runner)
                self.assertFalse((self.home/'.local/share/sparkmanager-control/current').is_symlink())
                self.assertFalse((self.home/'.local/state/sparkmanager-control/policy.json').exists())


if __name__=='__main__':unittest.main()
