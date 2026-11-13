"""管理员持久维护预览可重开查询；无执行器时仍不能提交维护电源任务。"""
import unittest
import threading
from unittest.mock import patch
from controller.rpc import Principal
import test_power_transport as fixture


class MaintenancePreviewRPCTests(unittest.TestCase):
    write=fixture.PowerPreflightRPCTests.write
    runner=fixture.PowerPreflightRPCTests.runner
    params=fixture.PowerPreflightRPCTests.params
    receipt=fixture.PowerPreflightRPCTests.receipt
    def setUp(self):
        fixture.PowerPreflightRPCTests.setUp(self);self.service.role_lookup=lambda actor:'admin'
    def call(self,method='maintenance.preview',params=None,role='admin',actor='uid:501'):
        params=dict(action='reboot',nodes=['worker'],registry_revision=1) if params is None else params
        with patch.object(self.service.fleet,'collect',return_value=self.observed):return self.service.handle(dict(version=1,id='maintenance-preview',method=method,params=params),Principal(actor,role))
    def preview(self):
        result=self.call();self.assertTrue(result['ok'],result);return result['result']
    def test_saved_preview_is_actor_bound_and_does_not_submit_task_or_lock(self):
        with self.service.tasks.connect() as db:before={table:db.execute('SELECT COUNT(*) FROM '+table).fetchone()[0] for table in ('tasks','task_events','resource_locks')}
        p=self.preview();result=self.call('maintenance.preview.get',dict(preview_id=p['preview_id']))
        self.assertTrue(result['ok'],result);self.assertEqual(result['result']['plan'],p);self.assertFalse(result['result']['expired']);self.assertFalse(result['result']['execution_available'])
        self.assertFalse(self.call('maintenance.preview.get',dict(preview_id=p['preview_id']),actor='uid:502')['ok'])
        with self.service.tasks.connect() as db:after={table:db.execute('SELECT COUNT(*) FROM '+table).fetchone()[0] for table in before}
        self.assertEqual(before,after)
    def test_viewer_operator_revoked_admin_or_readonly_cannot_create_confirmation(self):
        for role in ('viewer','operator'):
            with self.subTest(role=role):self.assertFalse(self.call(role=role)['ok'])
        self.service.role_lookup=lambda actor:'viewer';self.assertFalse(self.call()['ok'])
        self.service.role_lookup=lambda actor:'admin';self.service.read_only=True;self.assertFalse(self.call()['ok'])
    def test_original_preview_remains_readable_after_expiry_and_flag_closure(self):
        p=self.preview();self.control['power_maintenance']=False;self.write('control.json',self.control);self.service.maintenance_store.clock=lambda:p['expires_at']+1
        result=self.call('maintenance.preview.get',dict(preview_id=p['preview_id']));self.assertTrue(result['ok'],result);self.assertTrue(result['result']['expired']);self.assertEqual(result['result']['plan'],p)
    def test_missing_root_authorization_creates_no_saved_preview(self):
        self.enabled=False;self.description.update(enabled=False,actions=[],reason='closed',root=None)
        self.assertFalse(self.call()['ok'])
        with self.service.tasks.connect() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM maintenance_previews').fetchone()[0],0)
    def test_no_executor_means_no_public_maintenance_task_even_with_saved_preview(self):
        p=self.preview();payload={key:p[key] for key in ('preview_id','plan_sha256','control_generation')}
        result=self.call('tasks.submit',dict(key='new-power',action='maintain_power',payload=payload));self.assertFalse(result['ok'])
        caps=self.call('system.capabilities',{})['result'];self.assertTrue(caps.get('maintenance_previews'));self.assertEqual(caps['maintenance_actions'],[])
    def test_node_011_preview_is_persistent_but_does_not_enable_execution(self):
        self.version='0.11.0';plan=self.preview();self.assertEqual(plan['nodes']['worker']['component_version'],'0.11.0')
        self.assertFalse(self.call('maintenance.preview.get',dict(preview_id=plan['preview_id']))['result']['execution_available'])
    def test_unknown_scope_and_injected_execution_fields_never_create_preview(self):
        base=dict(action='reboot',nodes=['worker'],registry_revision=1)
        for change in [dict(nodes=['business']),dict(force=True),dict(command='shutdown'),dict(registry_revision=2)]:
            with self.subTest(change=change):self.assertFalse(self.call(params=dict(base,**change))['ok'])
    def test_role_revoked_while_original_preview_read_waits_is_not_delivered(self):
        p=self.preview();role=['admin'];self.service.role_lookup=lambda actor:role[0]
        store=self.service.maintenance_store;original=store.get_preview;entered=threading.Event();results=[]
        def waiting(*args):
            entered.set();return original(*args)
        with store.connect(write=True,exclusive=True) as db:
            with patch.object(store,'get_preview',side_effect=waiting):
                thread=threading.Thread(target=lambda:results.append(self.call('maintenance.preview.get',dict(preview_id=p['preview_id']))))
                thread.start()
                try:
                    self.assertTrue(entered.wait(2));thread.join(.08);self.assertTrue(thread.is_alive());role[0]='viewer'
                finally:
                    db.rollback();thread.join(5)
        self.assertFalse(thread.is_alive());self.assertEqual(len(results),1);self.assertFalse(results[0]['ok'],results[0]);self.assertNotIn('result',results[0])
    def test_role_revoked_during_authority_source_read_cannot_save_preview(self):
        role=['admin'];active=[False];self.service.role_lookup=lambda actor:role[0];original=self.service.maintenance_authority
        def authority(actor):
            active[0]=True
            try:return original(actor)
            finally:active[0]=False
        def ready():
            if active[0]:role[0]='viewer'
            return True
        with patch.object(self.service,'maintenance_authority',side_effect=authority),patch.object(self.service.power_transport,'ready',side_effect=ready):
            self.assertFalse(self.call()['ok'])
        with self.service.tasks.connect() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM maintenance_previews').fetchone()[0],0)
