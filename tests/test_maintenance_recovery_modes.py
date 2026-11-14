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
    def test_old_catalog_approval_does_not_hide_current_approved_mode(self):
        import json
        from core.database import canonical
        stale=self.add_mode('旧目录批准',approved=True);valid=self.add_mode('当前批准',approved=True)
        stale['catalog_revision']=self.plan['registry']['revision']+1
        with self.service.tasks.connect(write=True) as db:
            db.execute('UPDATE mode_revisions SET payload=? WHERE mode_id=? AND revision=1',(canonical(stale),stale['id']))
            row=db.execute('SELECT payload FROM mode_recovery_approvals WHERE mode_id=?',(stale['id'],)).fetchone();record=json.loads(row[0]);record['catalog_revision']=stale['catalog_revision'];record['mode_sha256']=recovery_mode_fingerprint(stale)
            db.execute('UPDATE mode_recovery_approvals SET payload=? WHERE mode_id=?',(canonical(record),stale['id']))
        value=self.read();self.assertTrue(value['ok'],value)
        self.assertEqual([item['mode']['id'] for item in value['result']['modes']],[valid['id']])

    def test_unapproved_only_and_superseded_approved_mode_are_omitted(self):
        value=self.add_mode('已批准',approved=True);self.add_mode('未批准')
        self.service.modes.save({k:value[k] for k in ('name','description','scope','desired')},value['id'],expected_revision=1,catalog_revision=value['catalog_revision'])
        self.assertEqual(self.read()['result']['modes'],[])
    def test_displays_missing_and_extra_scope_as_facts_not_permission(self):
        original=self.plan['impact'];one=original['services'][0]['id']
        value=self.service.modes.save(dict(name='范围不同',description='',scope=['unrelated'],desired={one:'stopped','other-service':'running'}),catalog_revision=self.plan['registry']['revision'])
        self.service.recovery_mode_approvals.approve('uid:501','different',value['id'],1,lambda actor:dict(role='admin',read_only=False),expected_sha256=recovery_mode_fingerprint(value),expected_catalog_revision=value['catalog_revision'],expected_approval_version=0)
        item=self.read()['result']['modes'][0]
        self.assertEqual(item['additional_services'],['other-service']);self.assertEqual(item['additional_nodes'],['unrelated'])
        self.assertEqual(item['affected_services_not_specified'],sorted({x['id'] for x in original['services']}-{one}))
        self.assertFalse(self.read()['result']['execution_available'])
    def test_revocation_during_last_authority_check_rejects_snapshot(self):
        from unittest.mock import patch
        original=self.service.maintenance_authority;calls=[]
        def authority(actor):
            calls.append(True)
            if len(calls)==3:self.service.role_lookup=lambda _: 'viewer'
            return original(actor)
        with patch.object(self.service,'maintenance_authority',side_effect=authority):self.assertFalse(self.read()['ok'])

    def test_viewer_and_lost_parent_lock_are_rejected(self):
        self.assertFalse(self.read('viewer')['ok'])
        with self.service.tasks.connect(write=True) as db:db.execute('DELETE FROM resource_locks WHERE task_id=? AND resource=?',(self.task['id'],self.plan['impact']['required_locks'][0]))
        self.assertFalse(self.read()['ok'])

if __name__=='__main__':unittest.main()
