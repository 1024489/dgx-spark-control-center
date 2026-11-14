"""收尾发送资格必须先原子持久化，且不触发设备动作。"""
import copy
import unittest
import test_maintenance_completion_intent as fixture
from controller.ingress_schema import version


class CompletionClaimTests(unittest.TestCase):
    write=fixture.CompletionIntentTests.write
    description=fixture.CompletionIntentTests.description
    call=fixture.CompletionIntentTests.call
    receipt=fixture.CompletionIntentTests.receipt
    runner=fixture.CompletionIntentTests.runner
    authority=fixture.CompletionIntentTests.authority
    perform=fixture.CompletionIntentTests.perform
    both=fixture.CompletionIntentTests.both
    locks=fixture.CompletionIntentTests.locks
    observe=fixture.CompletionIntentTests.observe
    new_boot=fixture.CompletionIntentTests.new_boot
    save=fixture.CompletionIntentTests.save
    preview=fixture.CompletionIntentTests.preview
    permission=fixture.CompletionIntentTests.permission
    submit=fixture.CompletionIntentTests.submit

    def setUp(self):
        fixture.CompletionIntentTests.setUp(self)
        self.accepted=self.submit()

    def claim(self, source=None):
        return self.service.maintenance_store.claim_completion_intent('uid:501','recovery-key',self.permission,source or (lambda plan,node:copy.deepcopy(self.source)),daemon_lock=self.daemon_lock)

    def test_claim_persists_before_any_effect_and_cannot_be_reclaimed(self):
        locks=self.locks();effects=list(self.power_effects)
        result=self.claim()
        self.assertEqual(result['status'],'sending')
        self.assertEqual(result['request'],self.accepted['request'])
        self.assertEqual(self.locks(),locks)
        self.assertEqual(self.power_effects,effects)
        with self.service.tasks.connect() as db:self.assertEqual(version(db),6)
        with self.assertRaises(ValueError):self.claim()

    def test_revoked_or_expired_authorization_preserves_accepted(self):
        self.enabled=False
        with self.assertRaises(ValueError):self.claim()
        self.enabled=True;self.now+=31
        with self.assertRaises(ValueError):self.claim()
        with self.service.tasks.connect() as db:
            self.assertEqual(version(db),5)
            self.assertEqual(db.execute('SELECT status FROM maintenance_completion_intents').fetchone()[0],'accepted')

    def test_source_change_and_missing_parent_lock_are_rejected(self):
        self.source['transport_pin']='f'*64
        with self.assertRaises(ValueError):self.claim()
        self.source['transport_pin']=self.value['transport_pin']
        with self.service.tasks.connect(write=True) as db:db.execute('DELETE FROM resource_locks WHERE task_id=? AND resource=?',(self.task['id'],self.plan['impact']['required_locks'][0]))
        with self.assertRaises(ValueError):self.claim()
        with self.service.tasks.connect() as db:self.assertEqual(version(db),5)


if __name__=='__main__':unittest.main()
