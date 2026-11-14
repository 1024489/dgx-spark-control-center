"""迁移开关须加入既有安装、引导和交接的全部关闭屏障。"""
import json
import sqlite3
import subprocess
import unittest

import test_install as install
import test_control_setup as setup
import test_provision_controls as provision


class IngressInstallGateTests(unittest.TestCase):
    def fixture(self,kind):
        value=kind();value.setUp();self.addCleanup(value.doCleanups);return value

    def test_installer_accepts_absent_false_and_rejects_open_or_nonboolean_migration(self):
        f=self.fixture(setup.ControlSetupTests);state=f.home/'.local/state/sparkmanager';state.mkdir(parents=True,mode=0o700);path=state/'control.json'
        for value in ({'enabled':False},{'enabled':False,'ingress_migration':False}):
            path.write_text(json.dumps(value));path.chmod(0o600);install.installer.confirm_control_closed(f.home)
        for value in (True,0,None,'false'):
            path.write_text(json.dumps(dict(enabled=False,ingress_migration=value)))
            with self.subTest(value=value),self.assertRaises(ValueError):install.installer.confirm_control_closed(f.home)

    def test_bootstrap_schemas_accept_only_missing_or_closed_migration(self):
        f=self.fixture(provision.ProvisionControlTests)
        for value in (dict(f.control),dict(f.control,ingress_migration=False)):
            setup.setup.closed_control(value);provision.provision.validate_control(f.config,value)
        for value in (True,0,None,'false'):
            for validate in (setup.setup.closed_control,lambda c:provision.provision.validate_control(f.config,c)):
                with self.subTest(value=value),self.assertRaises(ValueError):validate(dict(f.control,ingress_migration=value))

    def test_actual_preflight_rejects_live_migration_capability_before_provisioning(self):
        f=self.fixture(setup.ControlSetupTests);state=f.home/'.local/state/sparkmanager';state.mkdir(parents=True,mode=0o700)
        with sqlite3.connect(state/'control.sqlite') as db:db.execute('CREATE TABLE tasks(status TEXT)')
        (state/'control.sqlite').chmod(0o600);path=state/'fleet.json';path.write_text(json.dumps(dict(version=1,local_node='head',peers={})));path.chmod(0o600)
        def run(args,**kwargs):
            request=json.loads(kwargs['input']);return subprocess.CompletedProcess(args,0,json.dumps(dict(version=1,id=request['id'],ok=True,result=dict(execute_modes=False,ingress_migration=True,worker=dict(alive=True)))), '')
        with self.assertRaises(ValueError):setup.setup.control_preflight(f.home,run)

    def test_provision_stops_at_preflight_when_migration_is_active(self):
        f=self.fixture(provision.ProvisionControlTests);f.bad_preflight=dict(ingress_migration=True)
        with self.assertRaises(ValueError):provision.provision.provision_controls(f.config,f.control,f.invoke)
        self.assertEqual([r['action'] for _,r in f.calls],['control_preflight'])

    def test_started_service_migration_capability_must_be_missing_or_explicitly_false(self):
        f=self.fixture(setup.ControlSetupTests);bundle=install.payload()
        def run_for(value):
            def run(args,**kwargs):
                caps=dict(component_digest=bundle['digest'],server_version=bundle['version'],execute_modes=False,worker=dict(alive=True));caps.update(value)
                return subprocess.CompletedProcess(args,0,json.dumps(dict(version=1,id='installation-check',ok=True,result=caps)), '')
            return run
        for value in ({},{'ingress_migration':False}):install.installer.verify_started(f.home,bundle,run_for(value))
        for value in (True,0,None,'false'):
            with self.subTest(value=value),self.assertRaises(ValueError):install.installer.verify_started(f.home,bundle,run_for(dict(ingress_migration=value)))
