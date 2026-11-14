"""维护恢复选择应绑定原任务和实时预检查，不能触发执行。"""
import unittest
import test_maintenance_recovery_modes as fixture


class RecoveryDraftTests(unittest.TestCase):
    write=fixture.RecoveryModeCandidatesTests.write
    description=fixture.RecoveryModeCandidatesTests.description
    call=fixture.RecoveryModeCandidatesTests.call
    receipt=fixture.RecoveryModeCandidatesTests.receipt
    runner=fixture.RecoveryModeCandidatesTests.runner
    authority=fixture.RecoveryModeCandidatesTests.authority
    perform=fixture.RecoveryModeCandidatesTests.perform
    both=fixture.RecoveryModeCandidatesTests.both
    locks=fixture.RecoveryModeCandidatesTests.locks
    add_mode=fixture.RecoveryModeCandidatesTests.add_mode
    def setUp(self):fixture.RecoveryModeCandidatesTests.setUp(self)
    def draft(self,choice,role='admin'):
        return self.call('maintenance.recovery.draft',dict(task_id=self.task['id'],choice=choice),role=role)
    def test_manual_draft_is_bound_and_read_back_without_device_action(self):
        locks=list(self.locks());effects=list(self.power_effects)
        result=self.draft(dict(policy='manual'));self.assertTrue(result['ok'],result);value=result['result']
        self.assertEqual(value['parent_task_id'],self.task['id']);self.assertEqual(value['original_plan_sha256'],self.plan['plan_sha256']);self.assertEqual(value['choice'],dict(policy='manual'))
        self.assertFalse(value['execution_available']);self.assertFalse(value['services_restored']);self.assertFalse(value['business_verified']);self.assertFalse(value['complete'])
        read=self.call('maintenance.recovery.draft.get',dict(task_id=self.task['id'],draft_id=value['draft_id']))
        self.assertTrue(read['ok'],read);self.assertEqual(read['result'],value);self.assertEqual(self.locks(),locks);self.assertEqual(self.power_effects,effects)
    def test_mode_draft_binds_current_approval_and_rejects_revoked(self):
        mode=self.add_mode('自定义恢复',approved=True);approval=self.service.recovery_mode_approvals.active(mode['id'],1)
        choice=dict(policy='approved_mode',mode_id=mode['id'],revision=1,approval_id=approval['approval_id'],mode_sha256=approval['mode_sha256'])
        result=self.draft(choice);self.assertTrue(result['ok'],result);self.assertEqual(result['result']['mode'],mode);self.assertEqual(result['result']['approval'],approval)
        self.service.recovery_mode_approvals.revoke('uid:501','revoke',approval['approval_id'],lambda _:dict(role='admin',read_only=False),expected_approval_version=1)
        self.assertFalse(self.draft(choice)['ok'])
    def test_approval_revoked_after_preflight_is_not_saved(self):
        from unittest.mock import patch
        mode=self.add_mode('审批切换',approved=True);approval=self.service.recovery_mode_approvals.active(mode['id'],1)
        choice=dict(policy='approved_mode',mode_id=mode['id'],revision=1,approval_id=approval['approval_id'],mode_sha256=approval['mode_sha256'])
        original=self.service.maintenance_store.create_recovery_draft
        def create(*args):
            self.service.recovery_mode_approvals.revoke('uid:501','change-after-read',approval['approval_id'],lambda _:dict(role='admin',read_only=False),expected_approval_version=1)
            return original(*args)
        with patch.object(self.service.maintenance_store,'create_recovery_draft',side_effect=create):self.assertFalse(self.draft(choice)['ok'])
        self.assertFalse(any(k.startswith('maintenance-recovery-draft:') for k in self.service.tasks.checkpoints(self.task['id'])))
    def test_other_administrator_cannot_read_original_actors_draft(self):
        from controller.rpc import Principal
        value=self.draft(dict(policy='manual'))['result']
        request=dict(version=1,id='other',method='maintenance.recovery.draft.get',params=dict(task_id=self.task['id'],draft_id=value['draft_id']))
        self.assertFalse(self.service.handle(request,Principal('uid:other','admin'))['ok'])

    def test_drafts_are_bounded_and_excluded_from_original_task_result(self):
        from unittest.mock import patch
        with patch('controller.maintenance_tasks.MAX_RECOVERY_DRAFT_COUNT',2,create=True):
            first=self.draft(dict(policy='manual'));second=self.draft(dict(policy='manual'));third=self.draft(dict(policy='manual'))
        self.assertTrue(first['ok'],first);self.assertTrue(second['ok'],second);self.assertFalse(third['ok'])
        result=self.call('tasks.result',dict(task_id=self.task['id']))
        self.assertTrue(result['ok'],result);self.assertIn('maintenance-plan',result['result'])
        self.assertFalse(any(key.startswith('maintenance-recovery-draft:') for key in result['result']))
        self.assertTrue(self.call('maintenance.recovery.draft.get',dict(task_id=self.task['id'],draft_id=first['result']['draft_id']))['ok'])
        self.assertTrue(self.locks())

    def test_record_can_be_read_in_readonly_service_but_new_draft_is_rejected(self):
        value=self.draft(dict(policy='manual'))['result'];self.service.read_only=True
        read=self.call('maintenance.recovery.draft.get',dict(task_id=self.task['id'],draft_id=value['draft_id']))
        self.assertTrue(read['ok'],read);self.assertEqual(read['result'],value)
        self.assertFalse(self.draft(dict(policy='manual'))['ok'])

    def test_connection_changed_during_final_authority_cannot_save_draft(self):
        from unittest.mock import patch
        original=self.service.maintenance_store.create_recovery_draft
        def create(task,actor,choice,preflight,authority,source):
            calls=[]
            def changing(who):
                calls.append(True)
                if len(calls)==4:
                    self.fleet['peers']['worker']['host']='192.0.2.99';self.write('fleet.json',self.fleet)
                return authority(who)
            return original(task,actor,choice,preflight,changing,source)
        with patch.object(self.service.maintenance_store,'create_recovery_draft',side_effect=create):self.assertFalse(self.draft(dict(policy='manual'))['ok'])
        self.assertFalse(any(key.startswith('maintenance-recovery-draft:') for key in self.service.tasks.checkpoints(self.task['id'])))

    def test_revoked_during_source_check_cannot_save_draft(self):
        from unittest.mock import patch
        original=self.service.maintenance_store.create_recovery_draft
        def create(task,actor,choice,preflight,authority,source):
            def changing(plan,checked):
                source(plan,checked);self.service.role_lookup=lambda _: 'viewer'
            return original(task,actor,choice,preflight,authority,changing)
        with patch.object(self.service.maintenance_store,'create_recovery_draft',side_effect=create):self.assertFalse(self.draft(dict(policy='manual'))['ok'])
        self.assertFalse(any(key.startswith('maintenance-recovery-draft:') for key in self.service.tasks.checkpoints(self.task['id'])))

    def test_nonadmin_wrong_approval_and_missing_locks_are_rejected(self):
        self.assertFalse(self.draft(dict(policy='manual'),role='viewer')['ok'])
        mode=self.add_mode('其他',approved=True);approval=self.service.recovery_mode_approvals.active(mode['id'],1)
        choice=dict(policy='approved_mode',mode_id=mode['id'],revision=1,approval_id='f'*32,mode_sha256=approval['mode_sha256'])
        self.assertFalse(self.draft(choice)['ok'])
        with self.service.tasks.connect(write=True) as db:db.execute('DELETE FROM resource_locks WHERE task_id=? AND resource=?',(self.task['id'],self.plan['impact']['required_locks'][0]))
        self.assertFalse(self.draft(dict(policy='manual'))['ok'])

if __name__=='__main__':unittest.main()
