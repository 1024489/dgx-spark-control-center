"""收尾候选RPC：真实守卫、合成节点、管理员身份与原任务绑定。"""
import unittest
from unittest.mock import patch
from controller.daemon import ControllerServer
from controller.rpc import Principal
import test_maintenance_completion_source as fixture


class CompletionPreviewRPCTests(unittest.TestCase):
    write=fixture.CompletionSourceTests.write
    description=fixture.CompletionSourceTests.description
    call=fixture.CompletionSourceTests.call
    receipt=fixture.CompletionSourceTests.receipt
    runner=fixture.CompletionSourceTests.runner
    authority=fixture.CompletionSourceTests.authority
    perform=fixture.CompletionSourceTests.perform
    both=fixture.CompletionSourceTests.both
    locks=fixture.CompletionSourceTests.locks
    observe=fixture.CompletionSourceTests.observe
    new_boot=fixture.CompletionSourceTests.new_boot
    save=fixture.CompletionSourceTests.save
    def setUp(self):
        fixture.CompletionSourceTests.setUp(self);self.daemon_lock.close()
        self.server=ControllerServer(self.root,self.service,roles={501:'admin'});self.addCleanup(self.server.lock.close);self.addCleanup(self.server.server.server_close)
    def rpc(self,method,params,role='admin',actor='uid:501'):
        with patch('time.time',side_effect=lambda:self.now):return self.service.handle(dict(version=1,id='completion-rpc',method=method,params=params),Principal(actor,role))
    def create(self,**extra):return self.rpc('maintenance.completion.preview',dict(task_id=self.task['id'],node_id='worker',expected_actor='uid:501',**extra))
    def count(self):
        with self.service.tasks.connect() as db:
            exists=db.execute("SELECT 1 FROM sqlite_master WHERE lower(name)='maintenance_completion_previews'").fetchone()
            return db.execute('SELECT count(*) FROM maintenance_completion_previews').fetchone()[0] if exists else 0
    def test_admin_can_preview_and_read_own_original_without_node_writes(self):
        before=list(self.locks());self.calls.clear();result=self.create();self.assertTrue(result['ok'],result);plan=result['result']
        self.assertEqual(plan['parent_task_id'],self.task['id']);self.assertEqual(plan['node_id'],'worker');self.assertFalse(plan['execution_available'])
        read=self.rpc('maintenance.completion.preview.get',dict(preview_id=plan['preview_id']));self.assertTrue(read['ok'],read);self.assertEqual(read['result']['plan'],plan);self.assertFalse(read['result']['execution_available'])
        self.assertEqual(self.locks(),before);self.assertEqual(self.count(),1)
        self.assertFalse(any(request['method'] in ('power.complete','power.schedule','power.cancel','action') for _,request,_ in self.calls))
    def test_viewer_stale_role_wrong_identity_and_readonly_cannot_create(self):
        for role in ('viewer','operator'):
            with self.subTest(role=role):self.assertFalse(self.rpc('maintenance.completion.preview',dict(task_id=self.task['id'],node_id='worker',expected_actor='uid:501'),role=role)['ok'])
        self.server.roles={501:'viewer'};self.assertFalse(self.create()['ok']);self.server.roles={501:'admin'}
        self.assertFalse(self.rpc('maintenance.completion.preview',dict(task_id=self.task['id'],node_id='worker',expected_actor='uid:other'))['ok'])
        self.service.read_only=True;self.assertFalse(self.create()['ok']);self.assertEqual(self.count(),0)
    def test_guard_missing_or_boot_change_prevents_preview(self):
        self.service.recovery_control_guard=None;self.assertFalse(self.create()['ok']);self.assertEqual(self.count(),0)
        self.service.recovery_control_guard=self.server.recovery_control_guard;seen=[]
        def change(node,method):
            if method=='power.status':
                seen.append(True)
                if len(seen)==3:self.value['current_boot']='bbbbbbbb-1111-4111-8111-111111111111'
        self.after=change
        self.assertFalse(self.create()['ok']);self.assertEqual(self.count(),0)
    def test_other_admin_cannot_read_and_expired_remains_viewable(self):
        result=self.create();self.assertTrue(result['ok'],result);plan=result['result'];self.server.roles={501:'admin',502:'admin'}
        self.assertFalse(self.rpc('maintenance.completion.preview.get',dict(preview_id=plan['preview_id']),actor='uid:502')['ok'])
        self.now=plan['expires_at']+1;read=self.rpc('maintenance.completion.preview.get',dict(preview_id=plan['preview_id']))
        self.assertTrue(read['ok'],read);self.assertTrue(read['result']['expired']);self.assertFalse(read['result']['execution_available'])

    def test_guard_failure_after_insert_rolls_back_preview_and_format(self):
        from contextlib import contextmanager
        from controller.ingress_schema import version
        original=self.server.recovery_control_guard;checks=[]
        with self.service.tasks.connect() as db:before=version(db)
        @contextmanager
        def guard():
            with original() as check:
                def checked():
                    check();checks.append(True)
                    if len(checks)==2:raise ValueError('模拟来源保护失效')
                yield checked
        self.service.recovery_control_guard=guard
        self.assertFalse(self.create()['ok']);self.assertEqual(len(checks),2);self.assertEqual(self.count(),0)
        with self.service.tasks.connect() as db:self.assertEqual(version(db),before)
        self.assertTrue(self.locks())

    def test_revocation_during_sampling_prevents_persistence(self):
        def revoke(node,method):
            if method=='power.status':self.server.roles={501:'viewer'}
        self.after=revoke;self.assertFalse(self.create()['ok']);self.assertEqual(self.count(),0);self.assertTrue(self.locks())

    def test_capability_requires_admin_and_real_source_guard(self):
        self.assertTrue(self.rpc('system.capabilities',{})['result']['maintenance_completion_previews'])
        self.assertFalse(self.rpc('system.capabilities',{},role='viewer')['result']['maintenance_completion_previews'])
        self.service.recovery_control_guard=None
        self.assertFalse(self.rpc('system.capabilities',{})['result']['maintenance_completion_previews'])

if __name__=='__main__':unittest.main()
