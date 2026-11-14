"""原电源联锁收尾预览绑定双读、新boot与当前来源，不发节点动作。"""
import copy
import unittest
import test_maintenance_boots as fixture


class CompletionPreviewTests(unittest.TestCase):
    write=fixture.MaintenanceBootTests.write
    description=fixture.MaintenanceBootTests.description
    call=fixture.MaintenanceBootTests.call
    receipt=fixture.MaintenanceBootTests.receipt
    runner=fixture.MaintenanceBootTests.runner
    authority=fixture.MaintenanceBootTests.authority
    perform=fixture.MaintenanceBootTests.perform
    both=fixture.MaintenanceBootTests.both
    locks=fixture.MaintenanceBootTests.locks
    observe=fixture.MaintenanceBootTests.observe
    new_boot=fixture.MaintenanceBootTests.new_boot
    save=fixture.MaintenanceBootTests.save
    def setUp(self):
        fixture.MaintenanceBootTests.setUp(self);self.new_boot();self.report=self.observe();self.save(self.report)
        self.source=dict(control_sha256='a'*64,transport_pin=self.plan['nodes']['worker']['transport_pin'],current_boot=fixture.NEW_BOOT)
    def preview(self,report=None):
        return self.service.maintenance_store.create_completion_preview(self.task['id'],'worker','uid:501',self.report if report is None else report,self.authority,lambda plan,node:copy.deepcopy(self.source))
    def test_preview_binds_original_intent_and_retains_all_locks(self):
        before=list(self.locks());effects=list(self.power_effects);value=self.preview()
        self.assertEqual(value['parent_task_id'],self.task['id']);self.assertEqual(value['node_id'],'worker');self.assertEqual(value['recovery_boot'],fixture.NEW_BOOT)
        self.assertEqual(value['original_action_id'],self.intent['action_id']);self.assertEqual(value['original_plan_sha256'],self.plan['plan_sha256'])
        self.assertFalse(value['execution_available']);self.assertEqual(self.locks(),before);self.assertEqual(self.power_effects,effects)
        self.assertEqual(self.service.maintenance_store.get_completion_preview('uid:501',value['preview_id']),value)
    def test_forged_or_stale_observation_and_changed_source_are_rejected(self):
        bad=copy.deepcopy(self.report);bad['samples']['worker'][0]['receipt']['task_id']='f'*32
        with self.assertRaises(ValueError):self.preview(bad)
        self.source['current_boot']='bbbbbbbb-1111-4111-8111-111111111111'
        with self.assertRaises(ValueError):self.preview()
        self.source['current_boot']=fixture.NEW_BOOT;self.source['transport_pin']='f'*64
        with self.assertRaises(ValueError):self.preview()
        self.source['transport_pin']=self.plan['nodes']['worker']['transport_pin'];self.now+=31
        with self.assertRaises(ValueError):self.preview()
    def test_revoked_role_wrong_node_and_missing_lock_are_rejected(self):
        self.actor_role='viewer'
        with self.assertRaises(ValueError):self.preview()
        self.actor_role='admin'
        with self.assertRaises(ValueError):self.service.maintenance_store.create_completion_preview(self.task['id'],'head','uid:501',self.report,self.authority,lambda plan,node:self.source)
        with self.service.tasks.connect(write=True) as db:db.execute('DELETE FROM resource_locks WHERE task_id=? AND resource=?',(self.task['id'],self.plan['impact']['required_locks'][0]))
        with self.assertRaises(ValueError):self.preview()
    def test_authority_revoked_during_last_source_check_does_not_persist(self):
        calls=[]
        def source(plan,node):
            calls.append(node)
            if len(calls)==2:self.actor_role='viewer'
            return copy.deepcopy(self.source)
        with self.assertRaises(ValueError):self.service.maintenance_store.create_completion_preview(self.task['id'],'worker','uid:501',self.report,self.authority,source)
        with self.service.tasks.connect() as db:self.assertEqual(db.execute('SELECT count(*) FROM maintenance_completion_previews').fetchone()[0],0)
    def test_mutated_shared_source_object_cannot_preserve_old_boot(self):
        calls=[];shared=copy.deepcopy(self.source)
        def source(plan,node):
            calls.append(node)
            if len(calls)==2:shared['current_boot']='bbbbbbbb-1111-4111-8111-111111111111'
            return shared
        with self.assertRaises(ValueError):self.service.maintenance_store.create_completion_preview(self.task['id'],'worker','uid:501',self.report,self.authority,source)
        with self.service.tasks.connect() as db:self.assertEqual(db.execute('SELECT count(*) FROM maintenance_completion_previews').fetchone()[0],0)


if __name__=='__main__':unittest.main()
