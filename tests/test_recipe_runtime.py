"""协调隔离导入绑定原证据；未知动作保留锁，恢复只清理原编号。"""
import copy
import sqlite3
import time
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from controller.recipe_runtime import RuntimeStore, RecipeRuntimes, validate_node_result
import test_assessment_rpc as assessment_fixture
from test_runtime_sandbox import imports


class RuntimeTransport:
    def __init__(self):
        self.enabled=True; self.generation='owner-one'; self.pin='1'*64; self.calls=[]
        self.results={}; self.lost=False; self.unknown=False; self.recover_unknown=False; self.rejected=False
        self.on_probe=lambda:None

    def ready(self): return self.enabled

    def context(self,nodes,write=False):
        if write and not self.ready(): raise ValueError('隔离控制已关闭')
        return {'generation':self.generation,'nodes':{node:{'transport_pin':self.pin,'component_digest':'2'*64} for node in nodes}}

    def exchange(self,node,request,spec):
        if spec['transport_pin']!=self.pin: raise ValueError('控制连接已变化')
        method=request['method']; params=request['params']; self.calls.append((node,copy.deepcopy(request)))
        if method=='receipt':
            response=self.results.get(params['action_id'])
            return {'ok':True,'result':{'action_id':params['action_id'],'status':'succeeded' if response else 'running','response':response}}
        if not self.enabled: raise ValueError('隔离控制关闭')
        if method=='runtime.recover':
            if self.recover_unknown: raise OSError('恢复回执未知')
            value=self.result(params,status='failed',reason='interrupted')
            self.results[params['action_id']]={'ok':True,'result':value}
            return {'ok':True,'result':value}
        if self.rejected: return {'ok':False,'error':{'code':'control_rejected'}}
        self.on_probe()
        value=self.result(params)
        if not self.unknown: self.results[params['action_id']]={'ok':True,'result':value}
        if self.lost or self.unknown: raise OSError('原动作回执丢失')
        return {'ok':True,'result':value}

    @staticmethod
    def result(params,status='succeeded',reason=None):
        value=imports() if status=='succeeded' else {}
        return dict(value,version=1,origin='isolated_image_imports',status=status,reason=reason,
                    action_id=params['action_id'],image_id=params['source']['image_id'],boot_id=params['expected_boot'],container_id='f'*64,
                    cleanup_confirmed=True,model_loaded=False,deployment_verified=False,deployable=False,
                    node_id=params['node_id'],generation=params['generation'],task_id=params['task_id'],source=params['source'])


