"""平台检查任务绑定原配方与完整基线；取消、漂移和中断不发布有效结论。"""
import copy
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from controller.recipe_assessments import AssessmentStore, RecipeAssessments
from controller.file_checks import FileCheckStore, ModelFileChecks, sha
from controller.recipes import RecipeStore
from core.model_sources import resolve_model_source
from core.registry import RegistryStore
from test_file_checks import FakeWeightFleet
from test_model_sources import source_nodes
from test_recipe_platform import runtime
from test_registry import document


class RuntimeFleet(FakeWeightFleet):
    def __init__(self,sources):
        super().__init__(sources); self.runtime_calls=[]; self.after_runtime=lambda:None; self.transform=lambda value:value

    def model_runtime(self,node,binding,expected,*,transport_pin=None):
        self.assert_expected(self.members[node],binding,expected)
        if transport_pin != self.weight_identity(node): raise ValueError('连接已变化')
        value=self.transform(runtime(self.members[node])); self.runtime_calls.append((node,binding,expected))
        self.after_runtime(); return value


class RecipeAssessmentTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/'control.sqlite'; self.recipes=RecipeStore(self.path); self.registry=RegistryStore(self.path)
        registered=self.registry.save(document(),0); nodes=source_nodes()
        for value in nodes.values(): value['observed_at']=time.time()
        self.source=resolve_model_source(registered,nodes,'chat1'); self.sources={'chat1':self.source}
        self.payload={'service_id':'chat1','catalog_revision':1,'source_fingerprint':self.source['fingerprint'],
                      'document':{'name':'可追踪配方','description':'','overrides':{}}}
        task=self.recipes.save_recipe('uid:501','recipe',self.payload,self.source)
        self.recipe=self.recipes.checkpoints(task['id'])['recipe']; self.file_store=FileCheckStore(self.path); self.fleet=RuntimeFleet(self.sources)
        self.files=ModelFileChecks(self.file_store,self.recipes,self.registry,self.fleet,lambda service,revision:self.sources[service])
        plan=self.files.preview(self.recipe['id'],1)
        task=self.file_store.submit_check('uid:501','weights',{'recipe_id':self.recipe['id'],'revision':1,'plan_sha256':plan['plan_sha256']},plan)
        self.files.run(task['id']); self.baseline_id=task['id']
        self.store=AssessmentStore(self.path); self.checks=RecipeAssessments(self.store,self.files)

    def submit(self,key='assessment'):
        plan=self.checks.preview(self.recipe['id'],1,self.baseline_id)
        payload={key:plan[key] for key in ('recipe_id','revision','baseline_task_id','plan_sha256')}
        return self.store.submit_assessment('uid:501',key,payload,plan)

    def result(self,task): return self.store.checkpoints(task['id'])['assessment-result']

    def lock_count(self):
        with self.store.connect() as db: return db.execute('SELECT COUNT(*) FROM resource_locks').fetchone()[0]

    def test_preview_pins_recipe_baseline_manifest_and_transport_without_reading_packages(self):
        plan=self.checks.preview(self.recipe['id'],1,self.baseline_id)
        self.assertEqual(plan['recipe_sha256'],sha(self.recipe)); self.assertEqual(plan['baseline_sha256'],sha(self.file_store.baseline(self.baseline_id)))
        self.assertEqual(plan['file_plan']['nodes']['n1']['transport_pin'],'0'*64); self.assertEqual(self.fleet.runtime_calls,[])
        task=self.submit(); self.assertEqual(task['status'],'queued'); self.assertEqual(task['action'],'assess_recipe')
        self.assertEqual(self.store.checkpoints(task['id'])['assessment-plan'],plan)
        with self.store.connect() as db: self.assertEqual(db.execute('SELECT COUNT(*) FROM recipe_assessment_refs').fetchone()[0],1)

    def test_completed_evidence_does_not_certify_deployment_or_mutate_recipe(self):
        task=self.submit(); self.checks.run(task['id']); result=self.result(task)
        self.assertEqual(self.store.get(task['id'])['status'],'succeeded')
        self.assertEqual(result['recipe_sha256'],sha(self.recipe)); self.assertEqual(result['report']['outcome'],'requires_validation')
        self.assertFalse(result['deployable']); self.assertFalse(result['deployment_verified'])
        self.assertEqual(result['expires_at']-result['checked_at'],600)
        self.assertEqual(len(self.fleet.runtime_calls),2); self.assertEqual(self.lock_count(),0)
        self.assertEqual(self.recipes.get_recipe(self.recipe['id'],1),self.recipe)

    def test_blocking_condition_is_a_completed_check_with_explicit_blocked_outcome(self):
        def change(value): value['host']['gpus'][0]['driver_version']='579.1'; return value
        self.fleet.transform=change; task=self.submit(); self.checks.run(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'succeeded')
        self.assertEqual(self.result(task)['report']['outcome'],'blocked')

    def test_idempotency_survives_restart_and_withdrawal_rejects_late_submission(self):
        first=self.submit(); plan=self.store.checkpoints(first['id'])['assessment-plan']
        repeated=AssessmentStore(self.path).submit_assessment('uid:501','assessment',first['payload'],plan)
        self.assertEqual(first['id'],repeated['id'])
        self.store.withdraw('uid:501','withdrawn','assess_recipe',first['payload'])
        with self.assertRaises(ValueError): self.store.submit_assessment('uid:501','withdrawn',first['payload'],plan)
        with self.assertRaises(ValueError): self.store.submit_assessment('uid:501','assessment',dict(first['payload'],revision=2),plan)

    def test_tampered_plan_and_arbitrary_request_fields_cannot_create_tasks(self):
        plan=self.checks.preview(self.recipe['id'],1,self.baseline_id)
        payload={key:plan[key] for key in ('recipe_id','revision','baseline_task_id','plan_sha256')}
        for changes in ({'path':'/outside'},{'actor':'admin'},{'revision':True}):
            with self.subTest(changes=changes),self.assertRaises(ValueError): self.store.submit_assessment('uid:501','bad',dict(payload,**changes),plan)
        for field in ('recipe_sha256','baseline_sha256'):
            bad=copy.deepcopy(plan); bad[field]='f'*64; bad['plan_sha256']=sha({key:value for key,value in bad.items() if key!='plan_sha256'})
            with self.subTest(field=field),self.assertRaises(ValueError): self.store.submit_assessment('uid:501','bad',dict(payload,plan_sha256=bad['plan_sha256']),bad)
        self.assertEqual(len(self.store.list()),2)

    def test_preview_and_submission_do_not_wait_for_remote_sampling(self):
        with patch.object(self.files,'preview',side_effect=AssertionError('预览不得等待实时节点采样')):
            task=self.submit()
        self.assertEqual(task['status'],'queued'); self.assertEqual(self.fleet.runtime_calls,[])

    def test_queued_read_detects_changed_files_or_different_current_source(self):
        self.fleet.data['n1']=b'changed-size'
        task=self.submit(); self.checks.run(task['id']); self.assertEqual(self.store.get(task['id'])['status'],'failed')
        self.fleet.data['n1']=b'original-weights'; self.sources['chat1']=dict(self.source,fingerprint='f'*64)
        task=self.submit('second'); self.checks.run(task['id']); self.assertEqual(self.store.get(task['id'])['status'],'failed')

    def test_runtime_drift_between_reads_does_not_publish_success(self):
        task=self.submit(); count=[0]
        def change():
            count[0]+=1
            if count[0]==1: self.fleet.transform=lambda value:dict(value,complete=False)
        self.fleet.after_runtime=change; self.checks.run(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'failed')
        self.assertNotIn('assessment-result',self.store.checkpoints(task['id'])); self.assertEqual(self.lock_count(),0)

    def test_file_drift_while_runtime_is_read_does_not_publish_success(self):
        task=self.submit(); self.fleet.after_runtime=lambda:self.fleet.data.update(n1=b'changed-size')
        self.checks.run(task['id']); self.assertEqual(self.store.get(task['id'])['status'],'failed')
        self.assertNotIn('assessment-result',self.store.checkpoints(task['id'])); self.assertEqual(self.lock_count(),0)

    def test_weight_change_during_final_runtime_confirmation_is_rechecked(self):
        task=self.submit(); count=[0]
        def change():
            count[0]+=1
            if count[0]==2: self.fleet.data['n1']=b'changed-after-final-runtime'
        self.fleet.after_runtime=change; self.checks.run(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'failed')
        self.assertNotIn('assessment-result',self.store.checkpoints(task['id']))

    def test_running_cancel_waits_for_current_read_and_never_publishes_a_report(self):
        task=self.submit(); self.fleet.after_runtime=lambda:self.store.request_cancel(task['id'])
        self.checks.run(task['id']); self.assertEqual(self.store.get(task['id'])['status'],'cancelled')
        self.assertEqual(len(self.fleet.runtime_calls),1); self.assertEqual(self.lock_count(),0)
        self.assertNotIn('assessment-result',self.store.checkpoints(task['id']))

    def test_interrupted_readonly_assessment_is_failed_without_repeating_queries(self):
        task=self.submit(); self.store.claim(task['id'],['node:n1']); self.store.transition(task['id'],'running','读取中')
        self.store.reconcile_interrupted(); self.checks.run(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'failed'); self.assertEqual(self.lock_count(),0)
        self.assertEqual(self.fleet.runtime_calls,[])

    def test_resource_conflict_remains_queued_then_progresses_when_released(self):
        holder=self.store.submit('uid:501','holder','inspect',{}); self.store.claim(holder['id'],['node:n1'])
        task=self.submit(); self.checks.run(task['id']); self.assertEqual(self.store.get(task['id'])['status'],'queued')
        self.store.transition(holder['id'],'failed','只读任务已结束'); self.checks.run(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'succeeded')

    def test_new_recipe_revision_does_not_change_an_existing_assessment(self):
        task=self.submit(); edited=copy.deepcopy(self.payload); edited.update(recipe_id=self.recipe['id'],expected_revision=1)
        edited['document']['overrides']={'n1':{'max_model_len':131072}}
        self.recipes.save_recipe('uid:501','revision2',edited,self.source); self.checks.run(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'succeeded')
        self.assertEqual(self.result(task)['recipe_sha256'],sha(self.recipe))
        self.assertEqual(self.result(task)['report']['outcome'],'requires_validation')

    def test_expired_confirmation_is_not_given_a_new_validity_window(self):
        task=self.submit(); clock=[1000.0]; calls=[0]
        def delay():
            calls[0]+=1
            if calls[0]==2: clock[0]+=601
        self.fleet.after_runtime=delay
        with patch('controller.recipe_assessments.time.time',side_effect=lambda:clock[0]): self.checks.run(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'failed')
        self.assertNotIn('assessment-result',self.store.checkpoints(task['id']))

    def test_confirmation_expiring_before_atomic_publication_is_rejected(self):
        task=self.submit(); clock=[1000.0]; original=self.store.complete_assessment
        def delayed(task_id,result): clock[0]+=601; return original(task_id,result)
        with patch('controller.recipe_assessments.time.time',side_effect=lambda:clock[0]),patch.object(self.store,'complete_assessment',side_effect=delayed):
            self.checks.run(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'failed')
        self.assertNotIn('assessment-result',self.store.checkpoints(task['id']))
