"""恢复预览只能读取原维护任务，不授予节点执行或释放锁。"""
import unittest
import sqlite3
import threading
import test_maintenance_power as fixture


class RecoveryParentTests(unittest.TestCase):
    write=fixture.MaintenancePowerTests.write
    description=fixture.MaintenancePowerTests.description
    call=fixture.MaintenancePowerTests.call
    receipt=fixture.MaintenancePowerTests.receipt
    runner=fixture.MaintenancePowerTests.runner
    authority=fixture.MaintenancePowerTests.authority
    perform=fixture.MaintenancePowerTests.perform
    both=fixture.MaintenancePowerTests.both
    locks=fixture.MaintenancePowerTests.locks

    def setUp(self):
        fixture.MaintenancePowerTests.setUp(self)

    def read(self):
        return self.service.maintenance_store.recovery_parent(self.task['id'],'uid:501',self.authority)

    def test_interrupted_original_maintains_its_locks_without_new_task(self):
        self.perform();self.service.tasks.reconcile_interrupted();before=self.locks()
        value=self.read()
        self.assertEqual(value['lock_mode'],'parent');self.assertEqual(value['task_id'],self.task['id'])
        self.assertEqual(value['required_locks'],self.plan['impact']['required_locks']);self.assertEqual(self.locks(),before)
        self.assertEqual(self.service.tasks.get(self.task['id'])['status'],'needs_attention')

    def test_cancelled_after_drain_needs_new_lock_without_changing_history(self):
        self.perform();self.perform('cancel','uid:501');before=self.service.tasks.checkpoints(self.task['id'])
        value=self.read();self.assertEqual(value['lock_mode'],'reacquire');self.assertFalse(self.locks())
        self.assertEqual(self.service.tasks.checkpoints(self.task['id']),before)
        self.assertTrue(before['maintenance-result']['service_recovery_required'])

    def test_unstarted_or_still_executing_cannot_be_selected(self):
        with self.assertRaises(ValueError):self.read()
        self.perform()
        with self.assertRaises(ValueError):self.read()

    def test_missing_original_lock_and_wrong_role_are_rejected(self):
        self.perform();self.service.tasks.reconcile_interrupted()
        self.actor_role='viewer'
        with self.assertRaises(ValueError):self.read()
        self.actor_role='admin'
        with self.service.tasks.connect(write=True) as db:db.execute('DELETE FROM resource_locks WHERE task_id=? AND resource=?',(self.task['id'],self.plan['impact']['required_locks'][0]))
        with self.assertRaises(ValueError):self.read()

    def test_cancelled_without_recovery_evidence_is_rejected(self):
        self.perform('cancel','uid:501')
        with self.assertRaises(ValueError):self.read()

    def test_role_revoked_while_waiting_for_database_cannot_read_plan(self):
        self.perform();self.service.tasks.reconcile_interrupted()
        blocker=sqlite3.connect(self.service.tasks.path,isolation_level=None);blocker.execute('BEGIN EXCLUSIVE')
        entered=threading.Event();results=[];errors=[]
        def authority(actor):
            value=self.authority(actor);entered.set();return value
        def read():
            try:results.append(self.service.maintenance_store.recovery_parent(self.task['id'],'uid:501',authority))
            except Exception as error:errors.append(error)
        thread=threading.Thread(target=read);thread.start()
        try:
            self.assertTrue(entered.wait(2));self.assertTrue(thread.is_alive());self.actor_role='viewer'
        finally:blocker.rollback();blocker.close();thread.join(4)
        self.assertFalse(thread.is_alive());self.assertFalse(results);self.assertTrue(errors)


if __name__=='__main__':unittest.main()
