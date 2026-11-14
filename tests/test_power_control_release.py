"""完整电源Node候选包须独立启动、默认关闭并兼容既有协议。"""
import copy
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agents.download_control import component_pins, CONTROL_FILES
from core.database import canonical
import test_download_packaging as packaging
import test_model_control_release as model_release
import test_provision_controls as provisioning
import test_runtime_transport as cpu
import test_model_transport as gpu
import test_download_transport as downloads
import test_runtime as modes
import test_control_setup as installation

ROOT=Path(__file__).resolve().parent.parent
setup=packaging.setup


class PowerControlReleaseTests(unittest.TestCase):
    def setUp(self):
        self.fixture=model_release.ModelControlReleaseTests();self.fixture.setUp();self.addCleanup(self.fixture.doCleanups)
        self.home=self.fixture.home;self.policy=copy.deepcopy(self.fixture.policy)
        self.policy['power']=dict(enabled=False,helper_sha256=hashlib.sha256((ROOT/'agents/power_worker.py').read_bytes()).hexdigest())
        files={name:(ROOT/name).read_text() for name in (*CONTROL_FILES,'agents/power_control.py','agents/maintenance_control.py')}
        digest=hashlib.sha256(canonical(files).encode()).hexdigest()
        self.policy['downloads']=dict(enabled=False,roots={},allowed_hosts=[],reserve_bytes=8*1024**3,component_digest=digest)
        self.bundle=dict(version='0.11.0',files=files,digest=digest,policy=self.policy)
    def test_provision_latest_complete_package_and_closed_root_pin(self):
        fixture=provisioning.ProvisionControlTests();fixture.setUp()
        provisioning.provision.provision_controls(fixture.config,fixture.control,fixture.invoke)
        bundles=[request['bundle'] for _,request in fixture.calls if request['action']=='install_control']
        self.assertEqual(len(bundles),3)
        for bundle in bundles:
            self.assertEqual(bundle['version'],'0.16.0');self.assertEqual(set(bundle['files']),set(self.bundle['files'])|{'agents/ingress_control.py','core/ingress_gates.py','core/ingress_legacy.py','agents/ingress_migration.py','agents/maintenance_recovery.py'})
            self.assertEqual(bundle['policy']['power'],self.policy['power'])
            self.assertFalse(bundle['policy']['enabled'])
        self.assertEqual(set(setup.control_files('0.11.0')),set(self.bundle['files']))
        self.assertEqual(set(setup.control_files('0.9.0')),set(CONTROL_FILES))
    def test_actual_complete_installed_entry_stays_closed_and_does_not_create_intent(self):
        result=setup.install_control(self.bundle,self.home,self.fixture.run_entry)
        self.assertEqual(result['version'],'0.11.0')
        caps=setup.control_caps(self.home,'worker','owner-one',self.bundle['digest'],self.fixture.run_entry)
        self.assertEqual(caps['maintenance_protocol'],1);self.assertIs(caps['maintenance_preparation'],False);self.assertEqual(caps['power_protocol'],1);self.assertIs(caps['power_maintenance'],False)
        self.assertIs(caps['downloads'],False);self.assertIs(caps['model_probes'],False)
        entry=self.home/'.local/share/sparkmanager-control/current/spark_control.py'
        response=self.fixture.run_entry([sys.executable,'-B',str(entry)],input=canonical(dict(version=1,id='power-closed',method='power.describe',params={})),capture_output=True,text=True,timeout=4)
        value=json.loads(response.stdout);self.assertTrue(value['ok'],value);self.assertFalse(value['result']['enabled']);self.assertEqual(value['result']['actions'],[])
        preparation=self.fixture.run_entry([sys.executable,'-B',str(entry)],input=canonical(dict(version=1,id='prepare-closed',method='maintenance.describe',params={})),capture_output=True,text=True,timeout=4)
        prepared=json.loads(preparation.stdout);self.assertTrue(prepared['ok'],prepared);self.assertEqual(prepared['result']['protocol_version'],1);self.assertFalse(prepared['result']['enabled'])
        self.assertFalse((self.home/'.local/state/sparkmanager-control/actions.sqlite').exists())
        installed=entry.parent.resolve()
        self.assertTrue(component_pins(type('Node',(),dict(component_root=installed,policy=self.policy))())())
        (installed/'agents/power_control.py').write_text('# 外部变化\n')
        with self.assertRaises(ValueError):component_pins(type('Node',(),dict(component_root=installed,policy=self.policy))())
    def test_installer_rejects_power_enabled_even_when_main_gate_is_closed(self):
        fixture=installation.ControlSetupTests();fixture.setUp();self.addCleanup(fixture.doCleanups)
        fixture.policy['power']=dict(self.policy['power'],enabled=True)
        with self.assertRaises(ValueError):setup.install_control(fixture.bundle,fixture.home,fixture.runner)
        self.assertEqual(fixture.calls,[])
        self.assertFalse((self.home/'.local/share/sparkmanager-control/current').exists())
    def test_installer_checks_new_power_capability_before_accepting_release(self):
        for change in [dict(power_protocol=None),dict(power_maintenance=True),dict(maintenance_protocol=None),dict(maintenance_preparation=True)]:
            def runner(command,**kwargs):
                result=self.fixture.run_entry(command,**kwargs);value=json.loads(result.stdout);value['result'].update(change)
                return subprocess.CompletedProcess(command,result.returncode,canonical(value),result.stderr)
            with self.subTest(change=change),self.assertRaises(RuntimeError):setup.install_control(self.bundle,self.home,runner)
            self.assertFalse((self.home/'.local/share/sparkmanager-control/current').exists())
    def test_upgrade_and_handoff_reject_independent_open_power_gate(self):
        self.fixture.legacy.rename(self.home/'spark-mode');self.policy['legacy_root']=str(self.home/'spark-mode')
        state=self.home/'.local/state/sparkmanager-control';state.mkdir(parents=True,mode=0o700)
        original=dict(self.policy,power=dict(self.policy['power'],enabled=True));path=state/'policy.json';path.write_text(canonical(original));path.chmod(0o600)
        with self.assertRaises(ValueError):setup.install_control(self.bundle,self.home,self.fixture.run_entry)
        with self.assertRaisesRegex(ValueError,'电源'):setup.writer_context(self.home,'worker','owner-one',allow_enabled=True)
        self.assertEqual(json.loads(path.read_text()),original)
    def test_pending_power_intent_prevents_install_and_keeps_original_history(self):
        state=self.home/'.local/state/sparkmanager-control';state.mkdir(parents=True,mode=0o700)
        path=state/'actions.sqlite'
        with sqlite3.connect(path) as db:
            db.execute('CREATE TABLE node_actions(action_id TEXT PRIMARY KEY,request TEXT,status TEXT,result TEXT)')
            db.execute('INSERT INTO node_actions VALUES (?,?,?,NULL)',('pending-power',canonical(dict(kind='power.schedule')),'running'))
        before=path.read_bytes()
        with self.assertRaises(ValueError):setup.install_control(self.bundle,self.home,self.fixture.run_entry)
        self.assertEqual(path.read_bytes(),before)
    def test_cpu_protocol_accepts_new_release_and_retains_exact_digest_pin(self):
        fixture=cpu.RuntimeTransportTests();fixture.setUp();self.addCleanup(fixture.doCleanups);fixture.component_version='0.11.0';spec=fixture.spec()
        self.assertTrue(fixture.transport.exchange('worker',fixture.request(),spec)['ok']);fixture.digest='f'*64
        with self.assertRaises(ValueError):fixture.transport.exchange('worker',fixture.request(),spec)
    def test_gpu_protocol_accepts_new_release_and_retains_exact_digest_pin(self):
        fixture=gpu.ModelTransportTests();fixture.setUp();self.addCleanup(fixture.doCleanups);fixture.component_version='0.11.0';spec=fixture.spec()
        self.assertTrue(fixture.transport.exchange('worker',fixture.request(),spec)['ok']);fixture.digest='f'*64
        with self.assertRaises(ValueError):fixture.transport.exchange('worker',fixture.request(),spec)
    def test_download_protocol_accepts_new_release_and_retains_exact_digest_pin(self):
        fixture=downloads.DownloadTransportTests();fixture.setUp();self.addCleanup(fixture.doCleanups)
        original=fixture.runner
        def runner(command,**kwargs):
            response=original(command,**kwargs);value=json.loads(response.stdout)
            if json.loads(kwargs['input'])['method']=='capabilities':value['result']['component_version']='0.11.0'
            return subprocess.CompletedProcess(command,response.returncode,canonical(value),response.stderr)
        fixture.transport.runner=runner
        spec=fixture.spec();self.assertTrue(fixture.transport.exchange('worker',fixture.request(),spec)['ok']);fixture.digest='f'*64
        with self.assertRaises(ValueError):fixture.transport.exchange('worker',fixture.request(),spec)
    def test_mode_runtime_accepts_new_release_with_manager_identity(self):
        fixture=modes.RuntimeTests();fixture.setUp();self.addCleanup(fixture.doCleanups)
        fixture.defects={node:dict(component_version='0.11.0') for node in ('head','worker','business')}
        fixture.runtime.configure_execution(fixture.service,fixture.root,home=fixture.home,runner=fixture.runner)
        self.assertIsNotNone(fixture.service.mode_adapter_factory)
