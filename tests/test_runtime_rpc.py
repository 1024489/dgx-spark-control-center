"""隔离任务通过认证RPC与真实Unix工作线程持久执行和显式恢复。"""
import test_recipe_runtime as fixture
from controller.rpc import Principal, RPCService
from test_assessment_rpc import AssessmentRPCTests as _AssessmentFixture
import unittest


class RuntimeRPCTests(unittest.TestCase):
    call=_AssessmentFixture.call
    start=_AssessmentFixture.start
    stop=_AssessmentFixture.stop
    socket_call=_AssessmentFixture.socket_call
    wait=_AssessmentFixture.wait

    def setUp(self):
        fixture.RecipeRuntimeTests.setUp(self)
        self.service.runtime_transport=self.transport

    def request(self,key='runtime-rpc'):
        response=self.call('recipes.runtime.preview',{'recipe_id':self.recipe['id'],'revision':1,'assessment_task_id':self.assessment_id})
        self.assertTrue(response['ok'],response)
        payload={key:response['result'][key] for key in ('recipe_id','revision','assessment_task_id','control_generation','plan_sha256')}
        return {'key':key,'action':'verify_recipe_runtime','payload':payload}

    def test_read_preview_and_history_admin_submission_and_closed_capability(self):
        request=self.request()
        for principal in (self.viewer,Principal('uid:503','operator')):
            self.assertEqual(self.call('tasks.submit',request,principal)['error']['code'],'forbidden')
            self.assertEqual(self.call('tasks.withdraw',request,principal)['error']['code'],'forbidden')
            self.assertEqual(self.call('recipes.runtime.recover',{'task_id':'x','key':'x','control_generation':'owner-one'},principal)['error']['code'],'forbidden')
        self.assertTrue(self.call('system.capabilities')['result']['verify_recipe_runtime'])
        self.transport.enabled=False
        self.assertFalse(self.call('system.capabilities')['result']['verify_recipe_runtime'])
        self.assertEqual(self.call('tasks.submit',request)['error']['code'],'unsupported')
        self.service.read_only=True
        self.assertEqual(self.call('tasks.submit',request)['error']['code'],'forbidden')

    def test_exact_payload_retry_when_disabled_and_withdrawn_late_request(self):
        request=self.request(); first=self.call('tasks.submit',request); self.assertTrue(first['ok'],first)
        self.transport.enabled=False
        self.assertEqual(self.call('tasks.submit',request)['result']['id'],first['result']['id'])
        self.transport.enabled=True
        late=dict(request,key='late'); self.assertTrue(self.call('tasks.withdraw',late)['result']['withdrawn'])
        self.assertFalse(self.call('tasks.submit',late)['ok'])
        bad=dict(request,key='bad',payload=dict(request['payload'],source={'container':'free'}))
        self.assertFalse(self.call('tasks.submit',bad)['ok'])

    def test_real_worker_task_survives_client_disconnect_and_restart(self):
        request=self.request(); self.start(); task=self.socket_call('tasks.submit',request)['result']
        self.assertEqual(self.wait(task['id'])['status'],'succeeded')
        self.stop(); self.service=RPCService(self.root); self.start()
        result=self.socket_call('recipes.runtime.get',{'task_id':task['id']})
        self.assertTrue(result['ok'],result); self.assertFalse(result['result']['deployable'])

    def test_unknown_runtime_does_not_stop_worker_and_explicit_recovery_is_processed(self):
        request=self.request(); self.transport.unknown=True; self.service.inspector=lambda:{'healthy':True}
        self.start(); task=self.socket_call('tasks.submit',request)['result']
        import time
        deadline=time.monotonic()+5
        while self.socket_call('tasks.get',{'task_id':task['id']})['result']['status']!='needs_attention' and time.monotonic()<deadline: time.sleep(.02)
        self.assertEqual(self.socket_call('tasks.get',{'task_id':task['id']})['result']['status'],'needs_attention')
        inspect=self.socket_call('tasks.submit',{'key':'later','action':'inspect','payload':{}})['result']
        self.assertEqual(self.wait(inspect['id'])['status'],'succeeded')
        response=self.socket_call('recipes.runtime.recover',{'task_id':task['id'],'key':'cleanup','control_generation':'owner-one'})
        self.assertTrue(response['ok'],response); self.assertEqual(self.wait(task['id'])['status'],'failed')

del _AssessmentFixture
