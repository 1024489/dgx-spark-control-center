"""原收尾未受理时撤回编号，阻止迟到确认。"""
import unittest
import test_completion_daemon_rpc as fixture


class CompletionWithdrawalTests(unittest.TestCase):
    def setUp(self):
        self.case=fixture.CompletionDaemonRPCTests('test_confirmed_request_is_sent_once_by_background_and_not_replayed')
        self.case.setUp();self.addCleanup(self.case.doCleanups)
    def test_unaccepted_request_can_be_fenced_and_late_accept_rejected(self):
        case=self.case;params=case.params()
        first=case.rpc('maintenance.completion.withdraw',params);self.assertTrue(first['ok'],first)
        self.assertTrue(first['result']['withdrawn']);self.assertEqual(first['result']['key'],params['key'])
        again=case.rpc('maintenance.completion.withdraw',params);self.assertEqual(again['result'],first['result'])
        self.assertFalse(case.rpc('maintenance.completion.accept',params)['ok'])
        self.assertIsNone(case.find()['result']['intent']);self.assertEqual(case.calls_for('power.complete'),[]);self.assertTrue(case.locks())
    def test_already_accepted_original_is_not_withdrawn(self):
        case=self.case;case.fence_capability=None;params=case.params()
        accepted=case.rpc('maintenance.completion.accept',params);self.assertTrue(accepted['ok'],accepted)
        result=case.rpc('maintenance.completion.withdraw',params);self.assertTrue(result['ok'],result)
        self.assertFalse(result['result']['withdrawn']);self.assertEqual(result['result']['intent']['request_id'],accepted['result']['intent']['request_id'])
        self.assertTrue(case.locks())
    def test_wrong_preview_or_actor_cannot_fence(self):
        case=self.case;params=case.params();wrong=dict(params,expected_actor='uid:999')
        self.assertFalse(case.rpc('maintenance.completion.withdraw',wrong)['ok'])
        wrong=dict(params,plan_sha256='f'*64);self.assertFalse(case.rpc('maintenance.completion.withdraw',wrong)['ok'])
        self.assertTrue(case.rpc('maintenance.completion.accept',params)['ok'])
    def test_accept_and_withdraw_race_has_one_authoritative_outcome(self):
        import threading
        case=self.case;case.fence_capability=None;params=case.params();barrier=threading.Barrier(2);results={}
        def call(method):
            barrier.wait(timeout=5);results[method]=case.rpc('maintenance.completion.'+method,params)
        threads=[threading.Thread(target=call,args=(method,)) for method in ('accept','withdraw')]
        for thread in threads:thread.start()
        for thread in threads:thread.join(8)
        self.assertTrue(all(not thread.is_alive() for thread in threads));self.assertTrue(results['withdraw']['ok'])
        if results['withdraw']['result']['withdrawn']:
            self.assertFalse(results['accept']['ok']);self.assertIsNone(case.find()['result']['intent'])
        else:
            self.assertTrue(results['accept']['ok']);self.assertEqual(results['withdraw']['result']['intent']['request_id'],results['accept']['result']['intent']['request_id'])
        self.assertEqual(case.calls_for('power.complete'),[]);self.assertTrue(case.locks())
    def test_fenced_key_cannot_be_used_by_other_task_domain(self):
        case=self.case;params=case.params();self.assertTrue(case.rpc('maintenance.completion.withdraw',params)['result']['withdrawn'])
        with self.assertRaises(ValueError):case.service.tasks.submit('uid:501',params['key'],'inspect',{})
    def test_missing_intent_table_after_accept_cannot_prove_withdrawal(self):
        case=self.case;case.fence_capability=None;params=case.params();self.assertTrue(case.rpc('maintenance.completion.accept',params)['ok'])
        with case.service.tasks.connect(write=True) as db:db.execute('DROP TABLE maintenance_completion_intents')
        result=case.rpc('maintenance.completion.withdraw',params);self.assertFalse(result['ok'],result)
        with case.service.tasks.connect() as db:self.assertEqual(db.execute('SELECT count(*) FROM submission_withdrawals').fetchone()[0],0)
        self.assertTrue(case.locks())
    def test_missing_intent_table_after_send_cannot_prove_withdrawal(self):
        import time
        case=self.case;case.lose_reply=True;params=case.params();self.assertTrue(case.rpc('maintenance.completion.accept',params)['ok'])
        case.wait_state(params['key'],{'sending'});deadline=time.monotonic()+4
        while time.monotonic()<deadline and not case.calls_for('power.complete'):time.sleep(.02)
        self.assertEqual(len(case.calls_for('power.complete')),1)
        with case.service.tasks.connect(write=True) as db:db.execute('DROP TABLE maintenance_completion_intents')
        result=case.rpc('maintenance.completion.withdraw',params);self.assertFalse(result['ok'],result)
        with case.service.tasks.connect() as db:self.assertEqual(db.execute('SELECT count(*) FROM submission_withdrawals').fetchone()[0],0)
        self.assertTrue(case.locks())
