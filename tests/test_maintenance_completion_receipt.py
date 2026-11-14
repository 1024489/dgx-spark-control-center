"""记录原收尾回执，保持原任务锁和未恢复边界。"""
import copy
from contextlib import nullcontext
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
    def reconcile(self, *, guard=nullcontext):
        def exchange(node,request,spec,**kwargs):
            self.methods.append(request['method'])
            if request['method']=='power.completion':return dict(ok=True,result=dict(protocol_version=1,scope='power_interlock_status',**request['params'],completion=copy.deepcopy(self.marker)))
            return self.original(node,request,spec,**kwargs)
        with patch.object(self.service.power_transport,'exchange',side_effect=exchange):return self.executor.reconcile_completion_intent('uid:501','recovery-key',daemon_lock=self.daemon_lock,guard=guard)
    def test_matching_receipt_is_saved_once_while_original_locks_remain(self):
        locks=self.locks();first=self.reconcile();self.assertEqual(first['state'],'confirmed');self.assertEqual(first['receipt'],self.marker)
        self.assertEqual(self.locks(),locks);self.assertEqual(self.reconcile(),first)
        saved=self.service.tasks.checkpoints(self.task['id'])
        self.assertEqual(saved['maintenance-completion:worker'],self.marker)
        self.assertFalse(first['services_restored']);self.assertFalse(first['business_verified'])

    def test_receipt_persistence_requires_control_source_guard(self):
        with self.assertRaises(ValueError):self.reconcile(guard=None)
        self.assertNotIn('maintenance-completion:worker',self.service.tasks.checkpoints(self.task['id']))

    def test_receipt_guard_failure_after_insert_rolls_back(self):
        from contextlib import contextmanager
        checks=[]
        @contextmanager
        def broken_guard():
            def check():
                checks.append(True)
                if len(checks)==2:raise ValueError('模拟控制配置锁失效')
            yield check
        with self.assertRaises(ValueError):self.reconcile(guard=broken_guard)
        self.assertNotIn('maintenance-completion:worker',self.service.tasks.checkpoints(self.task['id']))
        self.assertEqual(len(checks),2)
    def test_receipt_is_committed_before_source_guard_releases(self):
        from contextlib import contextmanager
        observed=[]
        @contextmanager
        def guard():
            yield None
            observed.append(self.service.tasks.checkpoints(self.task['id']).get('maintenance-completion:worker'))
        self.reconcile(guard=guard)
        self.assertEqual(observed,[self.marker])

    def test_missing_or_mismatched_receipt_does_not_create_checkpoint(self):
        self.marker=None;self.assertEqual(self.reconcile()['state'],'pending')
        self.assertNotIn('maintenance-completion:worker',self.service.tasks.checkpoints(self.task['id']))
        self.marker=dict(protocol_version=1,scope='power_interlock_release',**{k:self.intent[k] for k in ('node_id','generation','task_id','action_id')},recovery_id='c'*32,recovery_boot=self.value['recovery_boot'],original_expected_boot=self.intent['expected_boot'],root_receipt=copy.deepcopy(self.power_values[self.intent['action_id']]),interlock_released=True,completed_at=self.now,power_confirmed=False,services_restored=False,business_verified=False)
        with self.assertRaises(ValueError):self.reconcile()
        self.assertNotIn('maintenance-completion:worker',self.service.tasks.checkpoints(self.task['id']))


    def test_changed_receipt_is_not_overwritten(self):
        self.reconcile();original=copy.deepcopy(self.marker);self.marker['completed_at']+=1
        with self.assertRaises(ValueError):self.reconcile()
        self.assertEqual(self.service.tasks.checkpoints(self.task['id'])['maintenance-completion:worker'],original)
        self.assertTrue(self.locks())

    def test_lost_lock_between_query_and_commit_rejects_receipt(self):
        original=self.executor.store.recovery_parent;calls=[]
        def recovery(*args,**kwargs):
            value=original(*args,**kwargs);calls.append(True)
            if len(calls)==2:
                with self.service.tasks.connect(write=True) as db:db.execute('DELETE FROM resource_locks WHERE task_id=? AND resource=?',(self.task['id'],self.plan['impact']['required_locks'][0]))
            return value
        with patch.object(self.executor.store,'recovery_parent',side_effect=recovery):
            with self.assertRaises(ValueError):self.reconcile()
        self.assertNotIn('maintenance-completion:worker',self.service.tasks.checkpoints(self.task['id']))

    def test_failure_after_insert_rolls_back_receipt(self):
        from controller.ingress_schema import require_daemon_lock
        calls=[]
        def check(root,lock):
            calls.append(True)
            if len(calls)==3:raise RuntimeError('注入写入后故障')
            return require_daemon_lock(root,lock)
        with patch('controller.maintenance_power.require_daemon_lock',side_effect=check):
            with self.assertRaises(RuntimeError):self.reconcile()
        self.assertNotIn('maintenance-completion:worker',self.service.tasks.checkpoints(self.task['id']))
        self.assertTrue(self.locks())

    def test_revocation_during_commit_source_check_rejects_receipt(self):
        recovery=self.executor.store.recovery_parent;pin=self.executor.power.pin;calls=[];writing=[]
        def after_read(*args,**kwargs):
            value=recovery(*args,**kwargs);calls.append(True)
            if len(calls)==2:writing.append(True)
            return value
        def pin_with_revoke(client,node):
            value=pin(client,node)
            if writing:self.actor_role='viewer'
            return value
        with patch.object(self.executor.store,'recovery_parent',side_effect=after_read),patch.object(self.executor.power,'pin',side_effect=pin_with_revoke):
            with self.assertRaises(ValueError):self.reconcile()
        self.assertNotIn('maintenance-completion:worker',self.service.tasks.checkpoints(self.task['id']))
        self.assertTrue(self.locks())

    def test_source_changed_between_query_and_commit_rejects_receipt(self):
        original=self.executor.store.recovery_parent;calls=[]
        def recovery(*args,**kwargs):
            value=original(*args,**kwargs);calls.append(True)
            if len(calls)==2:(self.root/'ssh/known_hosts').write_text('changed trust')
            return value
        with patch.object(self.executor.store,'recovery_parent',side_effect=recovery):
            with self.assertRaises(ValueError):self.reconcile()
        self.assertNotIn('maintenance-completion:worker',self.service.tasks.checkpoints(self.task['id']))


if __name__=='__main__':unittest.main()
