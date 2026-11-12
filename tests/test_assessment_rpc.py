"""配方平台检查通过认证RPC和实际Unix服务持久执行、查询及恢复。"""
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from controller.daemon import ControllerServer, rpc_exchange
from controller.rpc import Principal, RPCService
from core.model_sources import resolve_model_source
from test_model_sources import source_nodes
from test_recipe_assessments import RuntimeFleet
from test_registry import document


class AssessmentRPCTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='sma-',dir='/tmp'); self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name); self.service=RPCService(self.root)
        self.admin=Principal('uid:501','admin'); self.viewer=Principal('uid:502','viewer')
        registry=self.service.registry.save(document(),0); nodes=source_nodes()
        for value in nodes.values(): value['observed_at']=time.time()
        source=resolve_model_source(registry,nodes,'chat1'); self.service.fleet=RuntimeFleet({'chat1':source})
        self.service.model_source=lambda service,revision:source
        payload={'service_id':'chat1','catalog_revision':1,'source_fingerprint':source['fingerprint'],'document':{'name':'RPC配方','description':'','overrides':{}}}
        task=self.call('tasks.submit',{'key':'recipe','action':'recipe_save','payload':payload})['result']
        self.recipe=self.call('tasks.result',{'task_id':task['id']})['result']['recipe']
        plan=self.call('models.weights.preview',{'recipe_id':self.recipe['id'],'revision':1})['result']
        payload={'recipe_id':self.recipe['id'],'revision':1,'plan_sha256':plan['plan_sha256']}
        task=self.call('tasks.submit',{'key':'weights','action':'verify_model_files','payload':payload})['result']
        self.service.file_checks.run(task['id']); self.baseline_id=task['id']
        self.params={'recipe_id':self.recipe['id'],'revision':1,'baseline_task_id':self.baseline_id}

    def call(self,method,params=None,principal=None):
        return self.service.handle({'version':1,'id':'assessment-test','method':method,'params':params or {}},principal or self.admin)

    def request(self,key='assessment'):
        preview=self.call('recipes.assessment.preview',self.params)
        self.assertTrue(preview['ok'],preview)
        return {'key':key,'action':'assess_recipe','payload':dict(self.params,plan_sha256=preview['result']['plan_sha256'])}

    def test_preview_is_readonly_but_persistent_assessment_requires_admin(self):
        self.assertTrue(self.call('recipes.assessment.preview',self.params,self.viewer)['ok'])
        request=self.request()
        for principal in (self.viewer,Principal('uid:503','operator')):
            self.assertEqual(self.call('tasks.submit',request,principal)['error']['code'],'forbidden')
            self.assertEqual(self.call('tasks.withdraw',request,principal)['error']['code'],'forbidden')
        self.assertFalse(self.call('system.capabilities',principal=self.viewer)['result']['assess_recipes'])
        self.assertTrue(self.call('system.capabilities')['result']['assess_recipes'])
        self.service.read_only=True
        self.assertEqual(self.call('tasks.submit',request)['error']['code'],'forbidden')

    def test_retry_does_not_resample_and_arbitrary_fields_cannot_expand_scope(self):
        request=self.request(); response=self.call('tasks.submit',request); self.assertTrue(response['ok'],response)
        original=self.service.model_source; self.service.model_source=lambda *args:(_ for _ in ()).throw(AssertionError('重试不得重新采集'))
        self.assertEqual(self.call('tasks.submit',request)['result']['id'],response['result']['id'])
        self.service.model_source=original
        for extra in ({'path':'/outside'},{'actor':'uid:0'},{'runtime':{}}):
            bad=dict(request,key='bad',payload=dict(request['payload'],**extra))
            self.assertFalse(self.call('tasks.submit',bad)['ok'])
        self.assertFalse(self.call('recipes.assessment.preview',dict(self.params,revision=True))['ok'])

    def test_withdrawn_request_is_not_accepted_when_it_arrives_late(self):
        request=self.request(); self.assertTrue(self.call('tasks.withdraw',request)['result']['withdrawn'])
        self.assertFalse(self.call('tasks.submit',request)['ok'])
        self.assertIsNone(self.call('tasks.find',{'key':request['key']})['result']['task'])

    def test_historical_queries_return_expiry_without_treating_success_as_deployable(self):
        task=self.call('tasks.submit',self.request())['result']; self.service.recipe_assessments.run(task['id'])
        listed=self.call('recipes.assessments',{'recipe_id':self.recipe['id'],'revision':1},self.viewer)
        self.assertTrue(listed['ok'],listed); self.assertEqual(listed['result'][0]['task_id'],task['id'])
        response=self.call('recipes.assessment.get',{'task_id':task['id']},self.viewer)
        self.assertTrue(response['ok'],response); result=response['result']
        self.assertFalse(result['expired']); self.assertFalse(result['deployable'])
        with patch('controller.recipe_assessments.time.time',return_value=result['expires_at']+1):
            self.assertTrue(self.call('recipes.assessment.get',{'task_id':task['id']})['result']['expired'])
        self.assertFalse(self.call('recipes.assessment.get',{'task_id':self.baseline_id})['ok'])

    def start(self):
        self.server=ControllerServer(self.root,self.service); self.thread=threading.Thread(target=self.server.serve_forever,daemon=True); self.thread.start()
        self.addCleanup(self.stop)

    def stop(self):
        self.server.shutdown(); self.thread.join(timeout=3)

    def socket_call(self,method,params):
        return rpc_exchange(self.root/'control.sock',{'version':1,'id':'actual-unix-assessment','method':method,'params':params})

    def wait(self,task_id):
        deadline=time.monotonic()+5
        while time.monotonic()<deadline:
            task=self.socket_call('tasks.get',{'task_id':task_id})['result']
            if task['status'] in ('succeeded','failed','cancelled'): return task
            time.sleep(.02)
        self.fail('实际Unix任务未在检查期限内结束：'+json.dumps(task))

    def test_real_worker_finishes_after_disconnect_and_result_survives_restart(self):
        request=self.request(); self.start(); response=self.socket_call('tasks.submit',request)
        self.assertTrue(response['ok'],response); task=response['result']
        self.assertEqual(self.wait(task['id'])['status'],'succeeded')
        self.stop(); self.service=RPCService(self.root); self.start()
        result=self.socket_call('recipes.assessment.get',{'task_id':task['id']})
        self.assertTrue(result['ok'],result); self.assertEqual(result['result']['recipe_id'],self.recipe['id'])
        self.assertFalse(result['result']['deployable'])

    def test_unexpected_query_failure_is_cleaned_without_stopping_worker(self):
        request=self.request(); self.service.fleet.model_runtime=lambda *args,**kwargs:(_ for _ in ()).throw(RuntimeError('注入意外只读异常'))
        self.service.inspector=lambda:{'healthy':True}; self.start()
        task=self.socket_call('tasks.submit',request)['result']; self.assertEqual(self.wait(task['id'])['status'],'failed')
        next_task=self.socket_call('tasks.submit',{'key':'later','action':'inspect','payload':{}})['result']
        self.assertEqual(self.wait(next_task['id'])['status'],'succeeded')
        with self.service.tasks.connect() as db: self.assertEqual(db.execute('SELECT COUNT(*) FROM resource_locks').fetchone()[0],0)
