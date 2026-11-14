"""记录原收尾回执，保持原任务锁和未恢复边界。"""
import copy
import unittest
from unittest.mock import patch
import test_maintenance_completion_query as fixture


class CompletionReceiptTests(unittest.TestCase):
    write=fixture.CompletionQueryTests.write
    description=fixture.CompletionQueryTests.description
    call=fixture.CompletionQueryTests.call
    receipt=fixture.CompletionQueryTests.receipt
    runner=fixture.CompletionQueryTests.runner
    authority=fixture.CompletionQueryTests.authority
    perform=fixture.CompletionQueryTests.perform
    both=fixture.CompletionQueryTests.both
    locks=fixture.CompletionQueryTests.locks
    observe=fixture.CompletionQueryTests.observe
    new_boot=fixture.CompletionQueryTests.new_boot
    save=fixture.CompletionQueryTests.save
    preview=fixture.CompletionQueryTests.preview
    permission=fixture.CompletionQueryTests.permission
    submit=fixture.CompletionQueryTests.submit
    claim=fixture.CompletionQueryTests.claim
    def setUp(self):fixture.CompletionQueryTests.setUp(self)
    def reconcile(self):
        def exchange(node,request,spec,**kwargs):
            self.methods.append(request['method'])
            if request['method']=='power.completion':return dict(ok=True,result=dict(protocol_version=1,scope='power_interlock_status',**request['params'],completion=copy.deepcopy(self.marker)))
            return self.original(node,request,spec,**kwargs)
        with patch.object(self.service.power_transport,'exchange',side_effect=exchange):return self.executor.reconcile_completion_intent('uid:501','recovery-key',daemon_lock=self.daemon_lock)
    def test_matching_receipt_is_saved_once_while_original_locks_remain(self):
        locks=self.locks();first=self.reconcile();self.assertEqual(first['state'],'confirmed');self.assertEqual(first['receipt'],self.marker)
        self.assertEqual(self.locks(),locks);self.assertEqual(self.reconcile(),first)
        saved=self.service.tasks.checkpoints(self.task['id'])
        self.assertEqual(saved['maintenance-completion:worker'],self.marker)
        self.assertFalse(first['services_restored']);self.assertFalse(first['business_verified'])
    def test_missing_or_mismatched_receipt_does_not_create_checkpoint(self):
        self.marker=None;self.assertEqual(self.reconcile()['state'],'pending')
        self.assertNotIn('maintenance-completion:worker',self.service.tasks.checkpoints(self.task['id']))
        self.marker=dict(protocol_version=1,scope='power_interlock_release',**{k:self.intent[k] for k in ('node_id','generation','task_id','action_id')},recovery_id='c'*32,recovery_boot=self.value['recovery_boot'],original_expected_boot=self.intent['expected_boot'],root_receipt=copy.deepcopy(self.power_values[self.intent['action_id']]),interlock_released=True,completed_at=self.now,power_confirmed=False,services_restored=False,business_verified=False)
        with self.assertRaises(ValueError):self.reconcile()
        self.assertNotIn('maintenance-completion:worker',self.service.tasks.checkpoints(self.task['id']))

if __name__=='__main__':unittest.main()
