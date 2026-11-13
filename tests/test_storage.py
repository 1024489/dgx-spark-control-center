"""受管归档容量、引用保护、精确预览及清理中断恢复。"""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import threading
from concurrent.futures import ThreadPoolExecutor
import unittest
from unittest.mock import patch

from controller.rpc import RPCService, Principal
from controller.daemon import ControllerServer
from controller.storage import ArchiveDirectory


class SimulatedCrash(BaseException):
    """模拟进程在文件副作用后退出，跳过当前进程收尾。"""


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='storage-',dir='/private/tmp');self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.service=RPCService(self.root);self.admin=Principal('uid:'+str(os.geteuid()),'admin')

    def call(self,method,params=None,principal=None):return self.service.handle(dict(version=1,id='storage',method=method,params=params or {}),principal or self.admin)
    def good(self,method,params=None):
        r=self.call(method,params);self.assertTrue(r['ok'],r);return r['result']
    def backup(self,key):
        task=self.good('tasks.submit',dict(key=key,action='create_backup',payload={}))
        self.service.backup_jobs.run(task['id'],lambda _:dict(role='admin',read_only=False));return self.good('backups.get',dict(backup_id=task['id']))
    def preview(self,artifact):return self.good('storage.cleanup.preview',dict(backup_id=artifact['backup_id'],sha256=artifact['sha256']))
    def submit(self,plan,key='cleanup'):
        payload={k:plan[k] for k in ['backup_id','sha256','plan_sha256','checked_at']}
        return self.good('tasks.submit',dict(key=key,action='cleanup_backup',payload=payload))
    def execute(self,task,role='admin'):
        self.service.storage_jobs.run(task['id'],lambda _:dict(role=role,read_only=self.service.read_only));return self.service.tasks.get(task['id'])

    def test_capabilities_scope_and_capacity_do_not_claim_unmanaged_nodes(self):
        caps=self.good('system.capabilities');self.assertTrue(caps.get('storage'));self.assertEqual(caps['storage_task_actions'],['cleanup_backup'])
        summary=self.good('storage.summary');self.assertEqual(summary['scope'],'controller_managed_backups');self.assertIn('model_weights',summary['uncovered'])
        self.assertGreater(summary['filesystem']['free_bytes'],0)
        self.assertEqual(self.call('storage.summary',principal=Principal('viewer','viewer'))['error']['code'],'forbidden')

    def test_latest_backup_protected_and_old_backup_purged_with_audit(self):
        old=self.backup('old');latest=self.backup('latest')
        self.assertFalse(self.preview(latest)['eligible']);plan=self.preview(old);self.assertTrue(plan['eligible'],plan)
        task=self.submit(plan);self.assertEqual(self.execute(task)['status'],'succeeded')
        self.assertFalse((self.root/'backups'/(old['backup_id']+'.sparkbackup')).exists())
        self.assertTrue((self.root/'backups'/(latest['backup_id']+'.sparkbackup')).exists())
        self.assertFalse(self.call('backups.get',dict(backup_id=old['backup_id']))['ok'])
        result=self.service.tasks.checkpoints(task['id'])['storage_cleanup'];self.assertEqual(result['removed_bytes'],old['bytes'])
        self.assertEqual(result['backup_id'],old['backup_id']);self.assertFalse(result['device_operations'])
        again=self.submit(plan);self.assertEqual(again['id'],task['id'])
        items=self.good('storage.list')['items'];self.assertEqual(next(x['state'] for x in items if x['backup_id']==old['backup_id']),'removed')
        self.assertEqual(self.good('backups.list')['items'],[latest])

    def test_active_verification_and_recent_download_block_cleanup(self):
        old=self.backup('old');self.backup('latest')
        check=self.good('tasks.submit',dict(key='verify',action='verify_backup',payload=dict(backup_id=old['backup_id'],sha256=old['sha256'])))
        self.assertFalse(self.preview(old)['eligible']);self.service.tasks.request_cancel(check['id'])
        self.good('backups.chunk',dict(backup_id=old['backup_id'],sha256=old['sha256'],offset=0,length=100))
        self.assertFalse(self.preview(old)['eligible'])
        with self.service.tasks.connect(write=True) as db:db.execute('UPDATE backup_access SET at=at-121')
        self.assertTrue(self.preview(old)['eligible'])

    def test_cancel_readonly_role_revocation_and_expired_preview_leave_file(self):
        old=self.backup('old');self.backup('latest');plan=self.preview(old)
        task=self.submit(plan,'cancel');self.service.tasks.request_cancel(task['id']);self.execute(task)
        self.assertEqual(self.service.tasks.get(task['id'])['status'],'cancelled')
        task=self.submit(plan,'revoked');self.execute(task,role='viewer');self.assertEqual(self.service.tasks.get(task['id'])['status'],'failed')
        self.service.read_only=True
        self.assertEqual(self.call('tasks.submit',dict(key='readonly',action='cleanup_backup',payload={k:plan[k] for k in ['backup_id','sha256','plan_sha256','checked_at']}))['error']['code'],'forbidden')
        self.service.read_only=False;plan['checked_at']-=121
        self.assertFalse(self.call('tasks.submit',dict(key='expired',action='cleanup_backup',payload={k:plan[k] for k in ['backup_id','sha256','plan_sha256','checked_at']}))['ok'])
        self.assertTrue((self.root/'backups'/(old['backup_id']+'.sparkbackup')).exists())

    def test_modified_file_and_new_reference_after_preview_are_rejected(self):
        old=self.backup('old');self.backup('latest');plan=self.preview(old)
        task=self.submit(plan);self.good('tasks.submit',dict(key='later-verify',action='verify_backup',payload=dict(backup_id=old['backup_id'],sha256=old['sha256'])))
        self.execute(task);self.assertEqual(self.service.tasks.get(task['id'])['status'],'failed')
        path=self.root/'backups'/(old['backup_id']+'.sparkbackup');raw=path.read_bytes();path.write_bytes(b'X'+raw[1:])
        self.assertFalse(self.preview(old)['eligible']);self.assertTrue(path.exists())

    def test_unregistered_files_links_and_history_remain_untouched(self):
        old=self.backup('old');self.backup('latest');unknown=self.root/'backups/unknown';unknown.write_text('keep')
        original=self.root/'backups'/(old['backup_id']+'.sparkbackup');original.unlink();sentinel=self.root/'sentinel';sentinel.write_text('external');original.symlink_to(sentinel)
        self.assertFalse(self.preview(old)['eligible']);self.assertEqual(sentinel.read_text(),'external');self.assertEqual(unknown.read_text(),'keep')
        self.assertEqual(self.service.tasks.get(old['backup_id'])['status'],'succeeded')

    def wait_status(self,task_id,status):
        deadline=time.monotonic()+4
        while self.service.tasks.get(task_id)['status']!=status and time.monotonic()<deadline:time.sleep(.02)
        self.assertEqual(self.service.tasks.get(task_id)['status'],status)

    def test_worker_executes_cleanup_and_retries_only_unrecorded_result(self):
        old=self.backup('old');self.backup('latest');task=self.submit(self.preview(old))
        store=self.service.storage_store;finish=store.finish;failures=[];unlinks=[];unlink=os.unlink
        def finish_once(task_id,recovered=False):
            if not failures:failures.append(task_id);raise sqlite3.OperationalError('终态暂未落库')
            return finish(task_id,recovered)
        def observe_unlink(path,*args,**kwargs):
            if str(path).startswith('.retiring-'):unlinks.append(str(path))
            return unlink(path,*args,**kwargs)
        server=ControllerServer(self.root,self.service);thread=threading.Thread(target=server.serve_forever)
        try:
            with patch.object(store,'finish',side_effect=finish_once),patch('controller.storage.os.unlink',side_effect=observe_unlink):
                thread.start();self.wait_status(task['id'],'succeeded')
            self.assertEqual(len(unlinks),1);self.assertEqual(failures,[task['id']])
            self.assertTrue(store.checkpoints(task['id'])['storage_cleanup']['reconciled'])
        finally:server.shutdown();thread.join(timeout=5)

    def test_restart_after_unlink_records_result_without_another_delete(self):
        old=self.backup('old');self.backup('latest');task=self.submit(self.preview(old))
        with patch.object(self.service.storage_store,'finish',side_effect=SimulatedCrash):
            with self.assertRaises(SimulatedCrash):self.execute(task)
        self.assertEqual(self.service.tasks.get(task['id'])['status'],'running')
        self.service=RPCService(self.root)
        server=ControllerServer(self.root,self.service)
        try:
            self.assertEqual(self.service.tasks.get(task['id'])['status'],'succeeded')
            self.assertTrue(self.service.tasks.checkpoints(task['id'])['storage_cleanup']['reconciled'])
            with self.service.tasks.connect() as db:self.assertEqual(db.execute('SELECT * FROM resource_locks').fetchall(),[])
        finally:server.server.server_close();server.path.unlink();server.lock.close()

    def test_restart_after_quarantine_restores_original_without_deleting(self):
        old=self.backup('old');self.backup('latest');task=self.submit(self.preview(old))
        with patch.object(ArchiveDirectory,'sync',side_effect=SimulatedCrash):
            with self.assertRaises(SimulatedCrash):self.execute(task)
        self.assertFalse((self.root/'backups'/(old['backup_id']+'.sparkbackup')).exists())
        self.service=RPCService(self.root);server=ControllerServer(self.root,self.service)
        try:
            self.assertEqual(self.service.tasks.get(task['id'])['status'],'failed')
            self.assertEqual(self.good('backups.get',dict(backup_id=old['backup_id'])),old)
            self.assertTrue(self.preview(old)['eligible'])
            self.assertFalse((self.root/'backups'/('.retiring-'+task['id']+'.sparkbackup')).exists())
        finally:server.server.server_close();server.path.unlink();server.lock.close()

    def test_retained_backup_changed_at_last_authorization_prevents_delete(self):
        old=self.backup('old');retained=self.backup('latest');task=self.submit(self.preview(old));calls=[]
        def authority(_):
            calls.append(1)
            if len(calls)==4:
                path=self.root/'backups'/(retained['backup_id']+'.sparkbackup');data=path.read_bytes();path.write_bytes(b'X'+data[1:])
            return dict(role='admin',read_only=False)
        self.service.storage_jobs.run(task['id'],authority)
        self.assertEqual(self.service.tasks.get(task['id'])['status'],'failed')
        path=self.root/'backups'/(old['backup_id']+'.sparkbackup');self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(),old['sha256'])

    def test_unexpected_lock_after_intent_keeps_objects_and_requires_attention(self):
        old=self.backup('old');self.backup('latest');task=self.submit(self.preview(old));store=self.service.storage_store;prepare=store.prepare
        def extra_lock(*args):
            result=prepare(*args)
            with store.connect(write=True) as db:db.execute('INSERT INTO resource_locks VALUES (?,?)',('node:unknown',task['id']))
            return result
        with patch.object(store,'prepare',side_effect=extra_lock):self.execute(task)
        self.assertEqual(self.service.tasks.get(task['id'])['status'],'needs_attention')
        self.assertTrue((self.root/'backups'/(old['backup_id']+'.sparkbackup')).exists())
        with self.service.tasks.connect() as db:self.assertEqual(db.execute('SELECT count(*) FROM resource_locks').fetchone()[0],2)

    def test_download_audit_holds_shared_lock_until_cleanup_rechecks_reference(self):
        old=self.backup('old');self.backup('latest');task=self.submit(self.preview(old))
        entered=threading.Event();release=threading.Event();record=self.service.backup_store.record_access
        def held_audit(*args):
            entered.set()
            if not release.wait(4):raise RuntimeError('测试下载审计等待超时')
            return record(*args)
        with patch.object(self.service.backup_store,'record_access',side_effect=held_audit),ThreadPoolExecutor(max_workers=2) as pool:
            download=pool.submit(self.good,'backups.chunk',dict(backup_id=old['backup_id'],sha256=old['sha256'],offset=0,length=100))
            try:
                self.assertTrue(entered.wait(2));cleanup=pool.submit(self.execute,task)
                self.assertTrue((self.root/'backups'/(old['backup_id']+'.sparkbackup')).exists())
            finally:release.set()
            self.assertEqual(download.result(timeout=5)['bytes'],100);self.assertEqual(cleanup.result(timeout=5)['status'],'failed')
        self.assertTrue((self.root/'backups'/(old['backup_id']+'.sparkbackup')).exists())

    def test_role_revoked_while_intent_commit_is_blocked_prevents_rename(self):
        old=self.backup('old');self.backup('latest');task=self.submit(self.preview(old));store=self.service.storage_store;prepare=store.prepare
        reader=sqlite3.connect(self.root/'control.sqlite',isolation_level=None,check_same_thread=False)
        admitted=threading.Event();roles={'role':'admin'};active=[]
        def blocked_prepare(*args):
            reader.execute('BEGIN');reader.execute('SELECT count(*) FROM sqlite_master').fetchone();active.append(True)
            return prepare(*args)
        def authority(_):
            if active:admitted.set()
            return dict(role=roles['role'],read_only=False)
        try:
            with patch.object(store,'prepare',side_effect=blocked_prepare),ThreadPoolExecutor(max_workers=1) as pool:
                future=pool.submit(self.service.storage_jobs.run,task['id'],authority)
                try:self.assertTrue(admitted.wait(2));roles['role']='viewer'
                finally:reader.execute('ROLLBACK')
                future.result(timeout=5)
            self.assertEqual(self.service.tasks.get(task['id'])['status'],'failed')
            self.assertTrue((self.root/'backups'/(old['backup_id']+'.sparkbackup')).exists())
        finally:reader.close()

    def test_new_verification_rejected_by_transaction_after_intent(self):
        old=self.backup('old');self.backup('latest');task=self.submit(self.preview(old));prepare=self.service.storage_store.prepare;rejections=[]
        def check_reference(*args):
            result=prepare(*args)
            with self.assertRaises(ValueError):self.service.tasks.submit(self.admin.identity,'late-verification','verify_backup',dict(backup_id=old['backup_id'],sha256=old['sha256']))
            rejections.append(True);return result
        with patch.object(self.service.storage_store,'prepare',side_effect=check_reference):self.assertEqual(self.execute(task)['status'],'succeeded')
        self.assertEqual(rejections,[True])

    def test_changed_quarantine_is_kept_with_lock_for_attention(self):
        old=self.backup('old');self.backup('latest');task=self.submit(self.preview(old));calls=[]
        def authority(_):
            calls.append(1)
            if len(calls)==4:
                path=self.root/'backups'/('.retiring-'+task['id']+'.sparkbackup');data=path.read_bytes();path.write_bytes(b'X'+data[1:])
            return dict(role='admin',read_only=False)
        self.service.storage_jobs.run(task['id'],authority)
        self.assertEqual(self.service.tasks.get(task['id'])['status'],'needs_attention')
        self.assertTrue((self.root/'backups'/('.retiring-'+task['id']+'.sparkbackup')).exists())
        with self.service.tasks.connect() as db:self.assertEqual(db.execute('SELECT count(*) FROM resource_locks').fetchone()[0],1)

    def test_cancellation_during_checking_has_no_intent_or_file_effect(self):
        old=self.backup('old');self.backup('latest');task=self.submit(self.preview(old));prepare=self.service.storage_store.prepare
        def cancel_first(*args):self.service.tasks.request_cancel(task['id']);return prepare(*args)
        with patch.object(self.service.storage_store,'prepare',side_effect=cancel_first):self.assertEqual(self.execute(task)['status'],'cancelled')
        self.assertIsNone(self.service.storage_store.intent(task['id']))
        self.assertTrue((self.root/'backups'/(old['backup_id']+'.sparkbackup')).exists())

    def test_result_and_preview_reject_operator_and_viewer(self):
        old=self.backup('old');self.backup('latest');task=self.submit(self.preview(old));self.execute(task)
        for role in ['operator','viewer']:
            principal=Principal(role,role)
            for method,params in [('tasks.result',dict(task_id=task['id'])),('storage.list',{}),('storage.cleanup.preview',dict(backup_id=old['backup_id'],sha256=old['sha256']))]:
                self.assertEqual(self.call(method,params,principal)['error']['code'],'forbidden')
