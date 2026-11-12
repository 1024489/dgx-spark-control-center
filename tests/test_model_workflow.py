"""GPU任务暂停、排空、原对象验证/清理与原入口恢复的持久闭环。"""
import copy
import sqlite3
import time
import uuid
import unittest

from controller.errors import UnconfirmedNodeAction
from controller.file_checks import sha
from controller.model_validation_tasks import ModelValidationStore,ModelValidations,validate_model_result
import test_model_validation_tasks as fixture
import test_model_control as node_fixture
from test_model_sandbox import program_result


class ModelWorkflowTests(unittest.TestCase):
    call=fixture.ModelValidationTaskTests.call
    plan=fixture.ModelValidationTaskTests.plan
    submit=fixture.ModelValidationTaskTests.submit

    def setUp(self):
        fixture.ModelValidationTaskTests.setUp(self)
        self.blocked=False;self.queue=0;self.memory=114*1024**3;self.elapsed=0.;self.receipts={};self.operations=[]
        self.lost=False;self.unknown=False;self.open_unknown=False;self.after_probe=lambda:None
        self.transport.entry=self.entry;self.transport.exchange=self.exchange
        self.models=ModelValidations(self.store,self.checks,self.transport,state_reader=self.state,
            clock=lambda:self.elapsed,pause=lambda duration:setattr(self,'elapsed',self.elapsed+duration),drain_timeout=3)

    def state(self,plan):
        return {'node_id':plan['node_id'],'online':True,'identity_matches':True,'observed_at':time.time(),
            'resources':{'boot_id':plan['spec']['expected_boot']},'memory':{'total':120*1024**3,'available':self.memory},
            'services':{'qwen':{'state':'stopped'},'embedding':{'state':'stopped'}},
            'guard':{'video':{'blocked':self.blocked,'active':True,'service_state':'active','gate_loaded':True,'running':self.queue,'waiting':0}}}

    def entry(self,node,request,spec):
        phase=request['params']['operation'];task=request['params']['task_id']
        self.assertIn('model-intent:'+phase,self.store.checkpoints(task))
        self.operations.append(copy.deepcopy(request));self.blocked=phase=='block'
        if phase=='open' and self.open_unknown:raise OSError('恢复入口回执未确认')
        response={'ok':True,'result':{'ok':True}};self.receipts[request['params']['action_id']]=response
        return response

    @staticmethod
    def node_result(params,*,recovered=False):
        probe=None if recovered else program_result()
        if probe is not None:probe['model_config_sha256']=params['source']['model_config_sha256']
        return {'version':1,'origin':'isolated_model_validation','status':'failed' if recovered else 'succeeded','reason':'probe_unconfirmed' if recovered else None,
            'action_id':params['action_id'],'image_id':params['source']['image_id'],'boot_id':params['expected_boot'],'container_id':'f'*64,'cleanup_confirmed':True,
            'profile_sha256':sha(params['profile']),'manifest_sha256':params['manifest_sha256'],'probe':probe,
            'model_loaded':not recovered,'inference_confirmed':not recovered,'deployment_verified':False,'deployable':False,
            'node_id':params['node_id'],'generation':params['generation'],'task_id':params['task_id'],'source':params['source']}

    def exchange(self,node,request,spec):
        self.operations.append(copy.deepcopy(request));method=request['method'];params=request['params']
        if method=='receipt':
            response=self.receipts.get(params['action_id'])
            return {'ok':True,'result':{'action_id':params['action_id'],'status':'succeeded' if response else 'running','response':response}}
        self.assertIn('model-intent:probe',self.store.checkpoints(params['task_id']))
        if method=='model.probe':
            self.assertTrue(self.blocked);self.assertEqual(self.queue,0);self.after_probe()
            response={'ok':True,'result':self.node_result(params)}
            if not self.unknown:self.receipts[params['action_id']]=response
            if self.unknown or self.lost:raise OSError('GPU回执丢失')
        elif method=='model.recover':response={'ok':True,'result':self.node_result(params,recovered=True)};self.receipts[params['action_id']]=response
        else:raise AssertionError(method)
        return response

    def locks(self):
        with self.store.connect() as db:return db.execute('SELECT COUNT(*) FROM resource_locks').fetchone()[0]

    def test_success_pauses_drains_probes_cleans_and_restores_original_entry(self):
        task=self.submit();self.models.run(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'succeeded');self.assertFalse(self.blocked);self.assertEqual(self.locks(),0)
        self.assertEqual([request['params'].get('operation',request['method']) for request in self.operations],['block','model.probe','open'])
        result=self.store.model(task['id']);self.assertTrue(result['model_loaded']);self.assertTrue(result['inference_confirmed'])
        self.assertTrue(result['cleanup_confirmed']);self.assertTrue(result['entry_restored']);self.assertFalse(result['deployable'])
        self.assertEqual(self.service.recipes.get_recipe(self.recipe['id'],self.recipe['revision']),self.recipe)

    def test_already_paused_entry_stays_paused_without_entry_mutations(self):
        self.blocked=True;task=self.submit();self.models.run(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'succeeded');self.assertTrue(self.blocked)
        self.assertEqual([request['method'] for request in self.operations],['model.probe'])

    def test_busy_queue_times_out_and_restores_without_starting_gpu(self):
        self.queue=1;task=self.submit();self.models.run(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'failed');self.assertFalse(self.blocked);self.assertEqual(self.locks(),0)
        self.assertEqual([request['params'].get('operation') for request in self.operations],['block','open'])

    def test_low_memory_before_pause_leaves_entry_untouched(self):
        self.memory=2*1024**3;task=self.submit();self.models.run(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'failed');self.assertEqual(self.operations,[]);self.assertEqual(self.locks(),0)

    def test_lost_gpu_response_queries_original_receipt_without_repeating_load(self):
        self.lost=True;task=self.submit();self.models.run(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'succeeded')
        requests=[request for request in self.operations if request['method'] in ('model.probe','receipt')]
        self.assertEqual([request['method'] for request in requests],['model.probe','receipt'])
        self.assertEqual(requests[0]['params']['action_id'],requests[1]['params']['action_id'])

    def test_unknown_gpu_retains_locks_and_pause_until_explicit_original_cleanup(self):
        self.unknown=True;task=self.submit();self.models.run(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'needs_attention');self.assertTrue(self.blocked);self.assertGreater(self.locks(),0)
        self.models.run(task['id']);self.assertEqual(sum(request['method']=='model.probe' for request in self.operations),1)
        self.models.recover(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'failed');self.assertFalse(self.blocked);self.assertEqual(self.locks(),0)
        requests=[request for request in self.operations if request['method'].startswith('model.')]
        self.assertEqual([request['method'] for request in requests],['model.probe','model.recover'])
        self.assertEqual(requests[0]['params'],requests[1]['params'])

    def test_unknown_restore_keeps_lock_and_only_queries_original_open(self):
        self.open_unknown=True;task=self.submit();self.models.run(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'needs_attention');self.assertGreater(self.locks(),0)
        original=next(request for request in self.operations if request['params'].get('operation')=='open')
        self.receipts[original['params']['action_id']]={'ok':True,'result':{'ok':True}}
        self.models.recover(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'succeeded');self.assertEqual(self.locks(),0)
        self.assertEqual(sum(request['params'].get('operation')=='open' for request in self.operations),1)

    def test_cancellation_during_gpu_waits_for_known_cleanup_then_restores(self):
        task=self.submit();self.after_probe=lambda:self.store.request_cancel(task['id'])
        self.models.run(task['id']);self.assertEqual(self.store.get(task['id'])['status'],'cancelled')
        self.assertFalse(self.blocked);self.assertEqual(self.locks(),0);self.assertTrue(self.store.model(task['id'])['inference_confirmed'])

    def test_cancel_during_final_precheck_wins_before_gpu_intent_is_committed(self):
        task=self.submit();original=self.models.check_current;calls=[0]
        def check(plan):
            calls[0]+=1
            if calls[0]==2:self.store.request_cancel(task['id'])
            return original(plan)
        self.models.check_current=check;self.models.run(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'cancelled');self.assertFalse(self.blocked);self.assertEqual(self.locks(),0)
        self.assertFalse(any(request['method']=='model.probe' for request in self.operations))
        self.assertNotIn('model-intent:probe',self.store.checkpoints(task['id']))

    def test_queued_cancel_has_no_entry_or_model_effect(self):
        task=self.submit();self.store.request_cancel(task['id']);self.models.run(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'cancelled');self.assertEqual(self.operations,[])

    def test_mismatched_result_does_not_release_locks_or_reopen_entry(self):
        task=self.submit();original=self.node_result
        self.node_result=lambda params,**kwargs:dict(original(params,**kwargs),profile_sha256='0'*64)
        self.models.run(task['id']);self.assertEqual(self.store.get(task['id'])['status'],'needs_attention')
        self.assertTrue(self.blocked);self.assertGreater(self.locks(),0)

    def test_rejected_cleanup_does_not_prove_original_gpu_absence(self):
        self.unknown=True;task=self.submit();self.models.run(task['id']);original=self.transport.exchange
        def rejected(node,request,spec):
            if request['method']=='model.recover':return {'ok':False,'error':{'code':'control_rejected'}}
            return original(node,request,spec)
        self.transport.exchange=rejected;self.models.recover(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'needs_attention');self.assertTrue(self.blocked)
        self.assertGreater(self.locks(),0);self.assertNotIn('model-node:probe',self.store.checkpoints(task['id']))

    def test_interrupted_original_cleanup_can_finish_without_new_gpu_load(self):
        self.unknown=True;task=self.submit();self.models.run(task['id']);original=self.node_result
        def interrupted(params,**kwargs):
            value=original(params,**kwargs)
            if kwargs.get('recovered'):value['reason']='interrupted'
            return value
        self.node_result=interrupted;self.models.recover(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'failed');self.assertEqual(self.locks(),0);self.assertFalse(self.blocked)
        self.assertEqual(sum(request['method']=='model.probe' for request in self.operations),1)

    def test_original_node_driver_without_candidate_recovers_known_interruption(self):
        case=node_fixture.ModelControlTests();case.setUp();self.addCleanup(case.doCleanups);case.enable()
        case.docker.delayed_create=True;self.assertFalse(case.call()['ok']);case.docker.create_record()
        database=case.state/'runtime/runtime.sqlite'
        with sqlite3.connect(database) as db:db.execute('UPDATE runtime_probes SET candidate=NULL,result=NULL')
        response=case.call('model.recover');self.assertTrue(response['ok'],response)
        self.assertEqual(response['result']['reason'],'interrupted')
        validate_model_result(response['result'],case.params())
        self.assertEqual(case.docker.count('/create?'),1);self.assertEqual(case.docker.count('/start'),0)

    def test_new_gpu_intent_requires_fresh_admission_and_known_paused_entry(self):
        task=self.submit();plan=self.plan();self.store.claim(task['id'],['entry:managed','node:n1','source:'+plan['source_id']])
        self.store.transition(task['id'],'running','模拟缺少准入记录的调用')
        params={'node_id':'n1','generation':plan['control_generation'],'task_id':task['id'],'action_id':uuid.uuid4().hex,
            'expected_boot':plan['spec']['expected_boot'],**{key:plan['spec'][key] for key in ('source','manifest_sha256','profile')}}
        request={'version':1,'id':uuid.uuid4().hex,'method':'model.probe','params':params}
        with self.assertRaises(ValueError):self.store.record_model_intent(task['id'],'probe',request)
        self.assertNotIn('model-intent:probe',self.store.checkpoints(task['id']))


if __name__=='__main__':unittest.main()
