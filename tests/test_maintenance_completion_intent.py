"""明确收尾意图不可变、同键可查询；本阶段不发送节点命令。"""
import copy
from contextlib import nullcontext
import importlib.util
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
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
        value=self.authority(actor);value['completion_recovery_enabled']=self.enabled;value['control_sha256']=self.source['control_sha256'];value['transport_pin']=self.source['transport_pin'];return value
    def submit(self,key='recovery-key',preview=None,source=None):
        value=preview or self.value
        return self.service.maintenance_store.record_completion_intent('uid:501',key,value['preview_id'],value['plan_sha256'],self.permission,source or (lambda plan,node:copy.deepcopy(self.source)),daemon_lock=self.daemon_lock,guard=nullcontext)
    def test_original_confirmation_is_saved_once_with_unique_node_request(self):
        before=list(self.locks());effects=list(self.power_effects);intent=self.submit()
        self.assertEqual(intent['parent_task_id'],self.task['id']);self.assertEqual(intent['node_id'],'worker');self.assertEqual(intent['status'],'accepted')
        params=intent['request']['params'];self.assertEqual(params['task_id'],self.task['id']);self.assertEqual(params['action_id'],self.intent['action_id']);self.assertEqual(params['recovery_boot'],fixture.fixture.NEW_BOOT)
        self.assertEqual(intent['request']['method'],'power.complete');self.assertEqual(self.locks(),before);self.assertEqual(self.power_effects,effects)
        with self.service.tasks.connect() as db:self.assertEqual(version(db),5)
        self.enabled=False;self.now+=100;self.assertEqual(self.submit(),intent)

    def test_acceptance_requires_control_source_guard(self):
        with self.assertRaises(ValueError):
            self.service.maintenance_store.record_completion_intent('uid:501','recovery-key',self.value['preview_id'],self.value['plan_sha256'],self.permission,lambda plan,node:copy.deepcopy(self.source),daemon_lock=self.daemon_lock)
        with self.service.tasks.connect() as db:self.assertEqual(version(db),4)

    def test_guard_invalidated_after_insert_rolls_back_acceptance(self):
        from contextlib import contextmanager
        checks=[]
        @contextmanager
        def broken_guard():
            def check():
                checks.append(True)
                if len(checks)==2:raise ValueError('模拟控制配置锁被替换')
            yield check
        with self.assertRaises(ValueError):
            self.service.maintenance_store.record_completion_intent('uid:501','recovery-key',self.value['preview_id'],self.value['plan_sha256'],self.permission,lambda plan,node:copy.deepcopy(self.source),daemon_lock=self.daemon_lock,guard=broken_guard)
        with self.service.tasks.connect() as db:self.assertEqual(version(db),4)
        self.assertEqual(len(checks),2)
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
    def test_shared_request_keys_cannot_be_reused_by_other_task_types(self):
        from controller.recipe_runtime import RuntimeStore
        from controller.model_validation_tasks import ModelValidationStore
        self.submit()
        with self.assertRaises(ValueError):self.service.tasks.submit('uid:501','recovery-key','inspect',{})
        with self.assertRaises(ValueError):self.service.tasks.withdraw('uid:501','recovery-key','inspect',{})
        with self.service.tasks.connect() as db:
            with self.assertRaises(ValueError):RuntimeStore._reject_task_key(db,'uid:501','recovery-key')
            with self.assertRaises(ValueError):ModelValidationStore._model_recovery_lookup(db,self.task['id'],'uid:501','recovery-key',self.plan['control_generation'],{})
    def test_existing_task_key_cannot_be_used_for_completion(self):
        self.service.tasks.submit('uid:501','occupied','inspect',{})
        with self.assertRaises(ValueError):self.submit(key='occupied')
        with self.service.tasks.connect() as db:self.assertEqual(version(db),4)
    def test_format5_rejects_old_real_component_and_old_installer(self):
        import test_install as install
        self.submit();project=Path(__file__).resolve().parents[1]
        old=subprocess.run(['git','show','420da01:controller/ingress_schema.py'],cwd=project,check=True,capture_output=True,text=True).stdout
        with tempfile.TemporaryDirectory(prefix='completion-old-',dir='/private/tmp') as folder:
            root=Path(folder);module=root/'old_schema.py';module.write_text(old)
            spec=importlib.util.spec_from_file_location('controller.old_completion_schema',module);old_schema=importlib.util.module_from_spec(spec);spec.loader.exec_module(old_schema)
            before=self.service.tasks.path.read_bytes()
            with self.assertRaises(ValueError):old_schema.preflight(self.service.tasks.path)
            self.assertEqual(before,self.service.tasks.path.read_bytes())
            target=root/'.local/state/sparkmanager/control.sqlite';target.parent.mkdir(parents=True,mode=0o700);shutil.copyfile(self.service.tasks.path,target);os.chmod(target,0o600);before=target.read_bytes()
            with self.assertRaisesRegex(ValueError,'格式|兼容'):install.installer.confirm_database_compatible(root,'0.54.0')
            install.installer.confirm_database_compatible(root,'0.55.0');self.assertEqual(target.read_bytes(),before)
    def test_failure_after_format5_transition_rolls_back_entire_intent(self):
        from controller.ingress_schema import require_completion_intent_format
        def fail(db):require_completion_intent_format(db);raise RuntimeError('注入格式升级后故障')
        with patch('controller.maintenance_tasks.require_completion_intent_format',side_effect=fail):
            with self.assertRaises(RuntimeError):self.submit()
        with self.service.tasks.connect() as db:
            self.assertEqual(version(db),4);self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='maintenance_completion_intents'").fetchone())
    def test_source_change_during_final_authority_cannot_persist_intent(self):
        calls=[]
        def authority(actor):
            calls.append(True)
            if len(calls)==3:self.source['control_sha256']='b'*64
            return self.permission(actor)
        with self.assertRaises(ValueError):self.service.maintenance_store.record_completion_intent('uid:501','recovery-key',self.value['preview_id'],self.value['plan_sha256'],authority,lambda plan,node:copy.deepcopy(self.source),daemon_lock=self.daemon_lock,guard=nullcontext)
        with self.service.tasks.connect() as db:self.assertEqual(version(db),4)
    def test_authority_revoked_during_source_check_cannot_persist_intent(self):
        def source(plan,node):self.actor_role='viewer';return copy.deepcopy(self.source)
        with self.assertRaises(ValueError):self.submit(source=source)
        with self.service.tasks.connect() as db:self.assertEqual(version(db),4)
    def test_connection_change_during_final_authority_cannot_persist_intent(self):
        calls=[]
        def authority(actor):
            calls.append(True)
            if len(calls)==3:self.source['transport_pin']='f'*64
            return self.permission(actor)
        with self.assertRaises(ValueError):self.service.maintenance_store.record_completion_intent('uid:501','recovery-key',self.value['preview_id'],self.value['plan_sha256'],authority,lambda plan,node:copy.deepcopy(self.source),daemon_lock=self.daemon_lock,guard=nullcontext)
        with self.service.tasks.connect() as db:self.assertEqual(version(db),4)


if __name__=='__main__':unittest.main()