class RecipeRuntimeTests(unittest.TestCase):
    call=assessment_fixture.AssessmentRPCTests.call

    def setUp(self):
        assessment_fixture.AssessmentRPCTests.setUp(self)
        plan=self.service.recipe_assessments.preview(self.recipe['id'],1,self.baseline_id)
        payload={key:plan[key] for key in ('recipe_id','revision','baseline_task_id','plan_sha256')}
        task=self.service.assessment_store.submit_assessment(self.admin.identity,'platform',payload,plan)
        self.service.recipe_assessments.run(task['id']); self.assessment_id=task['id']
        self.store=RuntimeStore(self.root/'control.sqlite'); self.transport=RuntimeTransport()
        self.checks=RecipeRuntimes(self.store,self.service.recipe_assessments,self.transport)

    def plan(self): return self.checks.preview(self.recipe['id'],1,self.assessment_id)

    def submit(self,key='runtime'):
        plan=self.plan(); payload={key:plan[key] for key in ('recipe_id','revision','assessment_task_id','control_generation','plan_sha256')}
        return self.store.submit_runtime(self.admin.identity,key,payload,plan)

    def locks(self):
        with self.store.connect() as db: return db.execute('SELECT COUNT(*) FROM resource_locks').fetchone()[0]

    def test_preview_and_submit_bind_exact_assessment_baseline_and_control(self):
        plan=self.plan(); self.assertEqual(plan['assessment_task_id'],self.assessment_id)
        self.assertEqual(plan['control_generation'],'owner-one'); self.assertEqual(plan['nodes']['n1']['transport_pin'],'1'*64)
        self.assertEqual(self.transport.calls,[])
        task=self.submit(); self.assertEqual(self.store.checkpoints(task['id'])['runtime-plan'],plan)
        self.assertEqual(task['status'],'queued')

    def test_imports_complete_has_report_without_deployment_or_recipe_mutation(self):
        task=self.submit(); self.checks.run(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'succeeded'); self.assertEqual(self.locks(),0)
        report=self.store.runtime(task['id']); self.assertFalse(report['deployable']); self.assertFalse(report['deployment_verified'])
        self.assertFalse(report['model_loaded']); self.assertEqual(report['outcome'],'imports_confirmed')
        self.assertEqual(self.service.recipes.get_recipe(self.recipe['id'],1),self.recipe)
        self.assertEqual([request['method'] for _,request in self.transport.calls],['runtime.probe'])

    def test_original_key_retry_withdrawal_and_tampered_plan(self):
        task=self.submit(); plan=self.store.checkpoints(task['id'])['runtime-plan']
        self.assertEqual(self.store.submit_runtime(self.admin.identity,'runtime',task['payload'],plan)['id'],task['id'])
        self.store.withdraw(self.admin.identity,'withdrawn','verify_recipe_runtime',task['payload'])
        with self.assertRaises(ValueError): self.store.submit_runtime(self.admin.identity,'withdrawn',task['payload'],plan)
        bad=copy.deepcopy(plan); bad['nodes']['n1']['expected_boot']='changed'
        with self.assertRaises(ValueError): self.store.submit_runtime(self.admin.identity,'bad',task['payload'],bad)

    def test_old_blocked_or_other_recipe_assessment_cannot_be_used(self):
        with patch('controller.recipe_runtime.time.time',return_value=time.time()+601):
            with self.assertRaises(ValueError): self.plan()
        with self.assertRaises(ValueError): self.checks.preview(self.recipe['id'],2,self.assessment_id)

    def test_connection_or_source_drift_before_dispatch_fails_without_node_actions(self):
        task=self.submit(); self.transport.pin='3'*64; self.checks.run(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'failed'); self.assertEqual(self.transport.calls,[])
        self.assertEqual(self.locks(),0)

    def test_confirmed_rejection_releases_locks_without_claiming_import_success(self):
        task=self.submit(); self.transport.rejected=True; self.checks.run(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'failed'); self.assertEqual(self.locks(),0)

    def test_lost_ack_queries_original_receipt_without_resending_probe(self):
        task=self.submit(); self.transport.lost=True; self.checks.run(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'succeeded')
        requests=[request for _,request in self.transport.calls]
        self.assertEqual([request['method'] for request in requests],['runtime.probe','receipt'])
        self.assertEqual(requests[0]['params']['action_id'],requests[1]['params']['action_id'])

    def test_unknown_action_retains_locks_and_requires_explicit_cleanup_request(self):
        task=self.submit(); self.transport.unknown=True; self.checks.run(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'needs_attention'); self.assertGreater(self.locks(),0)
        self.checks.reconcile(); self.assertEqual(len(self.transport.calls),2)
        self.store.request_recovery(task['id'],self.admin.identity,'cleanup','owner-one'); self.checks.reconcile()
        self.assertEqual(self.store.get(task['id'])['status'],'failed'); self.assertEqual(self.locks(),0)
        self.assertEqual(sum(request['method']=='runtime.probe' for _,request in self.transport.calls),1)
        self.assertEqual(sum(request['method']=='runtime.recover' for _,request in self.transport.calls),1)

    def test_recovery_is_audited_idempotent_and_cannot_bind_different_task(self):
        task=self.submit(); self.transport.unknown=True; self.checks.run(task['id'])
        first=self.store.request_recovery(task['id'],'other-admin','cleanup','owner-one')
        self.assertEqual(self.store.request_recovery(task['id'],'other-admin','cleanup','owner-one'),first)
        with self.assertRaises(ValueError): self.store.request_recovery('missing','other-admin','cleanup','owner-one')
        with self.assertRaises(ValueError): self.store.request_recovery(task['id'],'other-admin','other','changed-owner')
        self.checks.reconcile(); self.assertTrue(any('other-admin' in event['message'] for event in self.store.events(task['id'])))

    def test_unknown_recovery_finishes_one_attempt_but_preserves_original_locks(self):
        task=self.submit(); self.transport.unknown=True; self.checks.run(task['id']); self.transport.recover_unknown=True
        self.store.request_recovery(task['id'],self.admin.identity,'cleanup','owner-one'); self.checks.reconcile()
        count=len(self.transport.calls); self.checks.reconcile(); self.assertEqual(len(self.transport.calls),count)
        self.assertEqual(self.store.get(task['id'])['status'],'needs_attention'); self.assertGreater(self.locks(),0)

    def test_interrupted_runtime_is_not_automatically_reexecuted(self):
        task=self.submit(); self.store.claim(task['id'],['node:n1','source:'+self.recipe['source_id']])
        self.store.transition(task['id'],'running','模拟中断'); self.store.reconcile_interrupted()
        self.assertEqual(self.store.get(task['id'])['status'],'needs_attention'); self.checks.run(task['id'])
        self.assertEqual(self.transport.calls,[])

    def test_cancel_during_probe_stops_at_cleanup_boundary(self):
        task=self.submit(); self.transport.on_probe=lambda:self.store.request_cancel(task['id'])
        self.checks.run(task['id']); self.assertEqual(self.store.get(task['id'])['status'],'cancelled'); self.assertEqual(self.locks(),0)

    def test_stale_recovery_batch_cannot_execute_an_already_completed_request(self):
        task=self.submit(); self.transport.unknown=True; self.checks.run(task['id']); self.transport.recover_unknown=True
        self.store.request_recovery(task['id'],self.admin.identity,'cleanup','owner-one')
        other=RecipeRuntimes(RuntimeStore(self.root/'control.sqlite'),self.service.recipe_assessments,self.transport)
        original=self.store.connect; triggered=[False]
        @contextmanager
        def stale_snapshot(write=False):
            with original(write) as db: yield db
            if not triggered[0]:
                triggered[0]=True; other.reconcile()
        with patch.object(self.store,'connect',stale_snapshot): self.checks.reconcile()
        self.assertEqual(sum(request['method']=='runtime.recover' for _,request in self.transport.calls),1)

    def test_runtime_report_does_not_extend_parent_platform_expiry(self):
        expiry=self.store.checkpoints(self.assessment_id)['assessment-result']['expires_at']
        with patch('controller.recipe_runtime.time.time',return_value=expiry-1):
            task=self.submit(); self.checks.run(task['id'])
        report=self.store.runtime(task['id']); self.assertLessEqual(report['expires_at'],expiry)
        with patch('controller.recipe_runtime.time.time',return_value=expiry+1): self.assertTrue(self.store.runtime(task['id'])['expired'])

    def test_recovery_final_state_write_failure_is_repaired_without_repeating_remote(self):
        task=self.submit(); self.transport.unknown=True; self.checks.run(task['id']); self.transport.recover_unknown=True
        self.store.request_recovery(task['id'],self.admin.identity,'cleanup','owner-one')
        original=self.store.connect; exchange=self.transport.exchange; failed=[False]; after_remote=[False]
        def remote(node,request,spec):
            try: return exchange(node,request,spec)
            finally:
                if request['method']=='runtime.recover': after_remote[0]=True
        @contextmanager
        def fail_write(write=False):
            if write and after_remote[0] and not failed[0]:
                failed[0]=True; raise sqlite3.OperationalError('模拟恢复结束的首次写入失败')
            with original(write) as db: yield db
        with patch.object(self.transport,'exchange',remote),patch.object(self.store,'connect',fail_write):
            with self.assertRaises(sqlite3.OperationalError): self.checks.reconcile()
        calls=len(self.transport.calls)
        RecipeRuntimes(self.store,self.service.recipe_assessments,self.transport).reconcile()
        self.assertTrue(failed[0]); self.assertEqual(len(self.transport.calls),calls)
        self.assertEqual(self.store.get(task['id'])['status'],'needs_attention')
        self.store.request_recovery(task['id'],self.admin.identity,'new-cleanup','owner-one')

    def test_partial_import_metadata_cannot_hide_unvalidated_payload(self):
        params={'node_id':'n1','generation':'owner-one','task_id':'task','action_id':'a'*32,
                'expected_boot':'11111111-2222-3333-4444-555555555555','source':{'image_id':'sha256:'+'b'*64}}
        value=self.transport.result(params,status='failed',reason='probe_unconfirmed')
        value['python']={'unvalidated':'must-not-store'}
        with self.assertRaises(ValueError): validate_node_result(value,params)
