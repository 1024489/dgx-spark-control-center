"""GPU持久任务引用原配方、完整权重和必需包证据，不授予部署资格。"""
import copy
import json
import time
import unittest
from unittest.mock import patch

from controller.file_checks import sha
from controller.model_validation_tasks import ModelValidationStore, ModelValidations
import test_recipe_runtime as runtime_fixture
import test_recipe_runtime_dependencies as dependency_fixture


class ModelTransport:
    def __init__(self):self.generation='owner-one';self.pin='8'*64;self.calls=[];self.enabled=True
    def ready(self):return self.enabled
    def context(self,nodes,write=False):
        if write and not self.enabled:raise ValueError('GPU执行关闭')
        return {'generation':self.generation,'nodes':{node:{'transport_pin':self.pin,'component_digest':'9'*64} for node in nodes}}


class ModelValidationTaskTests(unittest.TestCase):
    call=runtime_fixture.RecipeRuntimeTests.call

    def setUp(self):
        runtime_fixture.RecipeRuntimeTests.setUp(self)
        plan=dependency_fixture.RuntimeDependencyTests.declare(self,'uni')
        payload={key:plan[key] for key in ('recipe_id','revision','assessment_task_id','control_generation','plan_sha256')}
        task=self.store.submit_runtime(self.admin.identity,'model-parent-runtime',payload,plan)
        self.checks.run(task['id']);self.runtime_id=task['id'];self.runtime_store=self.store
        self.store=ModelValidationStore(self.root/'control.sqlite');self.transport=ModelTransport()
        self.models=ModelValidations(self.store,self.checks,self.transport)

    def plan(self):return self.models.preview(self.recipe['id'],self.recipe['revision'],self.runtime_id)

    def submit(self,key='model'):
        plan=self.plan();payload={name:plan[name] for name in ('recipe_id','revision','runtime_task_id','control_generation','plan_sha256')}
        return self.store.submit_model(self.admin.identity,key,payload,plan)

    def test_preview_binds_exact_parent_source_manifest_profile_and_control(self):
        plan=self.plan();spec=plan['spec'];node=plan['node_id']
        self.assertEqual(plan['runtime_task_id'],self.runtime_id);self.assertEqual(plan['node_id'],'n1')
        self.assertEqual(plan['recipe_sha256'],sha(self.recipe));self.assertEqual(spec['source']['model_config_sha256'],'d'*64)
        parent=self.runtime_store.checkpoints(self.runtime_id)
        self.assertEqual(spec['manifest_sha256'],parent['runtime-plan']['assessment_plan']['file_plan']['nodes'][node]['manifest']['manifest_sha256'])
        self.assertEqual(spec['profile']['engine_args']['max_model_len'],65536)
        self.assertEqual(spec['transport_pin'],'8'*64);self.assertEqual(self.transport.calls,[])

    def test_submission_survives_reopen_and_keeps_parent_reference(self):
        task=self.submit();self.assertEqual(task['action'],'verify_recipe_model');self.assertEqual(task['status'],'queued')
        reopened=ModelValidationStore(self.root/'control.sqlite')
        self.assertEqual(reopened.get(task['id']),task);self.assertEqual(reopened.checkpoints(task['id'])['model-plan'],self.plan())
        with reopened.connect() as db:
            self.assertEqual(db.execute('SELECT runtime_task_id FROM model_validation_refs WHERE task_id=?',(task['id'],)).fetchone()[0],self.runtime_id)

    def test_same_key_reuses_original_after_parent_expiry_but_new_request_does_not(self):
        task=self.submit();plan=self.store.checkpoints(task['id'])['model-plan']
        with patch('controller.model_validation_tasks.time.time',return_value=plan['expires_at']+1):
            self.assertEqual(self.store.submit_model(self.admin.identity,'model',task['payload'],plan)['id'],task['id'])
            with self.assertRaises(ValueError):self.store.submit_model(self.admin.identity,'new',task['payload'],plan)

    def test_tampered_recipe_profile_source_manifest_and_boot_cannot_be_resealed(self):
        original=self.plan()
        changes=[('recipe_sha256','f'*64),('source_id','another-source')]
        for key,value in changes:
            plan=copy.deepcopy(original);plan[key]=value;self.assert_resealed_rejected(plan)
        for key,value in (('manifest_sha256','f'*64),('expected_boot','wrong-boot'),('source',dict(original['spec']['source'],model_config_sha256='f'*64))):
            plan=copy.deepcopy(original);plan['spec'][key]=value;self.assert_resealed_rejected(plan)
        plan=copy.deepcopy(original);plan['spec']['profile']['engine_args']['max_model_len']=32768;self.assert_resealed_rejected(plan)

    def assert_resealed_rejected(self,plan):
        plan['plan_sha256']=sha({key:value for key,value in plan.items() if key!='plan_sha256'})
        payload={key:plan[key] for key in ('recipe_id','revision','runtime_task_id','control_generation','plan_sha256')}
        with self.assertRaises(ValueError):self.store.submit_model(self.admin.identity,'tampered',payload,plan)

    def test_parent_must_be_successful_and_match_this_recipe_revision(self):
        with self.assertRaises(ValueError):self.models.preview(self.recipe['id'],1,self.runtime_id)
        with self.store.connect(write=True) as db:db.execute("UPDATE tasks SET status='failed' WHERE id=?",(self.runtime_id,))
        with self.assertRaises(ValueError):self.plan()

    def test_forged_dependency_summary_cannot_hide_failed_required_import(self):
        with self.store.connect(write=True) as db:
            result=json.loads(db.execute("SELECT payload FROM task_checkpoints WHERE task_id=? AND name='runtime-result'",(self.runtime_id,)).fetchone()[0])
            raw=result['nodes']['n1']['value'];raw.update(status='failed',reason='imports_incomplete')
            raw['packages']['torch']={'imported':False,'version':None,'module_file':None,'error':'ImportError'}
            db.execute("UPDATE task_checkpoints SET payload=? WHERE task_id=? AND name='runtime-result'",(json.dumps(result),self.runtime_id))
        with self.assertRaises(ValueError):self.plan()

    def test_parent_intent_and_report_cannot_rebind_another_source(self):
        with self.store.connect(write=True) as db:
            read=lambda name:json.loads(db.execute('SELECT payload FROM task_checkpoints WHERE task_id=? AND name=?',(self.runtime_id,name)).fetchone()[0])
            intent=read('runtime-intent:n1');report=read('runtime-result');record=read('runtime-node:n1')
            source=dict(intent['request']['params']['source'],container_config_sha256='f'*64)
            intent['request']['params']['source']=source;report['nodes']['n1']['value']['source']=source;record['value']['source']=source
            for name,value in (('runtime-intent:n1',intent),('runtime-result',report),('runtime-node:n1',record)):
                db.execute('UPDATE task_checkpoints SET payload=? WHERE task_id=? AND name=?',(json.dumps(value),self.runtime_id,name))
        with self.assertRaises(ValueError):self.plan()

    def test_parent_report_identity_and_original_node_checkpoint_must_match(self):
        with self.store.connect(write=True) as db:
            original=db.execute("SELECT payload FROM task_checkpoints WHERE task_id=? AND name='runtime-result'",(self.runtime_id,)).fetchone()[0]
        for key,value in (('recipe_id','another-recipe'),('revision',99),('assessment_task_id','another-assessment')):
            changed=json.loads(original);changed[key]=value
            with self.store.connect(write=True) as db:db.execute("UPDATE task_checkpoints SET payload=? WHERE task_id=? AND name='runtime-result'",(json.dumps(changed),self.runtime_id))
            with self.subTest(key=key),self.assertRaises(ValueError):self.plan()
        with self.store.connect(write=True) as db:
            db.execute("UPDATE task_checkpoints SET payload=? WHERE task_id=? AND name='runtime-result'",(original,self.runtime_id))
            db.execute("UPDATE task_checkpoints SET payload='{}' WHERE task_id=? AND name='runtime-node:n1'",(self.runtime_id,))
        with self.assertRaises(ValueError):self.plan()

    def test_withdrawal_and_parent_or_baseline_mutation_reject_new_intent(self):
        plan=self.plan();payload={key:plan[key] for key in ('recipe_id','revision','runtime_task_id','control_generation','plan_sha256')}
        self.store.withdraw(self.admin.identity,'withdrawn','verify_recipe_model',payload)
        with self.assertRaises(ValueError):self.store.submit_model(self.admin.identity,'withdrawn',payload,plan)
        with self.store.connect(write=True) as db:
            db.execute("UPDATE weight_baselines SET payload='{}' WHERE task_id=?",(self.baseline_id,))
        with self.assertRaises(ValueError):self.store.submit_model(self.admin.identity,'changed-parent',payload,plan)

    def test_metadata_revalidation_after_execution_can_outlive_admission_window(self):
        task=self.submit();plan=self.store.checkpoints(task['id'])['model-plan']
        with patch('controller.model_validation_tasks.time.time',return_value=plan['expires_at']+1800),self.store.connect() as db:
            self.store.validate_model_plan(db,task['payload'],plan,fresh=False)
            with self.assertRaises(ValueError):self.store.validate_model_plan(db,task['payload'],plan)

    def test_changed_control_pin_prevents_dispatch_precheck(self):
        plan=self.plan();self.transport.pin='7'*64
        with self.assertRaises(ValueError):self.models.check_current(plan)
        self.assertEqual(self.transport.calls,[])


if __name__=='__main__':unittest.main()
