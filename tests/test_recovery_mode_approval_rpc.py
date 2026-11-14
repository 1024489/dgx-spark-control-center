"""审批接口由认证身份产生记录，不执行模式切换。"""
import tempfile
import unittest
from controller.rpc import RPCService, Principal
from test_recovery_mode_approval import mode


class RecoveryModeApprovalRPCTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.service=RPCService(self.tmp.name);self.role='admin';self.service.role_lookup=lambda actor:self.role
        with self.service.modes.connect(write=True) as db:db.execute('INSERT INTO registry_revisions VALUES (?,?)',(4,'{"revision":4}'))
        self.mode=self.service.modes.save({k:mode()[k] for k in ('name','description','scope','desired')},catalog_revision=4)
        self.principal=Principal('uid:501','admin')
    def call(self,method,params,principal=None):return self.service.handle(dict(version=1,id='test',method=method,params=params),principal or self.principal)
    def preview(self):return self.call('modes.recovery.approval.preview',dict(mode_id=self.mode['id'],revision=1))
    def test_preview_approve_revoke_and_reopen_keep_execution_disabled(self):
        preview=self.preview();self.assertTrue(preview['ok']);item=preview['result'];self.assertIsNone(item['approval']);self.assertFalse(item['execution_available'])
        request=dict(mode_id=self.mode['id'],revision=1,key='key',mode_sha256=item['mode_sha256'],catalog_revision=4)
        result=self.call('modes.recovery.approval.approve',request);self.assertTrue(result['ok']);self.assertEqual(result['result']['approved_by'],'uid:501')
        self.assertEqual(self.call('modes.recovery.approval.approve',request)['result'],result['result'])
        self.assertEqual(self.preview()['result']['approval'],result['result'])
        revoked=self.call('modes.recovery.approval.revoke',dict(approval_id=result['result']['approval_id'],key='revoke'))
        self.assertTrue(revoked['ok']);self.assertEqual(revoked['result']['status'],'revoked');self.assertIsNone(self.preview()['result']['approval'])
    def test_viewer_operator_revoked_and_readonly_cannot_modify_approval(self):
        params=dict(mode_id=self.mode['id'],revision=1,key='key',mode_sha256='a'*64,catalog_revision=4)
        for role in ('viewer','operator'):
            self.assertFalse(self.call('modes.recovery.approval.approve',params,Principal('uid:501',role))['ok'])
        self.role='viewer';self.assertFalse(self.call('modes.recovery.approval.approve',params)['ok']);self.assertFalse(self.preview()['ok'])
        self.role='admin';self.service.read_only=True;self.assertFalse(self.call('modes.recovery.approval.approve',params)['ok'])
    def test_wrong_digest_and_client_supplied_identity_are_rejected(self):
        params=dict(mode_id=self.mode['id'],revision=1,key='key',mode_sha256='f'*64,catalog_revision=4)
        self.assertFalse(self.call('modes.recovery.approval.approve',params)['ok'])
        params['approved_by']='uid:attacker';self.assertFalse(self.call('modes.recovery.approval.approve',params)['ok'])

if __name__=='__main__':unittest.main()
