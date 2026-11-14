"""发布包包含校验任务实现并使用独立的新版本。"""
import contextlib
import hashlib
import importlib.util
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from controller.rpc import RPCService


class ReleaseBundleTests(unittest.TestCase):
    def test_weight_task_release_has_new_version_and_complete_modules(self):
        project=Path(__file__).parents[1]
        spec=importlib.util.spec_from_file_location('deploy_weight_release',project/'scripts/deploy-controller.py')
        deploy=importlib.util.module_from_spec(spec); spec.loader.exec_module(deploy)
        with tempfile.TemporaryDirectory() as folder:
            config=Path(folder)/'config.json'
            config.write_text(json.dumps({'nodes':[{'id':'head','host':'192.0.2.1','user':'spark'}]}))
            calls=[]
            def run(command,**kwargs):
                calls.append((command,json.loads(kwargs['input'])))
                return subprocess.CompletedProcess(command,0,'{}','')
            with patch('sys.argv',['deploy','--config',str(config),'--node','head']),patch.object(deploy.subprocess,'run',side_effect=run),contextlib.redirect_stdout(io.StringIO()):
                deploy.main()
            bundle=calls[0][1]; self.assertEqual(bundle['version'],'0.64.0')
            self.assertIn('controller/ingress_schema.py',bundle['files'])
            self.assertIn('core/ingress_gates.py',bundle['files'])
            self.assertIn('core/ingress_legacy.py',bundle['files'])
            self.assertIn('controller/ingress_transport.py',bundle['files'])
            self.assertIn('controller/ingress_tasks.py',bundle['files'])
            self.assertIn('controller/maintenance_evidence.py',bundle['files']);self.assertIn('controller/maintenance_power.py',bundle['files']);self.assertIn('controller/maintenance_preparation.py',bundle['files']);self.assertIn('controller/maintenance_transport.py',bundle['files']);self.assertEqual(len(bundle['files']),57);self.assertIn('controller/maintenance_drain.py', bundle['files']);self.assertIn('controller/maintenance_tasks.py', bundle['files']);self.assertIn('core/maintenance.py', bundle['files']);self.assertIn('core/maintenance_recovery_plan.py',bundle['files']);self.assertIn('controller/power_transport.py',bundle['files'])
            self.assertIn('core/node_storage.py', bundle['files'])
            self.assertIn('controller/storage.py', bundle['files'])
            self.assertIn('controller/schedules.py', bundle['files'])
            self.assertIn('controller/backups.py', bundle['files'])
            self.assertIn('controller/backup_tasks.py', bundle['files'])
            self.assertIn('controller/diagnostic_access.py', bundle['files'])
            self.assertIn('controller/alerts.py', bundle['files'])
            self.assertIn('controller/configuration_tasks.py', bundle['files'])
            self.assertIn('controller/file_checks.py',bundle['files'])
            self.assertIn('controller/usage_source.py',bundle['files']); self.assertIn('core/usage.py',bundle['files'])
            self.assertIn('controller/recipe_assessments.py',bundle['files']); self.assertIn('core/recipe_platform.py',bundle['files'])
            self.assertIn('controller/recipe_runtime.py',bundle['files']); self.assertIn('controller/runtime_transport.py',bundle['files'])
            self.assertIn('core/runtime_requirements.py',bundle['files'])
            self.assertIn('controller/model_validation_tasks.py',set(bundle['files']))
            self.assertIn('agents/model_inference.py',set(bundle['files']))
            encoded=json.dumps(bundle['files'],ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()
            self.assertEqual(bundle['digest'],hashlib.sha256(encoded).hexdigest())
            with tempfile.TemporaryDirectory() as isolated:
                release=Path(isolated)
                for name,content in bundle['files'].items():
                    path=release/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_text(content)
                result=subprocess.run(['python3','-I','-B','-c','import sys;sys.path.insert(0,sys.argv[1]);from controller.ingress_tasks import IngressStore,IngressJobs,IngressRecoveryStore,IngressRecoveryJobs;from controller.ingress_transport import IngressMigrationTransport;from controller.maintenance_power import MaintenancePower;from controller.maintenance_preparation import MaintenancePreparations;from controller.maintenance_transport import MaintenanceControlTransport;from controller.maintenance_drain import MaintenanceDrainAdapter;from controller.maintenance_tasks import MaintenanceStore;from controller.model_validation_tasks import ModelValidationStore,ModelValidations;from controller.configuration_tasks import ConfigurationStore;from controller.alerts import AlertStore;from controller.daemon import ControllerServer',str(release)],cwd=release,capture_output=True,text=True,timeout=10)
                self.assertEqual(result.returncode,0,result.stderr)

    def test_development_fallback_version_matches_release(self):
        with tempfile.TemporaryDirectory() as folder: self.assertEqual(RPCService(folder).server_version,'0.64.0')

    def test_maintenance_observation_protocol_advertises_boot_evidence_without_recovery_claim(self):
        from controller.rpc import Principal
        with tempfile.TemporaryDirectory() as folder:
            value=RPCService(folder).handle(dict(version=1,id='evidence-caps',method='system.capabilities',params={}),Principal('uid:501','viewer'))['result']
            self.assertTrue(value['ingress_history_plans'])
            self.assertEqual(value['ingress_recovery_plan_versions'],[1,2,3])
            self.assertEqual(value['maintenance_observation_versions'],[1,2]);self.assertTrue(value['maintenance_boot_evidence']);self.assertEqual(value['maintenance_actions'],[])
