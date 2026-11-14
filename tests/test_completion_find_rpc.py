"""原收尾意图的管理员重连查询；不重新采样或发送。"""
import copy
import json
import unittest
from unittest.mock import patch
from controller.rpc import Principal
import test_completion_acceptance_wiring as fixture


class CompletionFindRPCTests(unittest.TestCase):
    write=fixture.CompletionAcceptanceWiringTests.write
    description=fixture.CompletionAcceptanceWiringTests.description
    call=fixture.CompletionAcceptanceWiringTests.call
    receipt=fixture.CompletionAcceptanceWiringTests.receipt
    runner=fixture.CompletionAcceptanceWiringTests.runner
    authority=fixture.CompletionAcceptanceWiringTests.authority
    perform=fixture.CompletionAcceptanceWiringTests.perform
    both=fixture.CompletionAcceptanceWiringTests.both
    locks=fixture.CompletionAcceptanceWiringTests.locks
    observe=fixture.CompletionAcceptanceWiringTests.observe
    new_boot=fixture.CompletionAcceptanceWiringTests.new_boot
    save=fixture.CompletionAcceptanceWiringTests.save
    preview=fixture.CompletionAcceptanceWiringTests.preview
    accept=fixture.CompletionAcceptanceWiringTests.accept
    def setUp(self):fixture.CompletionAcceptanceWiringTests.setUp(self);self.accepted=self.accept();self.calls.clear()
    def find(self,key='request-one',actor='uid:501',role='admin',task=None):
        request=dict(version=1,id='find-completion',method='maintenance.completion.find',params=dict(task_id=task or self.task['id'],key=key,expected_actor=actor))
        return self.service.handle(request,Principal(actor,role))
    def claim(self):
        with patch('time.time',side_effect=lambda:self.now):return self.executor.claim_power_completion('uid:501','request-one')
    def test_original_accepted_and_sending_survive_reconnect_without_sampling(self):
        with patch.object(self.service.power_transport,'exchange',side_effect=AssertionError('查询不能访问节点')):
            result=self.find();self.assertTrue(result['ok'],result);intent=result['result']['intent']
            self.assertEqual(intent['state'],'accepted');self.assertEqual(intent['request_id'],self.accepted['id']);self.assertEqual(intent['parent_task_id'],self.task['id'])
        self.claim();self.calls.clear()
        with patch.object(self.service.power_transport,'exchange',side_effect=AssertionError('查询不能访问节点')):
            result=self.find();self.assertTrue(result['ok'],result);self.assertEqual(result['result']['intent']['state'],'sending')
        self.assertEqual(self.calls,[]);self.assertTrue(self.locks())
    def test_absent_key_readonly_and_actor_scope(self):
        self.service.read_only=True;result=self.find('absent');self.assertTrue(result['ok'],result);self.assertIsNone(result['result']['intent'])
        self.assertEqual(self.find()['result']['intent']['state'],'accepted')
        self.server.roles={501:'admin',502:'admin'};self.assertIsNone(self.find(actor='uid:502')['result']['intent'])
        self.assertFalse(self.find(role='viewer')['ok']);self.assertFalse(self.find(task='other')['ok'])
    def test_corrupt_original_request_or_wrong_parent_never_returns_receipt(self):
        request=copy.deepcopy(self.accepted['request']);request['params']['recovery_boot']='bbbbbbbb-1111-4111-8111-111111111111'
        with self.service.tasks.connect(write=True) as db:db.execute('UPDATE maintenance_completion_intents SET request=?',(json.dumps(request),))
        self.assertFalse(self.find()['ok']);self.assertTrue(self.locks())
    def test_confirmed_requires_original_matching_receipt(self):
        self.claim();params=self.accepted['request']['params'];root=copy.deepcopy(self.value)
        marker=dict(protocol_version=1,scope='power_interlock_release',**params,original_expected_boot=self.intent['expected_boot'],root_receipt=root,interlock_released=True,completed_at=self.now,power_confirmed=False,services_restored=False,business_verified=False)
        self.service.tasks.checkpoint(self.task['id'],'maintenance-completion:worker',marker)
        result=self.find();self.assertTrue(result['ok'],result);self.assertEqual(result['result']['intent']['state'],'confirmed')
        marker['recovery_id']='f'*32
        with self.service.tasks.connect(write=True) as db:db.execute('UPDATE task_checkpoints SET payload=? WHERE task_id=? AND name=?',(json.dumps(marker),self.task['id'],'maintenance-completion:worker'))
        self.assertFalse(self.find()['ok']);self.assertTrue(self.locks())

    def test_role_revoked_while_read_waits_is_not_delivered(self):
        import threading
        entered=threading.Event();results=[];lookup=self.service.role_lookup
        def role(actor):
            entered.set();return lookup(actor)
        self.service.role_lookup=role
        with self.service.tasks.connect(write=True,exclusive=True) as db:
            thread=threading.Thread(target=lambda:results.append(self.find()));thread.start()
            try:
                self.assertTrue(entered.wait(2));thread.join(.08);self.assertTrue(thread.is_alive())
                self.server.roles={501:'viewer'}
            finally:db.rollback();thread.join(5)
        self.assertFalse(thread.is_alive());self.assertEqual(len(results),1);self.assertFalse(results[0]['ok']);self.assertNotIn('result',results[0])

    def test_find_capability_is_admin_only_and_available_readonly(self):
        request=dict(version=1,id='caps',method='system.capabilities',params={})
        self.service.read_only=True
        self.assertTrue(self.service.handle(request,Principal('uid:501','admin'))['result']['maintenance_completion_find'])
        self.assertFalse(self.service.handle(request,Principal('uid:501','viewer'))['result']['maintenance_completion_find'])

if __name__=='__main__':unittest.main()
