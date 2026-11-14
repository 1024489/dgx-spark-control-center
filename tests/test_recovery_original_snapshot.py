"""在同一受权事务冻结父维护计划、全部原检查点和资源锁。"""
import unittest
import test_maintenance_preparation as fixture
from controller.maintenance_power import MaintenancePower

class RecoveryOriginalSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.f=fixture.PreparedServicesTests();self.f.setUp();self.addCleanup(self.f.doCleanups);self.f.execute()
        self.task=self.f.task['id'];self.f.service.tasks.transition(self.task,'needs_attention','隔离模拟中断')
        self.executor=MaintenancePower(self.f.service,self.f.authority)
    def snapshot(self):return self.executor.original_interlocks_snapshot(self.task,'uid:501')
    def test_snapshot_is_bound_to_actual_parent_and_does_not_mutate(self):
        before=self.f.service.tasks.checkpoints(self.task);value=self.snapshot()
        self.assertEqual(value['context']['plan']['plan_sha256'],self.f.plan['plan_sha256'])
        self.assertEqual(value['checkpoints'],before);self.assertEqual(value['context']['lock_mode'],'parent')
        self.assertTrue(any(value['intents'].values()));self.assertFalse(value['execution_available'])
        self.assertEqual(self.f.service.tasks.checkpoints(self.task),before)
    def test_lost_lock_and_revoked_authority_are_rejected(self):
        self.f.actor_role='viewer'
        with self.assertRaises(ValueError):self.snapshot()
        self.f.actor_role='admin'
        with self.f.service.tasks.connect(write=True) as db:db.execute('DELETE FROM resource_locks WHERE task_id=? AND resource=?',(self.task,self.f.plan['impact']['required_locks'][0]))
        with self.assertRaises(ValueError):self.snapshot()
    def test_mutating_returned_snapshot_does_not_change_database(self):
        result=self.snapshot();result['checkpoints'].clear();result['intents'].clear()
        self.assertTrue(self.f.service.tasks.checkpoints(self.task));self.assertTrue(any(self.snapshot()['intents'].values()))
