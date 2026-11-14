"""收尾发送资格必须先原子持久化，且不触发设备动作。"""
import copy
from contextlib import nullcontext
import unittest
import test_maintenance_completion_intent as fixture
from controller.ingress_schema import version


class CompletionClaimTests(unittest.TestCase):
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

    def setUp(self):
        fixture.CompletionIntentTests.setUp(self)
        self.accepted=self.submit()

    def claim(self, source=None):
        return self.service.maintenance_store.claim_completion_intent('uid:501','recovery-key',self.permission,source or (lambda plan,node:copy.deepcopy(self.source)),daemon_lock=self.daemon_lock,guard=nullcontext)

    def test_claim_persists_before_any_effect_and_cannot_be_reclaimed(self):
        locks=self.locks();effects=list(self.power_effects)
        result=self.claim()
        self.assertEqual(result['status'],'sending')
        self.assertEqual(result['request'],self.accepted['request'])
        self.assertEqual(self.locks(),locks)
        self.assertEqual(self.power_effects,effects)
        with self.service.tasks.connect() as db:self.assertEqual(version(db),6)
        with self.assertRaises(ValueError):self.claim()

    def test_after_claim_runs_after_commit_while_source_guard_is_held(self):
        import sqlite3
        from contextlib import contextmanager
        active=[];seen=[]
        @contextmanager
        def guard():
            active.append(True)
            try:yield lambda:None
            finally:active.pop()
        def after_claim(result,plan,original,preview,authorize):
            self.assertTrue(active);authorize()
            with sqlite3.connect(self.service.tasks.path,timeout=.2) as db:
                db.execute('BEGIN IMMEDIATE');seen.append(db.execute('SELECT status FROM maintenance_completion_intents').fetchone()[0]);db.rollback()
            self.assertEqual(result['request']['params']['action_id'],original['action_id'])
            self.assertEqual(plan['plan_sha256'],preview['original_plan_sha256'])
            return '模拟已发送'
        value=self.service.maintenance_store.claim_completion_intent('uid:501','recovery-key',self.permission,lambda plan,node:copy.deepcopy(self.source),daemon_lock=self.daemon_lock,guard=guard,after_claim=after_claim)
        self.assertEqual(value,'模拟已发送');self.assertEqual(seen,['sending']);self.assertFalse(active);self.assertTrue(self.locks())
    def test_after_claim_failure_keeps_sending_and_never_reclaims(self):
        def fail(*args):raise OSError('模拟回执丢失')
        with self.assertRaises(OSError):self.service.maintenance_store.claim_completion_intent('uid:501','recovery-key',self.permission,lambda plan,node:copy.deepcopy(self.source),daemon_lock=self.daemon_lock,guard=nullcontext,after_claim=fail)
        with self.service.tasks.connect() as db:self.assertEqual(db.execute('SELECT status FROM maintenance_completion_intents').fetchone()[0],'sending')
        with self.assertRaises(ValueError):self.claim()
        self.assertTrue(self.locks())
    def test_after_claim_last_authorization_rechecks_source_and_role(self):
        calls=[]
        def callback(result,plan,original,preview,authorize):
            calls.append(True);self.enabled=False;authorize()
        with self.assertRaises(ValueError):self.service.maintenance_store.claim_completion_intent('uid:501','recovery-key',self.permission,lambda plan,node:copy.deepcopy(self.source),daemon_lock=self.daemon_lock,guard=nullcontext,after_claim=callback)
        self.assertEqual(calls,[True])
        with self.service.tasks.connect() as db:self.assertEqual(db.execute('SELECT status FROM maintenance_completion_intents').fetchone()[0],'sending')

    def test_claim_without_control_source_guard_cannot_enter_sending(self):
        with self.assertRaises(ValueError):
            self.service.maintenance_store.claim_completion_intent('uid:501','recovery-key',self.permission,lambda plan,node:copy.deepcopy(self.source),daemon_lock=self.daemon_lock)
        with self.service.tasks.connect() as db:
            self.assertEqual(db.execute('SELECT status FROM maintenance_completion_intents').fetchone()[0],'accepted')
            self.assertEqual(version(db),5)

    def test_claim_guard_failure_rolls_back_sending_and_schema(self):
        from contextlib import contextmanager
        checks=[]
        @contextmanager
        def broken_guard():
            def check():
                checks.append(True)
                if len(checks)==2:raise ValueError('模拟控制配置锁被替换')
            yield check
        with self.assertRaises(ValueError):
            self.service.maintenance_store.claim_completion_intent('uid:501','recovery-key',self.permission,lambda plan,node:copy.deepcopy(self.source),daemon_lock=self.daemon_lock,guard=broken_guard)
        with self.service.tasks.connect() as db:
            self.assertEqual(db.execute('SELECT status FROM maintenance_completion_intents').fetchone()[0],'accepted')
            self.assertEqual(version(db),5)
        self.assertEqual(len(checks),2)

    def test_claim_commits_before_releasing_source_guard(self):
        from contextlib import contextmanager
        seen=[]
        @contextmanager
        def guard():
            yield lambda:None
            with self.service.tasks.connect() as db:
                seen.append(db.execute('SELECT status FROM maintenance_completion_intents').fetchone()[0])
        result=self.service.maintenance_store.claim_completion_intent('uid:501','recovery-key',self.permission,lambda plan,node:copy.deepcopy(self.source),daemon_lock=self.daemon_lock,guard=guard)
        self.assertEqual(result['status'],'sending');self.assertEqual(seen,['sending'])

    def test_real_guard_blocks_control_and_reader_writers_during_claim(self):
        import fcntl,os,threading
        from controller.daemon import ControllerServer
        self.daemon_lock.close();server=ControllerServer(self.root,self.service);started=threading.Event();proceed=threading.Event();results=[]
        def source(plan,node):
            started.set()
            if not proceed.wait(3):raise ValueError('隔离线程未继续')
            return copy.deepcopy(self.source)
        def claim():
            try:results.append(self.service.maintenance_store.claim_completion_intent('uid:501','recovery-key',self.permission,source,daemon_lock=server.lock,guard=server.recovery_control_guard))
            except Exception as error:results.append(error)
        thread=threading.Thread(target=claim)
        try:
            thread.start();self.assertTrue(started.wait(3))
            for name in ('control-setup.lock','reader-setup.lock'):
                fd=os.open(self.root/name,os.O_RDWR|os.O_NOFOLLOW)
                try:
                    with self.assertRaises(BlockingIOError):fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                finally:os.close(fd)
            proceed.set();thread.join(5);self.assertFalse(thread.is_alive());self.assertEqual(results[0]['status'],'sending')
        finally:
            proceed.set();thread.join(5);server.server.server_close();server.lock.close()

    def test_revoked_or_expired_authorization_preserves_accepted(self):
        self.enabled=False
        with self.assertRaises(ValueError):self.claim()
        self.enabled=True;self.now+=31
        with self.assertRaises(ValueError):self.claim()
        with self.service.tasks.connect() as db:
            self.assertEqual(version(db),5)
            self.assertEqual(db.execute('SELECT status FROM maintenance_completion_intents').fetchone()[0],'accepted')

    def test_source_change_and_missing_parent_lock_are_rejected(self):
        self.source['transport_pin']='f'*64
        with self.assertRaises(ValueError):self.claim()
        self.source['transport_pin']=self.value['transport_pin']
        with self.service.tasks.connect(write=True) as db:db.execute('DELETE FROM resource_locks WHERE task_id=? AND resource=?',(self.task['id'],self.plan['impact']['required_locks'][0]))
        with self.assertRaises(ValueError):self.claim()
        with self.service.tasks.connect() as db:self.assertEqual(version(db),5)


    def test_old_component_and_installer_reject_sending_format(self):
        import importlib.util
        import os
        from pathlib import Path
        import shutil
        import subprocess
        import tempfile
        import test_install as install
        self.claim();project=Path(__file__).resolve().parents[1]
        old=subprocess.run(['git','show','0625212:controller/ingress_schema.py'],cwd=project,check=True,capture_output=True,text=True).stdout
        with tempfile.TemporaryDirectory(prefix='completion-sending-old-',dir='/private/tmp') as folder:
            root=Path(folder);module=root/'old_schema.py';module.write_text(old)
            spec=importlib.util.spec_from_file_location('controller.old_sending_schema',module);old_schema=importlib.util.module_from_spec(spec);spec.loader.exec_module(old_schema)
            before=self.service.tasks.path.read_bytes()
            with self.assertRaises(ValueError):old_schema.preflight(self.service.tasks.path)
            self.assertEqual(self.service.tasks.path.read_bytes(),before)
            target=root/'.local/state/sparkmanager/control.sqlite';target.parent.mkdir(parents=True,mode=0o700);shutil.copyfile(self.service.tasks.path,target);os.chmod(target,0o600);before=target.read_bytes()
            with self.assertRaises(ValueError):install.installer.confirm_database_compatible(root,'0.55.0')
            install.installer.confirm_database_compatible(root,'0.56.0');self.assertEqual(target.read_bytes(),before)

    def test_sending_row_disguised_as_old_format_is_rejected(self):
        from controller.ingress_schema import COMPLETION_MARKER, RECOVERY_INTENT_MARKER
        self.claim()
        with self.service.tasks.connect(write=True,exclusive=True) as db:
            db.execute('DROP TABLE ingress_origin_schema');db.execute(COMPLETION_MARKER);db.execute('INSERT INTO ingress_origin_schema VALUES (1,5)')
            db.execute('DROP TABLE maintenance_recovery_schema');db.execute(RECOVERY_INTENT_MARKER);db.execute('INSERT INTO maintenance_recovery_schema VALUES (1,2)')
            with self.assertRaises(ValueError):version(db)

    def test_failed_upgrade_rolls_back_marker_and_status(self):
        from unittest.mock import patch
        from controller.ingress_schema import require_completion_sending_format
        def fail(db):
            require_completion_sending_format(db)
            raise RuntimeError('注入升级故障')
        with patch('controller.maintenance_tasks.require_completion_sending_format',side_effect=fail):
            with self.assertRaises(RuntimeError):self.claim()
        with self.service.tasks.connect() as db:
            self.assertEqual(version(db),5)
            self.assertEqual(db.execute('SELECT status FROM maintenance_completion_intents').fetchone()[0],'accepted')

    def test_concurrent_claims_return_only_one_request(self):
        from concurrent.futures import ThreadPoolExecutor
        def run():
            try:return self.claim()
            except ValueError:return None
        with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(lambda _:run(),range(2)))
        claimed=[result for result in results if result is not None]
        self.assertEqual(len(claimed),1)
        self.assertEqual(claimed[0]['request'],self.accepted['request'])
        self.assertTrue(self.locks())

    def test_reopened_store_cannot_claim_sending_again(self):
        from controller.maintenance_tasks import MaintenanceStore
        self.claim()
        reopened=MaintenanceStore(self.service.tasks.path)
        with self.assertRaises(ValueError):
            reopened.claim_completion_intent('uid:501','recovery-key',self.permission,lambda plan,node:copy.deepcopy(self.source),daemon_lock=self.daemon_lock,guard=nullcontext)

    def test_revocation_during_source_check_rolls_back_format_upgrade(self):
        def source(plan,node):
            self.enabled=False
            return copy.deepcopy(self.source)
        with self.assertRaises(ValueError):self.claim(source)
        with self.service.tasks.connect() as db:
            self.assertEqual(version(db),5)
            self.assertEqual(db.execute('SELECT status FROM maintenance_completion_intents').fetchone()[0],'accepted')



if __name__=='__main__':unittest.main()
