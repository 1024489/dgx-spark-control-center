"""恢复候选只来自当前登记的已批准模式修订。"""
import fcntl
import unittest
from core.modes import recovery_mode_fingerprint
import test_maintenance_recovery_parent as fixture


class RecoveryModeCandidatesTests(unittest.TestCase):
    write=fixture.RecoveryParentTests.write
    description=fixture.RecoveryParentTests.description
    call=fixture.RecoveryParentTests.call
    receipt=fixture.RecoveryParentTests.receipt
    runner=fixture.RecoveryParentTests.runner
    authority=fixture.RecoveryParentTests.authority
    perform=fixture.RecoveryParentTests.perform
    both=fixture.RecoveryParentTests.both
    locks=fixture.RecoveryParentTests.locks
    def setUp(self):
        fixture.RecoveryParentTests.setUp(self);self.perform();self.service.tasks.reconcile_interrupted()
        lock=self.root/'daemon.lock';lock.touch(mode=0o600);self.daemon_lock=lock.open('r+');fcntl.flock(self.daemon_lock,fcntl.LOCK_EX|fcntl.LOCK_NB);self.addCleanup(self.daemon_lock.close);self.service.recovery_mode_approvals.daemon_lock=self.daemon_lock
    def add_mode(self,name,approved=False):
        impact=self.plan['impact'];desired={item['id']:'running' for item in impact['services']}
        value=self.service.modes.save(dict(name=name,description='',scope=impact['affected_nodes'],desired=desired),catalog_revision=self.plan['registry']['revision'])
        if approved:
            self.service.recovery_mode_approvals.approve('uid:501','approve-'+name,value['id'],1,lambda actor:dict(role=self.actor_role,read_only=False),expected_sha256=recovery_mode_fingerprint(value),expected_catalog_revision=value['catalog_revision'],expected_approval_version=0)
        return value
    def read(self,role='admin'):return self.call('maintenance.recovery.modes',dict(task_id=self.task['id']),role=role)
    def test_only_current_approved_modes_are_returned_without_side_effects(self):
        approved=[self.add_mode('模式'+str(i),approved=i in (1,4)) for i in range(1,5)]
        before=list(self.locks());effects=list(self.power_effects);value=self.read()
        self.assertTrue(value['ok'],value);result=value['result']
        self.assertEqual({item['mode']['id'] for item in result['modes']},{approved[0]['id'],approved[3]['id']})
        self.assertEqual(result['parent_task_id'],self.task['id']);self.assertEqual(result['original_plan_sha256'],self.plan['plan_sha256'])
        self.assertFalse(result['execution_available']);self.assertFalse(result['services_restored']);self.assertEqual(self.locks(),before);self.assertEqual(self.power_effects,effects)
    def test_revoked_or_superseded_approval_is_not_a_current_candidate(self):
        mode=self.add_mode('原模式',approved=True)
        approval=self.service.recovery_mode_approvals.active(mode['id'],1)
        self.service.recovery_mode_approvals.revoke('uid:501','revoke',approval['approval_id'],lambda actor:dict(role='admin',read_only=False),expected_approval_version=1)
        self.assertEqual(self.read()['result']['modes'],[])
        newer=self.service.modes.save({k:mode[k] for k in ('name','description','scope','desired')},mode['id'],expected_revision=1,catalog_revision=mode['catalog_revision'])
        self.assertEqual(newer['revision'],2);self.assertEqual(self.read()['result']['modes'],[])
    def test_viewer_and_lost_parent_lock_are_rejected(self):
        self.assertFalse(self.read('viewer')['ok'])
        with self.service.tasks.connect(write=True) as db:db.execute('DELETE FROM resource_locks WHERE task_id=? AND resource=?',(self.task['id'],self.plan['impact']['required_locks'][0]))
        self.assertFalse(self.read()['ok'])

if __name__=='__main__':unittest.main()
