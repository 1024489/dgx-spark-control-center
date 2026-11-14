"""收尾父任务屏障启用后，旧协调组件不能接管同一数据库。"""
import importlib.util
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from controller.ingress_schema import version,require_completion_sending_format,upgrade_locked
import test_maintenance_completion_intent as fixture
import test_install as installer


class CompletionParentFormatTests(unittest.TestCase):
    write=fixture.CompletionIntentTests.write
    description=fixture.CompletionIntentTests.description
    call=fixture.CompletionIntentTests.call
    receipt=fixture.CompletionIntentTests.receipt
    runner=fixture.CompletionIntentTests.runner
    authority=fixture.CompletionIntentTests.authority
    perform=fixture.CompletionIntentTests.perform
    both=fixture.CompletionIntentTests.both
    locks=fixture.CompletionIntentTests.locks
    observe=fixture.CompletionIntentTests.observe
    new_boot=fixture.CompletionIntentTests.new_boot
    save=fixture.CompletionIntentTests.save
    preview=fixture.CompletionIntentTests.preview
    permission=fixture.CompletionIntentTests.permission
    submit=fixture.CompletionIntentTests.submit
    def setUp(self):fixture.CompletionIntentTests.setUp(self);self.accepted=self.submit()
    def claim(self):
        from contextlib import nullcontext
        return self.service.maintenance_store.claim_completion_intent('uid:501','recovery-key',self.permission,lambda plan,node:dict(self.source),daemon_lock=self.daemon_lock,guard=nullcontext)
    def test_claim_atomically_marks_new_format_and_old_code_and_installer_reject(self):
        self.claim()
        with self.service.tasks.connect() as db:self.assertEqual(version(db),9)
        project=Path(__file__).resolve().parents[1]
        old=subprocess.run(['git','show','15b7c58:controller/ingress_schema.py'],cwd=project,check=True,capture_output=True,text=True).stdout
        with tempfile.TemporaryDirectory(prefix='parent-format-old-',dir='/private/tmp') as folder:
            root=Path(folder);module=root/'old_schema.py';module.write_text(old)
            spec=importlib.util.spec_from_file_location('controller.old_parent_schema',module);old_schema=importlib.util.module_from_spec(spec);spec.loader.exec_module(old_schema)
            with self.assertRaises(ValueError):old_schema.preflight(self.service.tasks.path)
            target=root/'.local/state/sparkmanager/control.sqlite';target.parent.mkdir(parents=True,mode=0o700);shutil.copyfile(self.service.tasks.path,target);os.chmod(target,0o600)
            before=target.read_bytes()
            with self.assertRaises(ValueError):installer.installer.confirm_database_compatible(root,'0.64.0')
            installer.installer.confirm_database_compatible(root,'0.65.0');self.assertEqual(target.read_bytes(),before)
        self.assertTrue(self.locks())
    def test_legacy_marker_with_sending_requires_new_component_and_locked_upgrade(self):
        from controller.ingress_schema import RECOVERY_FENCE_MARKER,preflight
        self.claim()
        with self.service.tasks.connect(write=True,exclusive=True) as db:
            db.execute('DROP TABLE ingress_origin_schema');db.execute(RECOVERY_FENCE_MARKER);db.execute('INSERT INTO ingress_origin_schema VALUES (1,8)')
        with self.assertRaises(ValueError):preflight(self.service.tasks.path)
        with tempfile.TemporaryDirectory(prefix='parent-marker-',dir='/private/tmp') as folder:
            root=Path(folder);target=root/'.local/state/sparkmanager/control.sqlite';target.parent.mkdir(parents=True,mode=0o700);shutil.copyfile(self.service.tasks.path,target);os.chmod(target,0o600)
            with self.assertRaises(ValueError):installer.installer.confirm_database_compatible(root,'0.64.0')
            installer.installer.confirm_database_compatible(root,'0.65.0')
        upgrade_locked(self.root,self.daemon_lock)
        with self.service.tasks.connect() as db:self.assertEqual(version(db),9)
        self.assertTrue(self.locks())

    def test_unknown_sending_status_is_rejected_and_keeps_parent_locked(self):
        from controller.ingress_schema import preflight
        self.claim()
        with self.service.tasks.connect(write=True) as db:db.execute("UPDATE maintenance_completion_intents SET status='unknown'")
        with self.assertRaises(ValueError):preflight(self.service.tasks.path)
        with self.assertRaises(ValueError):self.service.tasks.transition(self.task['id'],'verifying','未知状态不应解锁')
        with tempfile.TemporaryDirectory(prefix='parent-unknown-',dir='/private/tmp') as folder:
            root=Path(folder);target=root/'.local/state/sparkmanager/control.sqlite';target.parent.mkdir(parents=True,mode=0o700);shutil.copyfile(self.service.tasks.path,target);os.chmod(target,0o600)
            with self.assertRaises(ValueError):installer.installer.confirm_database_compatible(root,'0.65.0')
        self.assertTrue(self.locks())

    def test_failed_parent_format_upgrade_rolls_back_claim_and_schema(self):
        from controller import ingress_schema
        def fail(db):
            ingress_schema.require_completion_parent_fence_format(db)
            raise RuntimeError('模拟格式标记升级中断')
        with patch('controller.maintenance_tasks.require_completion_parent_fence_format',side_effect=fail):
            with self.assertRaises(RuntimeError):self.claim()
        with self.service.tasks.connect() as db:
            self.assertEqual(version(db),5);self.assertEqual(db.execute('SELECT status FROM maintenance_completion_intents').fetchone()[0],'accepted')
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE lower(name)='mode_recovery_approvals'").fetchone())
        self.assertTrue(self.locks())
    def test_failed_legacy_startup_upgrade_preserves_original_format_and_request(self):
        with self.service.tasks.connect(write=True,exclusive=True) as db:
            require_completion_sending_format(db);db.execute("UPDATE maintenance_completion_intents SET status='sending'")
            before=tuple(db.execute('SELECT id,request,status FROM maintenance_completion_intents').fetchone())
        with patch('controller.ingress_schema.PARENT_FENCE_MARKER','CREATE TABLE invalid_parent_marker(x)'):
            with self.assertRaises(sqlite3.OperationalError):upgrade_locked(self.root,self.daemon_lock)
        with self.service.tasks.connect() as db:
            self.assertEqual(version(db),6);self.assertEqual(tuple(db.execute('SELECT id,request,status FROM maintenance_completion_intents').fetchone()),before)
        self.assertTrue(self.locks())

    def test_startup_upgrades_existing_legacy_sending_without_changing_request(self):
        with self.service.tasks.connect(write=True,exclusive=True) as db:
            require_completion_sending_format(db);db.execute("UPDATE maintenance_completion_intents SET status='sending'")
            before=tuple(db.execute('SELECT id,request,status FROM maintenance_completion_intents').fetchone());self.assertEqual(version(db),6)
        upgrade_locked(self.root,self.daemon_lock)
        with self.service.tasks.connect() as db:
            self.assertEqual(version(db),9);self.assertEqual(tuple(db.execute('SELECT id,request,status FROM maintenance_completion_intents').fetchone()),before)
        self.assertTrue(self.locks())

    def test_separate_daemon_start_upgrades_before_constructing_service(self):
        with self.service.tasks.connect(write=True,exclusive=True) as db:
            require_completion_sending_format(db);db.execute("UPDATE maintenance_completion_intents SET status='sending'")
            prior=tuple(db.execute('SELECT id,request,status FROM maintenance_completion_intents').fetchone())
            lock_count=db.execute('SELECT count(*) FROM resource_locks WHERE task_id=?',(self.task['id'],)).fetchone()[0]
        project=Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(prefix='parent-daemon-',dir='/private/tmp') as folder:
            root=Path(folder);root.chmod(0o700);shutil.copyfile(self.service.tasks.path,root/'control.sqlite');os.chmod(root/'control.sqlite',0o600)
            code="""import sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from controller.daemon import ControllerServer
from controller.rpc import RPCService
r=Path(sys.argv[2])
s=ControllerServer(r,service_factory=lambda:RPCService(r))
s.server.server_close();s.lock.close()
"""
            result=subprocess.run([sys.executable,'-I','-B','-c',code,str(project),str(root)],capture_output=True,text=True,timeout=15)
            self.assertEqual(result.returncode,0,result.stderr)
            with sqlite3.connect(root/'control.sqlite') as db:
                self.assertEqual(version(db),9);self.assertEqual(tuple(db.execute('SELECT id,request,status FROM maintenance_completion_intents').fetchone()),prior)
                self.assertEqual(db.execute('SELECT count(*) FROM resource_locks WHERE task_id=?',(self.task['id'],)).fetchone()[0],lock_count)
                self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0],'ok');self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(),[])

    def test_legacy_sending_with_uppercase_format_marker_upgrades(self):
        with self.service.tasks.connect(write=True,exclusive=True) as db:
            require_completion_sending_format(db);db.execute("UPDATE maintenance_completion_intents SET status='sending'")
            db.execute('ALTER TABLE ingress_origin_schema RENAME TO schema_temp')
            db.execute('ALTER TABLE schema_temp RENAME TO INGRESS_ORIGIN_SCHEMA')
            self.assertEqual(version(db),6)
        upgrade_locked(self.root,self.daemon_lock)
        with self.service.tasks.connect() as db:self.assertEqual(version(db),9)
        self.assertTrue(self.locks())

if __name__=='__main__':unittest.main()
