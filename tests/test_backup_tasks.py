"""备份受理、后台执行、只读分片和原编号恢复。"""
import base64
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from controller.rpc import RPCService, Principal
from controller.daemon import ControllerServer, rpc_exchange


class BackupTaskTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='backup-tasks-',dir='/private/tmp');self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.service=RPCService(self.root);self.admin=Principal('uid:'+str(os.geteuid()),'admin')

    def call(self,method,params=None,principal=None):
        return self.service.handle(dict(version=1,id='backup-request',method=method,params=params or {}),principal or self.admin)

    def submit(self,action='create_backup',payload=None,key='create'):
        reply=self.call('tasks.submit',dict(key=key,action=action,payload=payload or {}));self.assertTrue(reply['ok'],reply);return reply['result']

    def execute(self,task,role='admin'):
        self.service.backup_jobs.run(task['id'],lambda actor:dict(role=role,read_only=self.service.read_only))
        return self.service.tasks.get(task['id'])

    def create(self,key='create'):
        task=self.submit(key=key);self.assertEqual(self.execute(task)['status'],'succeeded')
        reply=self.call('backups.get',{'backup_id':task['id']});self.assertTrue(reply['ok'],reply);return task,reply['result']

    def test_capabilities_and_admin_only_scope(self):
        caps=self.call('system.capabilities')['result'];self.assertTrue(caps.get('backups'));self.assertEqual(caps['backup_task_actions'],['create_backup','verify_backup'])
        for role in ['operator','viewer']:
            principal=Principal(role,role)
            self.assertEqual(self.call('tasks.submit',dict(key='deny',action='create_backup',payload={}),principal)['error']['code'],'forbidden')
            self.assertEqual(self.call('backups.list',principal=principal)['error']['code'],'forbidden')
        self.service.read_only=True
        self.assertEqual(self.call('system.capabilities')['result']['backup_task_actions'],[])
        self.assertFalse(self.call('tasks.submit',dict(key='readonly',action='create_backup',payload={}))['ok'])

    def test_create_replay_checkpoint_and_reopen_use_same_task(self):
        task,artifact=self.create();self.assertEqual(self.submit()['id'],task['id'])
        self.assertEqual(artifact['backup_id'],task['id']);self.assertFalse(artifact['credentials_included'])
        self.assertEqual(self.service.tasks.checkpoints(task['id'])['backup']['artifact'],artifact)
        self.service=RPCService(self.root)
        self.assertEqual(self.call('tasks.find',{'key':'create'})['result']['task']['id'],task['id'])
        self.assertEqual(self.call('backups.list')['result']['items'],[artifact])

    def test_verify_backup_is_a_separate_durable_task_and_offline_directory(self):
        task,artifact=self.create();payload=dict(backup_id=task['id'],sha256=artifact['sha256'])
        verify=self.submit('verify_backup',payload,'verify');self.assertEqual(self.execute(verify)['status'],'succeeded')
        result=self.service.tasks.checkpoints(verify['id'])['backup_verification']
        self.assertTrue(result['verified']);self.assertFalse(result['services_restored']);self.assertEqual(result['backup_id'],task['id'])
        target=self.root/'restore-checks'/verify['id'];self.assertTrue((target/'RESTORE_OFFLINE.json').exists())
        with self.assertRaises(ValueError):RPCService(target)
        self.assertEqual(self.submit('verify_backup',payload,'verify')['id'],verify['id'])

    def test_chunk_download_round_trip_is_bounded_and_audited(self):
        task,artifact=self.create();offset=0;chunks=[]
        while offset<artifact['bytes']:
            reply=self.call('backups.chunk',dict(backup_id=task['id'],sha256=artifact['sha256'],offset=offset,length=65536));self.assertTrue(reply['ok'],reply)
            chunk=reply['result'];data=base64.b64decode(chunk['data_base64'],validate=True)
            self.assertEqual(chunk['offset'],offset);self.assertEqual(chunk['chunk_sha256'],hashlib.sha256(data).hexdigest());chunks.append(data);offset+=len(data)
        self.assertEqual(hashlib.sha256(b''.join(chunks)).hexdigest(),artifact['sha256'])
        audit=self.call('backups.access')['result']['items'];self.assertEqual(len(audit),len(chunks));self.assertTrue(all(row['actor']==self.admin.identity for row in audit))
        self.assertFalse(self.call('backups.chunk',dict(backup_id=task['id'],sha256=artifact['sha256'],offset=0,length=65537))['ok'])

    def test_replaced_archive_and_wrong_digest_are_not_downloaded(self):
        task,artifact=self.create();p=self.root/'backups'/(task['id']+'.sparkbackup')
        data=p.read_bytes();p.write_bytes(b'X'+data[1:])
        reply=self.call('backups.chunk',dict(backup_id=task['id'],sha256=artifact['sha256'],offset=0,length=100));self.assertFalse(reply['ok']);self.assertNotIn('result',reply)
        self.assertFalse(self.call('tasks.submit',dict(key='wrong',action='verify_backup',payload=dict(backup_id=task['id'],sha256='0'*64)))['ok'])

    def test_cancel_and_withdrawal_prevent_new_backup_files(self):
        task=self.submit();self.service.tasks.request_cancel(task['id']);self.assertEqual(self.execute(task)['status'],'cancelled')
        request=dict(key='withdraw',action='create_backup',payload={})
        self.assertTrue(self.call('tasks.withdraw',request)['result']['withdrawn']);self.assertFalse(self.call('tasks.submit',request)['ok'])
        self.assertFalse((self.root/'backups').exists())

    def test_role_revoked_before_execution_fails_without_backup(self):
        task=self.submit();self.assertEqual(self.execute(task,role='viewer')['status'],'failed');self.assertFalse((self.root/'backups').exists())

    def test_access_audit_failure_does_not_return_bytes(self):
        task,artifact=self.create()
        with patch.object(self.service.backup_store,'record_access',side_effect=OSError('审计不可写')):
            reply=self.call('backups.chunk',dict(backup_id=task['id'],sha256=artifact['sha256'],offset=0,length=100))
        self.assertFalse(reply['ok']);self.assertNotIn('result',reply)

    def test_real_socket_runs_backup_after_client_disconnect(self):
        self.service=RPCService(self.root);server=ControllerServer(self.root,self.service,roles={os.geteuid():'admin'})
        thread=threading.Thread(target=server.serve_forever);thread.start()
        try:
            reply=rpc_exchange(server.path,dict(version=1,id='socket-backup',method='tasks.submit',params=dict(key='socket',action='create_backup',payload={})));self.assertTrue(reply['ok'],reply)
            task_id=reply['result']['id'];deadline=time.monotonic()+10
            while self.service.tasks.get(task_id)['status']=='queued' or self.service.tasks.get(task_id)['status'] in ('checking','running','verifying'):
                if time.monotonic()>deadline:self.fail('后台备份未结束')
                time.sleep(.02)
            self.assertEqual(self.service.tasks.get(task_id)['status'],'succeeded')
            result=rpc_exchange(server.path,dict(version=1,id='read',method='backups.get',params=dict(backup_id=task_id)));self.assertTrue(result['ok'],result)
        finally:server.shutdown();thread.join(timeout=5)
