"""审批接口由认证身份产生记录，不执行模式切换。"""
import tempfile
import fcntl
from pathlib import Path
import unittest
from controller.rpc import RPCService, Principal
from test_recovery_mode_approval import mode


class RecoveryModeApprovalRPCTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.service=RPCService(self.tmp.name);self.role='admin';self.service.role_lookup=lambda actor:self.role
        with self.service.modes.connect(write=True) as db:db.execute('INSERT INTO registry_revisions VALUES (?,?)',(4,'{"revision":4}'))
        self.mode=self.service.modes.save({k:mode()[k] for k in ('name','description','scope','desired')},catalog_revision=4)
        lock=Path(self.tmp.name)/'daemon.lock';lock.touch(mode=0o600);self.daemon_lock=lock.open('r+');fcntl.flock(self.daemon_lock,fcntl.LOCK_EX|fcntl.LOCK_NB);self.addCleanup(self.daemon_lock.close);self.service.recovery_mode_approvals.daemon_lock=self.daemon_lock
        self.principal=Principal('uid:501','admin')
    def call(self,method,params,principal=None):return self.service.handle(dict(version=1,id='test',method=method,params=params),principal or self.principal)
    def preview(self):return self.call('modes.recovery.approval.preview',dict(mode_id=self.mode['id'],revision=1))
    def test_preview_approve_revoke_and_reopen_keep_execution_disabled(self):
        preview=self.preview();self.assertTrue(preview['ok']);item=preview['result'];self.assertIsNone(item['approval']);self.assertFalse(item['execution_available'])
        request=dict(mode_id=self.mode['id'],revision=1,key='key',mode_sha256=item['mode_sha256'],catalog_revision=4,approval_version=item['approval_version'],expected_actor='uid:501')
        result=self.call('modes.recovery.approval.approve',request);self.assertTrue(result['ok']);self.assertTrue(result['result']['receipt_is_historical']);self.assertFalse(result['result']['execution_available']);self.assertEqual(result['result']['receipt']['approved_by'],'uid:501')
        self.assertEqual(self.call('modes.recovery.approval.approve',request)['result'],result['result'])
        self.assertEqual(self.preview()['result']['approval'],result['result']['receipt'])
        revoked=self.call('modes.recovery.approval.revoke',dict(approval_id=result['result']['receipt']['approval_id'],key='revoke',approval_version=1,expected_actor='uid:501'))
        self.assertTrue(revoked['ok']);self.assertEqual(revoked['result']['receipt']['status'],'revoked');self.assertIsNone(self.preview()['result']['approval'])
    def test_viewer_operator_revoked_and_readonly_cannot_modify_approval(self):
        params=dict(mode_id=self.mode['id'],revision=1,key='key',mode_sha256='a'*64,catalog_revision=4,approval_version=0,expected_actor='uid:501')
        for role in ('viewer','operator'):
            self.assertFalse(self.call('modes.recovery.approval.approve',params,Principal('uid:501',role))['ok'])
        self.role='viewer';self.assertFalse(self.call('modes.recovery.approval.approve',params)['ok']);self.assertFalse(self.preview()['ok'])
        self.role='admin';self.service.read_only=True;self.assertFalse(self.call('modes.recovery.approval.approve',params)['ok']);self.assertTrue(self.preview()['ok'])
    def test_capability_distinguishes_admin_read_and_write(self):
        caps=self.call('system.capabilities',{})['result']
        self.assertEqual(caps['recovery_mode_approval_protocol'],2);self.assertTrue(caps['recovery_mode_approval_read']);self.assertTrue(caps['recovery_mode_approval_write'])
        self.service.read_only=True;caps=self.call('system.capabilities',{})['result']
        self.assertTrue(caps['recovery_mode_approval_read']);self.assertFalse(caps['recovery_mode_approval_write'])
        self.role='viewer';caps=self.call('system.capabilities',{})['result']
        self.assertFalse(caps['recovery_mode_approval_read']);self.assertFalse(caps['recovery_mode_approval_write'])

    def test_fence_then_late_request_is_rejected_over_real_rpc(self):
        p=dict(mode_id=self.mode['id'],revision=1);item=self.preview()['result']
        late=dict(**p,key='late',mode_sha256=item['mode_sha256'],catalog_revision=4,approval_version=0,expected_actor='uid:501')
        fence=self.call('modes.recovery.approval.fence',dict(**p,key='fence',approval_version=0,expected_actor='uid:501'))
        self.assertTrue(fence['ok']);self.assertEqual(fence['result']['approval_version'],1)
        self.assertFalse(self.call('modes.recovery.approval.approve',late)['ok'])
        self.assertEqual(self.preview()['result']['approval_version'],1)
        self.assertIsNone(self.preview()['result']['approval'])

    def test_changed_authenticated_identity_cannot_approve(self):
        item=self.preview()['result']
        params=dict(mode_id=self.mode['id'],revision=1,key='other',mode_sha256=item['mode_sha256'],catalog_revision=4,approval_version=0,expected_actor='uid:other')
        self.assertFalse(self.call('modes.recovery.approval.approve',params)['ok'])
        self.assertIsNone(self.preview()['result']['approval'])

    def test_wrong_digest_and_client_supplied_identity_are_rejected(self):
        params=dict(mode_id=self.mode['id'],revision=1,key='key',mode_sha256='f'*64,catalog_revision=4,approval_version=0,expected_actor='uid:501')
        self.assertFalse(self.call('modes.recovery.approval.approve',params)['ok'])
        params['approved_by']='uid:attacker';self.assertFalse(self.call('modes.recovery.approval.approve',params)['ok'])


class RecoveryApprovalUnixTests(unittest.TestCase):
    def test_real_peer_identity_and_restart_preserve_revoke(self):
        import os
        import threading
        from pathlib import Path
        from controller.daemon import ControllerServer, rpc_exchange
        with tempfile.TemporaryDirectory(prefix='mode-recovery-',dir='/private/tmp') as folder:
            root=Path(folder);service=RPCService(root)
            with service.modes.connect(write=True) as db:db.execute('INSERT INTO registry_revisions VALUES (?,?)',(4,'{"revision":4}'))
            value=service.modes.save({k:mode()[k] for k in ('name','description','scope','desired')},catalog_revision=4)
            def launch(service):
                server=ControllerServer(root,service);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start();return server,thread
            def call(method,params):return rpc_exchange(root/'control.sock',dict(version=1,id='real-uid',method=method,params=params))
            server,thread=launch(service)
            try:
                p=dict(mode_id=value['id'],revision=1);preview=call('modes.recovery.approval.preview',p)['result']
                result=call('modes.recovery.approval.approve',dict(**p,key='approve',mode_sha256=preview['mode_sha256'],catalog_revision=4,approval_version=preview['approval_version'],expected_actor='uid:'+str(os.getuid())))['result']
                self.assertEqual(result['receipt']['approved_by'],'uid:'+str(os.getuid()))
                self.assertTrue(call('modes.recovery.approval.revoke',dict(approval_id=result['receipt']['approval_id'],key='revoke',approval_version=1,expected_actor='uid:'+str(os.getuid())))['ok'])
            finally:server.shutdown();thread.join(timeout=10);self.assertFalse(thread.is_alive())
            server,thread=launch(RPCService(root))
            try:self.assertIsNone(call('modes.recovery.approval.preview',p)['result']['approval'])
            finally:server.shutdown();thread.join(timeout=10);self.assertFalse(thread.is_alive())


if __name__=='__main__':unittest.main()
