"""受管归档容量、引用保护、精确预览及清理中断恢复。"""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from controller.rpc import RPCService, Principal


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
