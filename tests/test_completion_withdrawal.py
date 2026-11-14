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
