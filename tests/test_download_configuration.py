"""下载开关参与全部关闭配置与引导预检，缺省兼容旧关闭配置。"""
import json
import subprocess
from pathlib import Path
import tempfile
import unittest

import test_download_packaging as packaging
import test_provision_controls as provision_fixture
import test_install as install_fixture
import test_takeover as takeover_fixture


class DownloadConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.fixture=provision_fixture.ProvisionControlTests();self.fixture.setUp();self.config=self.fixture.config;self.control=self.fixture.control

    def test_closed_control_accepts_missing_or_false_and_rejects_every_nonfalse(self):
        self.assertEqual(packaging.setup.closed_control(self.control),packaging.setup.closed_control(dict(self.control,downloads=False)))
        for value in (True,0,None,'false'):
            with self.subTest(value=value),self.assertRaises(ValueError):packaging.setup.closed_control(dict(self.control,downloads=value))

    def test_control_provision_accepts_explicit_false_and_rejects_nonfalse(self):
        self.assertFalse(provision_fixture.provision.provision_controls(self.config,dict(self.control,downloads=False),self.fixture.invoke)['control_enabled'])
        for value in (True,0,None,'false'):
            with self.subTest(value=value),self.assertRaises(ValueError):provision_fixture.provision.validate_control(self.config,dict(self.control,downloads=value))

    def test_installer_refuses_enabled_or_unknown_download_profile(self):
        with tempfile.TemporaryDirectory() as temporary:
            home=Path(temporary);path=home/'.local/state/sparkmanager/control.json';path.parent.mkdir(mode=0o700,parents=True);path.write_text(json.dumps(dict(self.control,downloads=False)));path.chmod(0o600);install_fixture.installer.confirm_control_closed(home)
            for value in (True,0,None,'false'):
                path.write_text(json.dumps(dict(self.control,downloads=value)))
                with self.subTest(value=value),self.assertRaises(ValueError):install_fixture.installer.confirm_control_closed(home)

    def test_preflight_refuses_live_download_execution_even_if_other_profiles_closed(self):
        self.fixture.bad_preflight={'download_models':True}
        with self.assertRaises(ValueError):provision_fixture.provision.provision_controls(self.config,self.control,self.fixture.invoke)
        self.assertEqual([request['action'] for node,request in self.fixture.calls],['control_preflight'])

    def test_writer_preparation_refuses_latent_enabled_download_profile(self):
        node=takeover_fixture.TakeoverTests();node.setUp();self.addCleanup(node.doCleanups);path=node.state/'policy.json';policy=json.loads(path.read_text());policy['downloads']=dict(enabled=True,roots={},allowed_hosts=[],reserve_bytes=1024**3,component_digest=node.digest);path.write_text(json.dumps(policy));before=path.read_bytes()
        with self.assertRaises(ValueError):packaging.setup.writer_context(node.home,'head','owner-one')
        self.assertEqual(path.read_bytes(),before);self.assertFalse((node.state/'takeover.json').exists())

    def test_started_service_validation_rejects_enabled_or_unknown_download_state(self):
        bundle=install_fixture.payload()
        for value in (True,0,None,'false'):
            def run(command,**kwargs):return subprocess.CompletedProcess(command,0,json.dumps(dict(version=1,id='installation-check',ok=True,result=dict(component_digest=bundle['digest'],server_version=bundle['version'],execute_modes=False,download_models=value,worker=dict(alive=True)))), '')
            with self.subTest(value=value),self.assertRaises(ValueError):install_fixture.installer.verify_started(Path('/isolated-release'),bundle,run)
