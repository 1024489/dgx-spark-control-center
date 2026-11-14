"""协调端只接受自身持久命令所确认的当前无备份前驱。"""
import copy
import unittest
import test_ingress_recovery_jobs as fixture


class SuccessorStoreTests(unittest.TestCase):
    def setUp(self):
        self.f=fixture.IngressRecoveryJobTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.f.primary(False);self.f.request('rollback');self.f.jobs.run_recovery(self.f.ticket['id'])
        self.store=self.f.store;self.spec=self.f.f.spec;self.identity=self.f.f.plan['migration_id']
        self.fence=self.f.f.f.transport.fence(self.spec,self.identity)

    def check(self,value):
        with self.store.connect() as db:
            origin=self.store.current_origin(db,self.spec['node_id'],self.spec['generation'])
            return self.store.validate_successor_fence(db,origin,value)

    def test_exact_persisted_rollback_fence_matches_current_closed_origin(self):
        self.assertEqual(self.check(self.fence),self.fence['predecessor'])
        self.assertEqual(self.store.get(self.f.f.task['id'])['status'],'cancelled')

    def test_wrong_fence_or_unknown_command_cannot_be_adopted(self):
        for key,value in (('node_id','other'),('scope','other'),('revoked_without_plan',False)):
            changed=copy.deepcopy(self.fence);changed[key]=value
            with self.subTest(key=key),self.assertRaises(ValueError):self.check(changed)
        changed=copy.deepcopy(self.fence);changed['command']['command_key']='f'*32
        with self.assertRaises(ValueError):self.check(changed)

    def test_stale_revision_and_known_backup_are_rejected(self):
        with self.store.connect(write=True) as db:db.execute('UPDATE ingress_origins SET last_revision=last_revision+1 WHERE migration_id=?',(self.identity,))
        with self.assertRaises(ValueError):self.check(self.fence)
        with self.store.connect(write=True) as db:db.execute('UPDATE ingress_origins SET last_revision=last_revision-1,node_plan_sha256=? WHERE migration_id=?',('e'*64,self.identity))
        with self.assertRaises(ValueError):self.check(self.fence)


if __name__=='__main__':unittest.main()
