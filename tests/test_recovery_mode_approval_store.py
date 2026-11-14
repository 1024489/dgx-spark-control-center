"""可信服务端审批记录：独立批准、撤销与修订绑定。"""
import tempfile
import unittest
from pathlib import Path
from core.modes import ModeStore, ModeRecoveryApprovals, require_recovery_mode_approval
from test_recovery_mode_approval import mode


class RecoveryModeApprovalStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);path=Path(self.tmp.name)/'control.sqlite'
        self.modes=ModeStore(path)
        with self.modes.connect(write=True) as db:
            db.execute('CREATE TABLE registry_revisions(revision INTEGER PRIMARY KEY,payload TEXT NOT NULL)')
            db.execute('INSERT INTO registry_revisions VALUES (?,?)',(4,'{"revision":4}'))
        self.mode=self.modes.save({k:mode()[k] for k in ('name','description','scope','desired')},catalog_revision=4)
        self.store=ModeRecoveryApprovals(path);self.role='admin'
    def authority(self,actor):return dict(role=self.role,read_only=False)
    def approve(self,key='approval-key'):
        return self.store.approve('uid:501',key,self.mode['id'],1,self.authority)
    def test_approval_is_durable_and_distinct_from_mode_save(self):
        with self.assertRaises(ValueError):self.store.active(self.mode['id'],1)
        first=self.approve();self.assertEqual(self.approve(),first)
        reopened=ModeRecoveryApprovals(self.store.path);saved=reopened.active(self.mode['id'],1)
        self.assertEqual(saved,first);self.assertEqual(require_recovery_mode_approval(self.mode,latest_revision=1,archived=False,catalog_revision=4,approval=saved),first['mode_sha256'])
        with self.assertRaises(ValueError):self.modes.delete(self.mode['id'])
    def test_revoke_is_durable_and_reapproval_requires_new_record(self):
        first=self.approve();revoked=self.store.revoke('uid:501','revoke-key',first['approval_id'],self.authority)
        self.assertEqual(revoked['status'],'revoked');self.assertEqual(self.store.revoke('uid:501','revoke-key',first['approval_id'],self.authority),revoked)
        with self.assertRaises(ValueError):self.store.active(self.mode['id'],1)
        again=self.approve('new-key');self.assertNotEqual(first['approval_id'],again['approval_id'])
    def test_stale_revision_archive_and_revocation_of_authority_rejected(self):
        self.role='viewer'
        with self.assertRaises(ValueError):self.approve()
        self.role='admin';self.modes.save({k:mode(2)[k] for k in ('name','description','scope','desired')},self.mode['id'],expected_revision=1,catalog_revision=4)
        with self.assertRaises(ValueError):self.approve()
    def test_same_key_cannot_approve_another_mode(self):
        self.approve();other=self.modes.save({k:mode(2)[k] for k in ('name','description','scope','desired')},catalog_revision=4)
        with self.assertRaises(ValueError):self.store.approve('uid:501','approval-key',other['id'],1,self.authority)

if __name__=='__main__':unittest.main()
