"""过期且未领取的原收尾只能经显式新确认替换。"""
from unittest.mock import patch
import test_completion_acceptance_wiring as fixture


class CompletionReplacementTests(fixture.CompletionAcceptanceWiringTests):
    def fresh_candidate(self):
        self.now=self.candidate['expires_at']+1
        with patch('time.time',side_effect=lambda:self.now):
            return self.executor.preview_power_completion(self.task['id'],'worker','uid:501',daemon_lock=self.server.lock,guard=self.service.recovery_control_guard)

    def replace(self,old,candidate):
        with patch('time.time',side_effect=lambda:self.now):
            return self.executor.replace_power_completion('uid:501','request-two',candidate['preview_id'],candidate['plan_sha256'],old['id'])

    def test_expired_unclaimed_request_can_be_explicitly_replaced_and_old_key_remains_fenced(self):
        old=self.accept();candidate=self.fresh_candidate();replacement=self.replace(old,candidate)
        self.assertNotEqual(old['id'],replacement['id']);self.assertEqual(replacement['status'],'accepted')
        with self.assertRaises(ValueError):self.executor.claim_power_completion('uid:501','request-one')
        with self.assertRaises(ValueError):self.accept()
        self.assertTrue(self.locks())
        self.assertFalse(any(request['method']=='power.complete' for _,request,_ in self.calls))

    def test_sending_request_cannot_be_replaced(self):
        old=self.accept()
        with patch('time.time',side_effect=lambda:self.now):self.executor.claim_power_completion('uid:501','request-one')
        candidate=self.fresh_candidate()
        with self.assertRaises(ValueError):self.replace(old,candidate)
        self.assertTrue(self.locks())
