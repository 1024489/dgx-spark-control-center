"""原收尾结果未确认时，父维护状态与取消操作不得竞争。"""
import unittest
import test_completion_reconcile_wiring as fixture
from controller.store import TaskStore


class CompletionParentFenceTests(unittest.TestCase):
    write=fixture.CompletionReconcileWiringTests.write
    description=fixture.CompletionReconcileWiringTests.description
    call=fixture.CompletionReconcileWiringTests.call
    receipt=fixture.CompletionReconcileWiringTests.receipt
    runner=fixture.CompletionReconcileWiringTests.runner
    authority=fixture.CompletionReconcileWiringTests.authority
    perform=fixture.CompletionReconcileWiringTests.perform
    both=fixture.CompletionReconcileWiringTests.both
    locks=fixture.CompletionReconcileWiringTests.locks
    observe=fixture.CompletionReconcileWiringTests.observe
    new_boot=fixture.CompletionReconcileWiringTests.new_boot
    save=fixture.CompletionReconcileWiringTests.save
    preview=fixture.CompletionReconcileWiringTests.preview
    accept=fixture.CompletionReconcileWiringTests.accept
    claim=fixture.CompletionReconcileWiringTests.claim
    reconcile=fixture.CompletionReconcileWiringTests.reconcile
    def setUp(self):fixture.CompletionReconcileWiringTests.setUp(self)
    def test_unresolved_sending_blocks_parent_transition_even_after_store_reopen(self):
        for store in (self.service.tasks,TaskStore(self.service.tasks.path)):
            with self.assertRaises(ValueError):store.transition(self.task['id'],'verifying','模拟并发修改')
        self.assertEqual(self.service.tasks.get(self.task['id'])['status'],'needs_attention');self.assertTrue(self.locks())
    def test_uppercase_completion_table_still_fences_parent(self):
        with self.service.tasks.connect(write=True) as db:
            db.execute('ALTER TABLE maintenance_completion_intents RENAME TO completion_temp')
            db.execute('ALTER TABLE completion_temp RENAME TO MAINTENANCE_COMPLETION_INTENTS')
        with self.assertRaises(ValueError):self.service.tasks.transition(self.task['id'],'verifying','模拟并发修改')
    def test_invalid_completion_checkpoint_cannot_release_parent_fence(self):
        import json
        with self.service.tasks.connect(write=True) as db:
            db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(self.task['id'],'maintenance-completion:worker',json.dumps(dict(self.marker,recovery_id='f'*32))))
        with self.assertRaises(ValueError):self.service.tasks.transition(self.task['id'],'verifying','错误回执不能解锁')
        self.assertTrue(self.locks())

    def test_malformed_original_request_cannot_release_fence(self):
        import copy,json
        with self.service.tasks.connect(write=True) as db:
            db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(self.task['id'],'maintenance-completion:worker',json.dumps(self.marker)))
        for kind in ('missing_boot','boolean_version'):
            request=copy.deepcopy(self.accepted['request'])
            if kind=='missing_boot':del request['params']['recovery_boot']
            else:request['version']=True
            with self.service.tasks.connect(write=True) as db:
                db.execute('UPDATE maintenance_completion_intents SET request=?',(json.dumps(request),));db.execute("UPDATE tasks SET status='needs_attention' WHERE id=?",(self.task['id'],))
            with self.subTest(kind=kind),self.assertRaises(ValueError):self.service.tasks.transition(self.task['id'],'verifying','原请求不完整')
        self.assertTrue(self.locks())

    def test_unresolved_sending_blocks_original_cancel_and_abort(self):
        with self.assertRaises(ValueError):self.service.maintenance_store.request_cancel(self.task['id'],'uid:501',self.service.maintenance_authority)
        with self.assertRaises(ValueError):self.service.maintenance_store.abort_arrangements(self.task['id'])
        self.assertFalse(self.service.tasks.cancel_requested(self.task['id']));self.assertTrue(self.locks())
    def test_confirmed_original_receipt_permits_parent_transition(self):
        self.assertEqual(self.reconcile()['state'],'confirmed')
        self.service.tasks.transition(self.task['id'],'verifying','原收尾已经核对')
        self.assertEqual(self.service.tasks.get(self.task['id'])['status'],'verifying');self.assertTrue(self.locks())


class CompletionCancelRaceTests(unittest.TestCase):
    write=fixture.CompletionReconcileWiringTests.write
    description=fixture.CompletionReconcileWiringTests.description
    call=fixture.CompletionReconcileWiringTests.call
    receipt=fixture.CompletionReconcileWiringTests.receipt
    runner=fixture.CompletionReconcileWiringTests.runner
    authority=fixture.CompletionReconcileWiringTests.authority
    perform=fixture.CompletionReconcileWiringTests.perform
    both=fixture.CompletionReconcileWiringTests.both
    locks=fixture.CompletionReconcileWiringTests.locks
    observe=fixture.CompletionReconcileWiringTests.observe
    new_boot=fixture.CompletionReconcileWiringTests.new_boot
    save=fixture.CompletionReconcileWiringTests.save
    preview=fixture.CompletionReconcileWiringTests.preview
    accept=fixture.CompletionReconcileWiringTests.accept
    claim=fixture.CompletionReconcileWiringTests.claim
    def setUp(self):fixture.fixture.CompletionClaimWiringTests.setUp(self)
    def test_existing_cancel_prevents_claim_and_preserves_accepted_intent(self):
        self.service.maintenance_store.request_cancel(self.task['id'],'uid:501',self.service.maintenance_authority)
        with self.assertRaises(ValueError):self.claim()
        with self.service.tasks.connect() as db:self.assertEqual(db.execute('SELECT status FROM maintenance_completion_intents').fetchone()[0],'accepted')
        self.assertTrue(self.locks())

if __name__=='__main__':unittest.main()
