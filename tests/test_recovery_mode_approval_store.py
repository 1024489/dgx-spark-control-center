"""可信服务端审批记录：独立批准、撤销与修订绑定。"""
import tempfile
import fcntl
import unittest
from pathlib import Path
from core.modes import ModeStore, ModeRecoveryApprovals, require_recovery_mode_approval, recovery_mode_fingerprint
from test_recovery_mode_approval import mode


class RecoveryModeApprovalStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);path=Path(self.tmp.name)/'control.sqlite'
        self.modes=ModeStore(path)
        with self.modes.connect(write=True) as db:
            db.execute('CREATE TABLE registry_revisions(revision INTEGER PRIMARY KEY,payload TEXT NOT NULL)')
            db.execute('INSERT INTO registry_revisions VALUES (?,?)',(4,'{"revision":4}'))
        self.mode=self.modes.save({k:mode()[k] for k in ('name','description','scope','desired')},catalog_revision=4)
        lock=(Path(self.tmp.name)/'daemon.lock');lock.touch(mode=0o600);self.daemon_lock=lock.open('r+');fcntl.flock(self.daemon_lock,fcntl.LOCK_EX|fcntl.LOCK_NB);self.addCleanup(self.daemon_lock.close)
        self.store=ModeRecoveryApprovals(path,daemon_lock=self.daemon_lock);self.role='admin'
    def authority(self,actor):return dict(role=self.role,read_only=False)
    def approve(self,key='approval-key',version=0):
        return self.store.approve('uid:501',key,self.mode['id'],1,self.authority,expected_sha256=recovery_mode_fingerprint(self.mode),expected_catalog_revision=4,expected_approval_version=version)
    def test_approval_is_durable_and_distinct_from_mode_save(self):
        with self.assertRaises(ValueError):self.store.active(self.mode['id'],1)
        first=self.approve();self.assertEqual(self.approve(),first)
        reopened=ModeRecoveryApprovals(self.store.path);saved=reopened.active(self.mode['id'],1)
        self.assertEqual(saved,first);self.assertEqual(require_recovery_mode_approval(self.mode,latest_revision=1,archived=False,catalog_revision=4,approval=saved),first['mode_sha256'])
        with self.assertRaises(ValueError):self.modes.delete(self.mode['id'])
    def test_revoke_is_durable_and_reapproval_requires_new_record(self):
        first=self.approve();revoked=self.store.revoke('uid:501','revoke-key',first['approval_id'],self.authority,expected_approval_version=1)
        self.assertEqual(revoked['status'],'revoked');self.assertEqual(self.store.revoke('uid:501','revoke-key',first['approval_id'],self.authority,expected_approval_version=1),revoked)
        with self.assertRaises(ValueError):self.store.active(self.mode['id'],1)
        again=self.approve('new-key',version=2);self.assertNotEqual(first['approval_id'],again['approval_id'])
    def test_stale_revision_archive_and_revocation_of_authority_rejected(self):
        self.role='viewer'
        with self.assertRaises(ValueError):self.approve()
        self.role='admin';self.modes.save({k:mode(2)[k] for k in ('name','description','scope','desired')},self.mode['id'],expected_revision=1,catalog_revision=4)
        with self.assertRaises(ValueError):self.approve()
    def test_same_key_cannot_approve_another_mode(self):
        self.approve();other=self.modes.save({k:mode(2)[k] for k in ('name','description','scope','desired')},catalog_revision=4)
        with self.assertRaises(ValueError):self.store.approve('uid:501','approval-key',other['id'],1,self.authority,expected_sha256=recovery_mode_fingerprint(other),expected_catalog_revision=4,expected_approval_version=0)


    def test_approval_requires_reviewed_mode_digest_and_catalog(self):
        from core.modes import recovery_mode_fingerprint
        digest=recovery_mode_fingerprint(self.mode)
        with self.assertRaises(ValueError):self.store.approve('uid:501','wrong',self.mode['id'],1,self.authority,expected_sha256='f'*64,expected_catalog_revision=4,expected_approval_version=0)
        with self.assertRaises(ValueError):self.store.approve('uid:501','wrong-catalog',self.mode['id'],1,self.authority,expected_sha256=digest,expected_catalog_revision=5,expected_approval_version=0)
        result=self.store.approve('uid:501','matching',self.mode['id'],1,self.authority,expected_sha256=digest,expected_catalog_revision=4,expected_approval_version=0)
        self.assertEqual(result['mode_sha256'],digest)

    def test_delayed_approval_cannot_undo_a_later_revoke(self):
        digest=recovery_mode_fingerprint(self.mode)
        b=self.store.approve('uid:501','b',self.mode['id'],1,self.authority,expected_sha256=digest,expected_catalog_revision=4,expected_approval_version=0)
        self.store.revoke('uid:501','revoke',b['approval_id'],self.authority,expected_approval_version=1)
        with self.assertRaises(ValueError):self.store.approve('uid:501','late-a',self.mode['id'],1,self.authority,expected_sha256=digest,expected_catalog_revision=4,expected_approval_version=0)
        with self.assertRaises(ValueError):self.store.active(self.mode['id'],1)

    def test_approval_format_rejects_older_coordinator_and_installer(self):
        import importlib.util
        import os
        import shutil
        import subprocess
        import test_install as install
        from controller.ingress_schema import version
        self.approve()
        with self.store.connect() as db:self.assertEqual(version(db),7)
        old=subprocess.run(['git','show','9f8779a:controller/ingress_schema.py'],check=True,capture_output=True,text=True).stdout
        with tempfile.TemporaryDirectory(prefix='approval-old-',dir='/private/tmp') as folder:
            root=Path(folder);module=root/'old_schema.py';module.write_text(old)
            spec=importlib.util.spec_from_file_location('controller.old_approval_schema',module);previous=importlib.util.module_from_spec(spec);spec.loader.exec_module(previous)
            with self.assertRaises(ValueError):previous.preflight(self.store.path)
            target=root/'.local/state/sparkmanager/control.sqlite';target.parent.mkdir(parents=True,mode=0o700);shutil.copyfile(self.store.path,target);os.chmod(target,0o600)
            with self.assertRaises(ValueError):install.installer.confirm_database_compatible(root,'0.57.0')
            old_installer=subprocess.run(['git','show','9f8779a:scripts/install_remote.py'],check=True,capture_output=True,text=True).stdout
            installer_file=root/'old_installer.py';installer_file.write_text(old_installer)
            installer_spec=importlib.util.spec_from_file_location('old_approval_installer',installer_file);old_module=importlib.util.module_from_spec(installer_spec);installer_spec.loader.exec_module(old_module)
            with self.assertRaises(ValueError):old_module.confirm_database_compatible(root,'0.57.0')
            install.installer.confirm_database_compatible(root,'0.58.0')

    def test_approval_history_disguised_as_old_format_is_rejected(self):
        import os
        import shutil
        import test_install as install
        from controller.ingress_schema import SENDING_MARKER,version
        self.approve()
        with self.store.connect(write=True,exclusive=True) as db:
            db.execute('DROP TABLE ingress_origin_schema');db.execute(SENDING_MARKER);db.execute('INSERT INTO ingress_origin_schema VALUES (1,6)')
            with self.assertRaises(ValueError):version(db)
        with tempfile.TemporaryDirectory(prefix='approval-disguise-',dir='/private/tmp') as folder:
            root=Path(folder);target=root/'.local/state/sparkmanager/control.sqlite';target.parent.mkdir(parents=True,mode=0o700);shutil.copyfile(self.store.path,target);os.chmod(target,0o600)
            with self.assertRaises(ValueError):install.installer.confirm_database_compatible(root,'0.58.0')

    def test_revocation_during_final_format_guard_cannot_create_approval(self):
        from unittest.mock import patch
        original=self.store.guard;calls=[]
        def guard(db):
            original(db);calls.append(True)
            if len(calls)==2:self.role='viewer'
        with patch.object(self.store,'guard',side_effect=guard):
            with self.assertRaises(ValueError):self.approve()
        with self.store.connect() as db:self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='mode_recovery_approvals'").fetchone())

    def test_format_upgrade_and_approval_are_atomic(self):
        from unittest.mock import patch
        from controller.ingress_schema import version
        original=self.store.guard
        def fail(db):
            original(db)
            raise RuntimeError('注入格式升级后故障')
        with patch.object(self.store,'guard',side_effect=fail):
            with self.assertRaises(RuntimeError):self.approve()
        with self.store.connect() as db:
            self.assertEqual(version(db),0)
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='mode_recovery_approvals'").fetchone())
    def test_missing_daemon_lock_cannot_create_approval_format(self):
        from controller.ingress_schema import version
        self.store.daemon_lock=None
        with self.assertRaises(ValueError):self.approve()
        with self.store.connect() as db:self.assertEqual(version(db),0)
    def test_future_maintenance_operations_preserve_approval_format(self):
        from controller.ingress_schema import version,require_successor_format,require_maintenance_format,require_completion_intent_format,require_completion_sending_format
        self.approve()
        with self.store.connect(write=True,exclusive=True) as db:
            for step in (require_successor_format,require_maintenance_format,require_completion_intent_format,require_completion_sending_format):
                step(db);self.assertEqual(version(db),7)
        self.assertEqual(self.store.active(self.mode['id'],1)['status'],'approved')

    def test_fence_rejects_unknown_late_approval_even_without_prior_change(self):
        fence=self.store.fence('uid:501','fence-key',self.mode['id'],1,self.authority,expected_approval_version=0)
        self.assertEqual(fence['approval_version'],1)
        self.assertEqual(self.store.fence('uid:501','fence-key',self.mode['id'],1,self.authority,expected_approval_version=0),fence)
        with self.assertRaises(ValueError):self.approve('late',version=0)
        current=self.approve('new',version=1);self.assertEqual(self.store.active(self.mode['id'],1),current)

    def test_concurrent_approvals_allow_only_one_active_record(self):
        from concurrent.futures import ThreadPoolExecutor
        def run(key):
            try:return self.approve(key)
            except ValueError:return None
        with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(run,('first','second')))
        self.assertEqual(sum(value is not None for value in results),1)
        self.assertEqual(self.store.active(self.mode['id'],1),next(value for value in results if value is not None))
    def test_permission_revoked_before_insert_rolls_back_schema(self):
        calls=[]
        def authority(actor):
            calls.append(actor)
            if len(calls)==2:self.role='viewer'
            return self.authority(actor)
        with self.assertRaises(ValueError):self.store.approve('uid:501','key',self.mode['id'],1,authority,expected_sha256=recovery_mode_fingerprint(self.mode),expected_catalog_revision=4,expected_approval_version=0)
        with self.modes.connect() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='mode_recovery_approvals'").fetchone())
            self.assertFalse(db.execute('SELECT 1 FROM mode_refs').fetchone())
    def test_new_mode_revision_or_catalog_change_invalidates_stored_approval(self):
        self.approve()
        with self.modes.connect(write=True) as db:db.execute('INSERT INTO registry_revisions VALUES (?,?)',(5,'{"revision":5}'))
        with self.assertRaises(ValueError):self.store.active(self.mode['id'],1)
    def test_active_can_be_checked_in_the_callers_transaction(self):
        first=self.approve()
        with self.store.connect(write=True,exclusive=True) as db:
            self.assertEqual(self.store.active_db(db,self.mode['id'],1),first)
        self.store.revoke('uid:501','revoke-key',first['approval_id'],self.authority,expected_approval_version=1)
        with self.store.connect(write=True,exclusive=True) as db:
            with self.assertRaises(ValueError):self.store.active_db(db,self.mode['id'],1)
    def test_original_approval_replay_is_historical_not_current_authority(self):
        first=self.approve();self.store.revoke('uid:501','revoke-key',first['approval_id'],self.authority,expected_approval_version=1)
        self.assertEqual(self.approve(),first)
        with self.assertRaises(ValueError):self.store.active(self.mode['id'],1)
    def test_database_backup_contains_approval_and_revocation_records(self):
        import sqlite3
        from controller.backups import table_summary
        first=self.approve();self.store.revoke('uid:501','revoke-key',first['approval_id'],self.authority,expected_approval_version=1)
        with self.store.connect() as source:
            expected=table_summary(source)
        copy=sqlite3.connect(':memory:')
        try:
            with self.store.connect() as source:source.backup(copy)
            self.assertEqual(table_summary(copy),expected)
            self.assertEqual(expected['mode_recovery_approvals']['rows'],1)
            self.assertEqual(expected['mode_recovery_approval_requests']['rows'],2)
        finally:copy.close()
    def test_revoke_key_cannot_be_reused_for_other_operation(self):
        first=self.approve();self.store.revoke('uid:501','revoke-key',first['approval_id'],self.authority,expected_approval_version=1)
        with self.assertRaises(ValueError):self.store.approve('uid:501','revoke-key',self.mode['id'],1,self.authority,expected_sha256=recovery_mode_fingerprint(self.mode),expected_catalog_revision=4,expected_approval_version=0)

if __name__=='__main__':unittest.main()
