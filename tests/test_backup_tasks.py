"""备份受理、后台执行、只读分片和原编号恢复。"""
import base64
import hashlib
import json
import os
from pathlib import Path
import tempfile
import sqlite3
import sys
import threading
import time
import unittest
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor

from controller.rpc import RPCService, Principal
from controller.daemon import ControllerServer, rpc_exchange


class BackupTaskTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='backup-tasks-',dir='/private/tmp' if sys.platform=='darwin' else '/tmp');self.addCleanup(self.tmp.cleanup)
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

    def test_completed_archive_before_ledger_commit_replays_original_archive(self):
        task=self.submit();store=self.service.backup_store;store.claim(task['id'],['controller:backups']);store.start(task['id'],lambda _:dict(role='admin',read_only=False))
        original=self.service.backup_jobs.engine.create(task['id'])
        self.service=RPCService(self.root);self.service.tasks.reconcile_interrupted();self.service.backup_store.reconcile()
        self.assertEqual(self.execute(task)['status'],'succeeded')
        self.assertEqual(self.call('backups.get',dict(backup_id=task['id']))['result']['sha256'],original['sha256'])

    def test_completed_restore_before_result_commit_can_be_reverified(self):
        task,artifact=self.create();verify=self.submit('verify_backup',dict(backup_id=task['id'],sha256=artifact['sha256']),'verify')
        store=self.service.backup_store;store.claim(verify['id'],['controller:backups']);store.start(verify['id'],lambda _:dict(role='admin',read_only=False))
        parent=self.root/'restore-checks';parent.mkdir(mode=0o700)
        self.service.backup_jobs.engine.restore(task['id'],artifact['sha256'],parent/verify['id'])
        self.service=RPCService(self.root);self.service.tasks.reconcile_interrupted();self.service.backup_store.reconcile()
        self.assertEqual(self.execute(verify)['status'],'succeeded')
        self.assertEqual(len(list(parent.iterdir())),1)

    def test_cancel_accepted_during_checking_finishes_without_copy(self):
        task=self.submit();claim=self.service.backup_store.claim
        def cancel(task_id,resources):claim(task_id,resources);self.service.tasks.request_cancel(task_id)
        with patch.object(self.service.backup_store,'claim',side_effect=cancel):self.assertEqual(self.execute(task)['status'],'cancelled')
        self.assertFalse((self.root/'backups').exists())

    def test_revoked_role_while_start_commit_is_blocked_prevents_copy(self):
        task=self.submit();store=self.service.backup_store;start=store.start
        reader=sqlite3.connect(self.root/'control.sqlite',isolation_level=None,check_same_thread=False)
        admitted=threading.Event();roles={'role':'admin'}
        def blocked_start(task_id,authority):
            reader.execute('BEGIN');reader.execute('SELECT count(*) FROM sqlite_master').fetchone()
            return start(task_id,authority)
        def authority(_):admitted.set();return dict(role=roles['role'],read_only=False)
        try:
            with patch.object(store,'start',side_effect=blocked_start),ThreadPoolExecutor(max_workers=1) as pool:
                future=pool.submit(self.service.backup_jobs.run,task['id'],authority)
                self.assertTrue(admitted.wait(3));roles['role']='viewer';reader.execute('ROLLBACK')
                try:future.result(timeout=5)
                except ValueError:pass
            self.assertEqual(self.service.tasks.get(task['id'])['status'],'failed')
            self.assertFalse((self.root/'backups').exists())
        finally:reader.close()

    def test_transient_failure_to_record_terminal_state_is_retried_by_worker(self):
        from controller.backups import ManagementBackup
        store=self.service.backup_store;finish=store.fail;create=ManagementBackup.create;failures=[];creations=[]
        def fail_once(task_id):
            if not failures:failures.append(task_id);raise sqlite3.OperationalError('locked')
            return finish(task_id)
        def create_once(engine,backup_id):
            if not creations:creations.append(backup_id);raise OSError('归档写入失败')
            return create(engine,backup_id)
        server=ControllerServer(self.root,self.service,roles={os.geteuid():'admin'});thread=threading.Thread(target=server.serve_forever)
        try:
            with patch.object(store,'fail',side_effect=fail_once),patch.object(ManagementBackup,'create',new=create_once):
                thread.start();first=self.submit();deadline=time.monotonic()+3
                while self.service.tasks.get(first['id'])['status']!='failed' and time.monotonic()<deadline:time.sleep(.02)
                self.assertEqual(self.service.tasks.get(first['id'])['status'],'failed')
                second=self.submit(key='second');deadline=time.monotonic()+3
                while self.service.tasks.get(second['id'])['status']!='succeeded' and time.monotonic()<deadline:time.sleep(.02)
                self.assertEqual(self.service.tasks.get(second['id'])['status'],'succeeded')
        finally:server.shutdown();thread.join(timeout=5)

    def test_pagination_and_task_result_admin_gate(self):
        first,_=self.create();second,_=self.create('second')
        page=self.call('backups.list',dict(limit=1))['result'];self.assertEqual(page['items'][0]['backup_id'],second['id'])
        older=self.call('backups.list',dict(limit=1,before=page['next_before']))['result'];self.assertEqual(older['items'][0]['backup_id'],first['id']);self.assertIsNone(older['next_before'])
        self.assertEqual(self.call('tasks.result',dict(task_id=first['id']),Principal('viewer','viewer'))['error']['code'],'forbidden')

    def test_catalog_checkpoint_and_success_are_one_transaction(self):
        task=self.submit();event=self.service.backup_store._event
        def failed_commit(db,task_id,status,message):
            if status=='succeeded':raise OSError('终态未提交')
            return event(db,task_id,status,message)
        with patch.object(self.service.backup_store,'_event',side_effect=failed_commit):
            with self.assertRaises(OSError):self.execute(task)
        self.assertEqual(self.service.tasks.get(task['id'])['status'],'failed')
        self.assertEqual(self.call('backups.list')['result']['items'],[])
        self.assertNotIn('backup',self.service.tasks.checkpoints(task['id']))
        self.assertTrue((self.root/'backups'/(task['id']+'.sparkbackup')).exists())
        self.assertFalse(self.call('backups.get',dict(backup_id=task['id']))['ok'])

    def test_archive_changed_during_audit_is_not_released(self):
        task,artifact=self.create();record=self.service.backup_store.record_access
        def changed(actor,artifact,offset,count):
            record(actor,artifact,offset,count)
            path=self.root/'backups'/(task['id']+'.sparkbackup');data=path.read_bytes();path.write_bytes(b'X'+data[1:])
        with patch.object(self.service.backup_store,'record_access',side_effect=changed):
            result=self.call('backups.chunk',dict(backup_id=task['id'],sha256=artifact['sha256'],offset=0,length=100))
        self.assertFalse(result['ok']);self.assertNotIn('result',result)

    def test_restore_reverification_rejects_changed_configuration(self):
        task,artifact=self.create();verify=self.submit('verify_backup',dict(backup_id=task['id'],sha256=artifact['sha256']),'verify');self.execute(verify)
        target=self.root/'restore-checks'/verify['id'];path=target/'control.sqlite';data=path.read_bytes();path.write_bytes(b'bad'+data[3:])
        with self.assertRaises(ValueError):self.service.backup_jobs.engine.verify_restore(task['id'],artifact['sha256'],target)
        self.assertTrue((target/'RESTORE_OFFLINE.json').exists())

    def test_scheduled_backup_pins_revision_and_rechecks_admin_role(self):
        first=time.time()+100
        document=dict(name='预约备份',description='',action='create_backup',payload={},first_run_at=first,interval_seconds=None,timezone='Asia/Shanghai',enabled=True,grace_seconds=30)
        reply=self.call('tasks.submit',dict(key='schedule',action='schedule_save',payload=dict(document=document)));self.assertTrue(reply['ok'],reply)
        self.assertIn('create_backup',self.call('system.capabilities')['result']['scheduled_actions'])
        self.service.poll_schedules({self.admin.identity:'operator'},now=first)
        run=self.call('schedules.runs')['result']['items'][0]
        self.assertEqual(run['status'],'skipped_authorization');self.assertIsNone(run['task_id'])

    def test_scheduled_backup_runs_once_and_second_conflict_is_skipped(self):
        first=time.time()+100
        for i in range(2):
            d=dict(name='备份'+str(i),description='',action='create_backup',payload={},first_run_at=first,interval_seconds=None,timezone='UTC',enabled=True,grace_seconds=30)
            result=self.call('tasks.submit',dict(key='s'+str(i),action='schedule_save',payload=dict(document=d)));self.assertTrue(result['ok'],result)
        summary=self.service.poll_schedules({self.admin.identity:'admin'},now=first);self.assertEqual(summary['submitted'],1)
        runs=self.call('schedules.runs')['result']['items'];self.assertEqual({r['status'] for r in runs},{'submitted','skipped_overlap'})
        task_id=next(r['task_id'] for r in runs if r['task_id']);task=self.service.tasks.get(task_id)
        self.assertEqual((task['actor'],task['action']),(self.admin.identity,'create_backup'))
        self.service.poll_schedules({self.admin.identity:'admin'},now=first);self.assertEqual(len(self.call('schedules.runs')['result']['items']),2)

    def test_late_scheduled_backup_admission_never_creates_archive(self):
        task=self.submit()
        def expired():raise ValueError('预约启动窗口已过期')
        with self.assertRaises(ValueError):self.service.backup_jobs.run(task['id'],lambda _:dict(role='admin',read_only=False),before_effect=expired)
        self.assertEqual(self.service.tasks.get(task['id'])['status'],'failed');self.assertFalse((self.root/'backups').exists())

    def test_real_socket_scheduled_backup_completes_after_client_disconnect(self):
        server=ControllerServer(self.root,self.service,roles={os.geteuid():'admin'});thread=threading.Thread(target=server.serve_forever);thread.start()
        try:
            d=dict(name='独立预约备份',description='',action='create_backup',payload={},first_run_at=time.time()+.5,interval_seconds=None,timezone='UTC',enabled=True,grace_seconds=30)
            response=rpc_exchange(server.path,dict(version=1,id='schedule-backup',method='tasks.submit',params=dict(key='scheduled',action='schedule_save',payload=dict(document=d))))
            self.assertTrue(response['ok'],response);deadline=time.monotonic()+8
            while not self.service.backup_store.listing()['items'] and time.monotonic()<deadline:time.sleep(.02)
            items=self.service.backup_store.listing()['items'];self.assertEqual(len(items),1)
            task=self.service.tasks.get(items[0]['backup_id']);self.assertEqual((task['status'],task['actor']),('succeeded',self.admin.identity))
            runs=self.service.schedules.runs()['items'];self.assertEqual(len(runs),1);self.assertEqual(runs[0]['task_id'],task['id'])
            self.assertIn('schedule',self.service.tasks.checkpoints(task['id']))
        finally:server.shutdown();thread.join(timeout=5)

    def test_published_scheduled_archive_is_registered_after_window_without_recopy(self):
        from controller.backups import ManagementBackup
        first=time.time()+.1
        d=dict(name='中断预约备份',description='',action='create_backup',payload={},first_run_at=first,interval_seconds=None,timezone='UTC',enabled=True,grace_seconds=1)
        result=self.call('tasks.submit',dict(key='scheduled-resume',action='schedule_save',payload=dict(document=d)));self.assertTrue(result['ok'],result)
        self.service.poll_schedules({self.admin.identity:'admin'},now=first);task_id=self.service.schedules.runs()['items'][0]['task_id']
        while time.time()<first:time.sleep(.005)
        self.assertIsNone(self.service.scheduled_task_rejection(task_id,{self.admin.identity:'admin'}))
        store=self.service.backup_store;store.claim(task_id,['controller:backups']);store.start(task_id,lambda _:dict(role='admin',read_only=False))
        receipt=self.service.backup_jobs.engine.create(task_id)
        while time.time()<=first+1.05:time.sleep(.01)
        self.service=RPCService(self.root);server=ControllerServer(self.root,self.service,roles={os.geteuid():'admin'});thread=threading.Thread(target=server.serve_forever)
        try:
            with patch.object(ManagementBackup,'create',side_effect=AssertionError('不允许重新复制')):
                thread.start();deadline=time.monotonic()+5
                while self.service.tasks.get(task_id)['status'] not in ('succeeded','failed') and time.monotonic()<deadline:time.sleep(.02)
                self.assertEqual(self.service.tasks.get(task_id)['status'],'succeeded')
                self.assertEqual(self.service.backup_store.get_artifact(task_id)[0]['sha256'],receipt['sha256'])
        finally:server.shutdown();thread.join(timeout=5)

    def test_published_proof_never_recreates_missing_archive_and_still_checks_authority(self):
        for index,role in enumerate(['admin','viewer']):
            with self.subTest(role=role):
                task=self.submit(key='proof-'+str(index));receipt=self.service.backup_jobs.engine.create(task['id'])
                proof=self.service.backup_jobs.published(task['id']);self.assertEqual(proof,receipt)
                (self.root/'backups'/(task['id']+'.sparkbackup')).unlink()
                with patch('controller.backups.ManagementBackup.create',side_effect=AssertionError('禁止重新复制')):
                    if role=='admin':
                        with self.assertRaises((ValueError,OSError)):
                            self.service.backup_jobs.run(task['id'],lambda _:dict(role=role,read_only=False),published=proof)
                    else:
                        self.service.backup_jobs.run(task['id'],lambda _:dict(role=role,read_only=False),published=proof)
                self.assertEqual(self.service.tasks.get(task['id'])['status'],'failed')
                self.assertEqual(self.service.backup_store.listing()['items'],[])

    def test_corrupt_scheduled_publication_fails_and_next_backup_runs(self):
        first=time.time()+.1
        d=dict(name='损坏归档恢复',description='',action='create_backup',payload={},first_run_at=first,interval_seconds=None,timezone='UTC',enabled=True,grace_seconds=30)
        result=self.call('tasks.submit',dict(key='bad-publication',action='schedule_save',payload=dict(document=d)));self.assertTrue(result['ok'],result)
        self.service.poll_schedules({self.admin.identity:'admin'},now=first);task_id=self.service.schedules.runs()['items'][0]['task_id']
        self.service.backup_jobs.engine.create(task_id);(self.root/'backups'/(task_id+'.sparkbackup')).write_bytes(b'broken ZIP')
        server=ControllerServer(self.root,self.service,roles={os.geteuid():'admin'});thread=threading.Thread(target=server.serve_forever)
        try:
            with patch('controller.backups.ManagementBackup.create',side_effect=AssertionError('禁止重复制损坏归档')):
                thread.start();deadline=time.monotonic()+2
                while self.service.tasks.get(task_id)['status']!='failed' and time.monotonic()<deadline:time.sleep(.02)
                self.assertEqual(self.service.tasks.get(task_id)['status'],'failed')
            following=self.submit(key='after-corrupt');deadline=time.monotonic()+5
            while self.service.tasks.get(following['id'])['status']!='succeeded' and time.monotonic()<deadline:time.sleep(.02)
            self.assertEqual(self.service.tasks.get(following['id'])['status'],'succeeded')
        finally:server.shutdown();thread.join(timeout=5)
