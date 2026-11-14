"""明确收尾意图不可变、同键可查询；本阶段不发送节点命令。"""
import copy
import unittest
from controller.ingress_schema import version
import test_maintenance_completion_preview as fixture


class CompletionIntentTests(unittest.TestCase):
    write=fixture.CompletionPreviewTests.write
    description=fixture.CompletionPreviewTests.description
    call=fixture.CompletionPreviewTests.call
    receipt=fixture.CompletionPreviewTests.receipt
    runner=fixture.CompletionPreviewTests.runner
    authority=fixture.CompletionPreviewTests.authority
    perform=fixture.CompletionPreviewTests.perform
    both=fixture.CompletionPreviewTests.both
    locks=fixture.CompletionPreviewTests.locks
    observe=fixture.CompletionPreviewTests.observe
    new_boot=fixture.CompletionPreviewTests.new_boot
    save=fixture.CompletionPreviewTests.save
    preview=fixture.CompletionPreviewTests.preview
    def setUp(self):
        fixture.CompletionPreviewTests.setUp(self);self.value=self.preview();self.enabled=True
    def permission(self,actor):
        value=self.authority(actor);value['completion_recovery_enabled']=self.enabled;return value
    def submit(self,key='recovery-key',preview=None,source=None):
        value=preview or self.value
        return self.service.maintenance_store.record_completion_intent('uid:501',key,value['preview_id'],value['plan_sha256'],self.permission,source or (lambda plan,node:copy.deepcopy(self.source)),daemon_lock=self.daemon_lock)
    def test_original_confirmation_is_saved_once_with_unique_node_request(self):
        before=list(self.locks());effects=list(self.power_effects);intent=self.submit()
        self.assertEqual(intent['parent_task_id'],self.task['id']);self.assertEqual(intent['node_id'],'worker');self.assertEqual(intent['status'],'accepted')
        params=intent['request']['params'];self.assertEqual(params['task_id'],self.task['id']);self.assertEqual(params['action_id'],self.intent['action_id']);self.assertEqual(params['recovery_boot'],fixture.fixture.NEW_BOOT)
        self.assertEqual(intent['request']['method'],'power.complete');self.assertEqual(self.locks(),before);self.assertEqual(self.power_effects,effects)
        with self.service.tasks.connect() as db:self.assertEqual(version(db),5)
        self.enabled=False;self.now+=100;self.assertEqual(self.submit(),intent)
    def test_same_key_different_body_or_second_request_for_node_is_rejected(self):
        self.submit();changed=dict(self.value,plan_sha256='f'*64)
        with self.assertRaises(ValueError):self.submit(preview=changed)
        with self.assertRaises(ValueError):self.submit(key='other-key')
        self.assertTrue(self.locks())
    def test_expired_or_disabled_confirmation_never_changes_format(self):
        self.enabled=False
        with self.assertRaises(ValueError):self.submit()
        self.enabled=True;self.now+=31
        with self.assertRaises(ValueError):self.submit()
        with self.service.tasks.connect() as db:self.assertEqual(version(db),4)
    def test_changed_source_or_missing_lock_is_rejected(self):
        self.source['current_boot']='bbbbbbbb-1111-4111-8111-111111111111'
        with self.assertRaises(ValueError):self.submit()
        self.source['current_boot']=fixture.fixture.NEW_BOOT
        with self.service.tasks.connect(write=True) as db:db.execute('DELETE FROM resource_locks WHERE task_id=? AND resource=?',(self.task['id'],self.plan['impact']['required_locks'][0]))
        with self.assertRaises(ValueError):self.submit()
    def test_clock_rollback_during_source_check_cannot_accept_future_preview(self):
        self.now+=20;self.value=self.preview()
        def source(plan,node):
            self.now-=11
            return copy.deepcopy(self.source)
        with self.assertRaises(ValueError):self.submit(source=source)
        with self.service.tasks.connect() as db:self.assertEqual(version(db),4)


if __name__=='__main__':unittest.main()
