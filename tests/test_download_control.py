"""下载固定入口复用真实控制权夹具，网络仅用合成分段替身。"""
import copy
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from agents import download_control
from agents.control_rpc import ControlNode
from core.database import canonical
from core.downloads import validate_download_manifest
from writer_fixture import prepare_writer

BOOT='11111111-2222-3333-4444-555555555555'


class DownloadControlTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name).resolve();self.legacy=self.root/'legacy';self.legacy.mkdir(mode=0o700)
        names=('remote_agent.py','resources.py','production_routes.py','power_control.py')
        for name in names:(self.legacy/name).write_text('# 固定组件\n')
        (self.legacy/'manifest.json').write_text('{}')
        self.state=self.root/'state';self.state.mkdir(mode=0o700);self.downloads=self.root/'downloads';self.downloads.mkdir(mode=0o700);info=self.downloads.stat()
        self.config=dict(enabled=False,roots={'weights':dict(path=str(self.downloads),identity=dict(device=info.st_dev,inode=info.st_ino))},allowed_hosts=['models.example.org'],reserve_bytes=1024**3,component_digest='d'*64)
        self.policy=dict(version=1,node_id='worker',role='worker',legacy_root=str(self.legacy),files={name:hashlib.sha256((self.legacy/name).read_bytes()).hexdigest() for name in names},manifest_sha256=hashlib.sha256((self.legacy/'manifest.json').read_bytes()).hexdigest(),generation='owner-one',enabled=False,downloads=self.config)
        self.body=b'a'*(4*1024*1024)+b'last';self.manifest=dict(schema_version=1,source_revision='a'*40,files=[dict(path='weights.bin',url='https://models.example.org/weights',size=len(self.body),sha256=hashlib.sha256(self.body).hexdigest())])
        self.calls=[];self.fetch_hook=None
        self.patches=[patch.object(download_control,'read_boot_id',return_value=BOOT),patch.object(download_control,'fetch_block_isolated',side_effect=self.fetch),patch.object(download_control,'component_pins',return_value=lambda:True)]
        for item in self.patches:item.start();self.addCleanup(item.stop)
        self.node=self.make_node()

    def make_node(self):
        path=self.state/'policy.json';path.write_text(canonical(self.policy));path.chmod(0o600)
        return ControlNode(self.policy,self.state,runner=lambda *a,**kw:self.fail('下载不得启停服务'))

    def enable(self):
        self.policy['enabled']=True;self.config['enabled']=True;prepare_writer(self.policy,self.state);self.node=self.make_node()

    def params(self):
        return dict(node_id='worker',generation='owner-one',task_id='1'*32,action_id='2'*32,expected_boot=BOOT,root_id='weights',manifest=copy.deepcopy(self.manifest),manifest_sha256=validate_download_manifest(self.manifest,allowed_hosts=self.config['allowed_hosts'])['manifest_sha256'],registry_sha256='b'*64,actor_key_sha256='c'*64)

    def call(self,method='download.run',params=None):
        if params is None:
            params=self.params()
            if method=='download.resume':
                with self.node.journal().connect() as db:row=db.execute('SELECT result FROM download_requests WHERE action_id=?',(params['action_id'],)).fetchone()
                params['expected_report_revision']=json.loads(row['result'])['report_revision'] if row else 1
        return self.node.handle(dict(version=1,id='download-test',method=method,params=params))

    def test_late_resume_cannot_clear_a_newer_pause(self):
        self.enable();self.fetch_hook=lambda params:(_ for _ in ()).throw(ValueError('断网'));first=self.call();old=dict(self.params(),expected_report_revision=first['result']['report_revision'])
        ref={k:self.params()[k] for k in ('node_id','generation','task_id','action_id')};ref.update(request_sha256=first['result']['request_sha256']);paused=self.call('download.signal',dict(ref,command='pause'));self.assertTrue(paused['ok'],paused)
        before=len(self.calls);self.fetch_hook=None;late=self.call('download.resume',old);self.assertFalse(late['ok']);self.assertEqual(len(self.calls),before)
        self.assertEqual(self.call('download.status',ref)['result']['state'],'paused')

    def test_replayed_resume_does_not_repeat_network_after_new_pause(self):
        self.enable();self.fetch_hook=lambda params:(_ for _ in ()).throw(ValueError('断网'));first=self.call();params=dict(self.params(),expected_report_revision=first['result']['report_revision'])
        resumed=self.call('download.resume',params);self.assertTrue(resumed['ok'],resumed);self.assertEqual(resumed['result']['state'],'paused');before=len(self.calls)
        self.assertFalse(self.call('download.resume',params)['ok']);self.assertEqual(len(self.calls),before)

    def test_new_pause_while_already_paused_fences_inflight_old_resume(self):
        self.enable();self.fetch_hook=lambda params:(_ for _ in ()).throw(ValueError('断网'));first=self.call();ref={k:self.params()[k] for k in ('node_id','generation','task_id','action_id')};ref['request_sha256']=first['result']['request_sha256']
        first_pause=self.call('download.signal',dict(ref,command='pause'));old=dict(self.params(),expected_report_revision=first_pause['result']['report_revision'])
        self.assertTrue(self.call('download.signal',dict(ref,command='pause'))['ok']);before=len(self.calls)
        self.assertFalse(self.call('download.resume',old)['ok']);self.assertEqual(len(self.calls),before)

    def test_completed_resume_sql_wait_then_revocation_never_clears_original_pause(self):
        self.enable();first=self.call();ref={k:self.params()[k] for k in ('node_id','generation','task_id','action_id')};ref['request_sha256']=first['result']['request_sha256'];paused=self.call('download.signal',dict(ref,command='pause'))['result']
        params=dict(self.params(),expected_report_revision=paused['report_revision']);original=sqlite3.connect;reader=None;waiting=threading.Event();responses=[];store_ready=threading.Event();proceed=threading.Event();original_store=download_control._store
        def stored(node):
            value=original_store(node);store_ready.set()
            if not proceed.wait(timeout=3):raise AssertionError('未启动目标续传事务')
            return value
        def connect(*args,**kwargs):
            db=original(*args,**kwargs);writing=[False]
            def trace(sql):
                if sql.startswith('UPDATE download_requests SET command=NULL'):writing[0]=True
                if sql=='BEGIN EXCLUSIVE' or (sql=='COMMIT' and writing[0]):waiting.set()
            db.set_trace_callback(trace);return db
        try:
            with patch('core.database.sqlite3.connect',side_effect=connect),patch.object(download_control,'_store',side_effect=stored):
                thread=threading.Thread(target=lambda:responses.append(self.call('download.resume',params)));thread.start();self.assertTrue(store_ready.wait(timeout=3));reader=original(self.state/'actions.sqlite');reader.execute('BEGIN');reader.execute('SELECT * FROM node_actions').fetchall();proceed.set()
                self.assertTrue(waiting.wait(timeout=3));(self.state/'policy.json').write_text(canonical(dict(self.policy,enabled=False)));reader.rollback();reader.close();reader=None;thread.join(timeout=4)
            self.assertFalse(thread.is_alive());self.assertFalse(responses[0]['ok'])
            with original(self.state/'actions.sqlite') as db:self.assertEqual(db.execute('SELECT command FROM download_requests').fetchone()[0],'pause')
        finally:
            if reader is not None:reader.rollback();reader.close()
            proceed.set()
            if 'thread' in locals():thread.join(timeout=4)

    def ref(self):
        result=self.call('download.status',dict(**{key:self.params()[key] for key in ('node_id','generation','task_id','action_id')},request_sha256=self.request_sha))
        return result

    def close_params(self):
        params=self.params();frozen={key:value for key,value in params.items() if key!='expected_boot'}
        frozen.update(kind='download',policy_sha256=hashlib.sha256(canonical(self.policy).encode()).hexdigest(),root=self.config['roots']['weights'])
        return dict(params,request_sha256=hashlib.sha256(canonical(frozen).encode()).hexdigest())

    def test_close_before_arrival_persists_cancel_and_late_run_never_creates_payload(self):
        self.enable();self.assertIn('close',self.call('capabilities',{})['result']['download_features']);params=self.close_params();closed=self.call('download.close',params)
        self.assertTrue(closed['ok'],closed);value=closed['result'];self.assertEqual(value['state'],'cancelled');self.assertFalse(value['initialized']);self.assertEqual(value['committed_bytes'],0)
        self.node=self.make_node();self.assertEqual(self.call()['result'],value);self.assertEqual(self.call('download.resume')['result'],value)
        self.assertEqual(self.call('download.close',params)['result'],value);self.assertEqual(self.calls,[]);self.assertEqual(list(self.downloads.iterdir()),[])
        with self.node.journal().connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM node_actions').fetchone()[0],1)
            self.assertEqual(db.execute('SELECT status FROM node_actions').fetchone()[0],'succeeded')
            self.assertEqual(db.execute('SELECT command FROM download_requests').fetchone()[0],'cancel')

    def test_close_requires_full_original_binding_and_authority_before_creating_metadata(self):
        self.assertFalse(self.call('download.close',self.close_params())['ok']);self.assertFalse((self.state/'actions.sqlite').exists());self.enable();params=self.close_params()
        for changes in [dict(request_sha256='f'*64),dict(actor_key_sha256='f'*64),dict(root_id='unknown'),dict(expected_boot='aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee')]:
            with self.subTest(changes=changes):
                self.assertFalse(self.call('download.close',dict(params,**changes))['ok']);self.assertFalse((self.state/'actions.sqlite').exists())
        self.assertEqual(self.calls,[]);self.assertEqual(list(self.downloads.iterdir()),[])

    def test_close_preserves_paused_files_and_completed_download_evidence(self):
        self.enable();self.fetch_hook=lambda params:(_ for _ in ()).throw(ValueError('断网'));first=self.call();self.fetch_hook=None
        path=self.downloads/('download-'+'1'*32)/'payload/weights.bin';before=path.stat();closed=self.call('download.close',self.close_params())
        self.assertTrue(closed['ok'],closed);self.assertEqual(closed['result']['state'],'cancelled');self.assertTrue(closed['result']['initialized']);self.assertEqual(path.stat(),before)
        self.assertEqual(self.call('download.resume')['result'],closed['result']);self.assertEqual(self.calls,[0])

    def test_close_completed_download_returns_original_success_without_false_cancellation(self):
        self.enable();first=self.call();closed=self.call('download.close',self.close_params())
        self.assertTrue(closed['ok'],closed);self.assertEqual(closed['result'],first['result']);self.assertEqual(self.calls,[0,4*1024*1024])

    def test_close_completed_download_blocks_late_verify_without_changing_success_history(self):
        self.enable();first=self.call();self.assertEqual(self.call('download.close',self.close_params())['result'],first['result'])
        ref={k:self.params()[k] for k in ('node_id','generation','task_id','action_id')};ref.update(request_sha256=first['result']['request_sha256'],expected_boot=BOOT)
        self.assertFalse(self.call('download.verify',ref)['ok']);self.call('download.resume');self.assertFalse(self.call('download.verify',ref)['ok'])

    def test_close_cannot_acknowledge_while_original_worker_holds_operation_lock(self):
        self.enable();entered=threading.Event();release=threading.Event();results=[]
        self.fetch_hook=lambda params:(entered.set(),release.wait(timeout=4));thread=threading.Thread(target=lambda:results.append(self.call()));thread.start()
        try:
            self.assertTrue(entered.wait(timeout=3));self.assertFalse(self.call('download.close',self.close_params())['ok'])
            params=self.close_params();ref={key:params[key] for key in ('node_id','generation','task_id','action_id','request_sha256')}
            self.assertTrue(self.call('download.signal',dict(ref,command='cancel'))['ok'])
        finally:release.set();thread.join(timeout=5);self.assertFalse(thread.is_alive())
        self.assertEqual(results[0]['result']['state'],'cancelled');self.assertEqual(self.call('download.close',self.close_params())['result'],results[0]['result'])

    def test_close_does_not_resolve_or_modify_original_gpu_attention_record(self):
        self.enable();request=canonical(dict(kind='model.probe'))
        with self.node.journal().connect(write=True) as db:db.execute('INSERT INTO node_actions VALUES (?,?,?,NULL)',('original-gpu',request,'unconfirmed'))
        closed=self.call('download.close',self.close_params());self.assertTrue(closed['ok'],closed);self.assertEqual(closed['result']['state'],'cancelled')
        with self.node.journal().connect() as db:self.assertEqual(tuple(db.execute('SELECT request,status,result FROM node_actions WHERE action_id=?',('original-gpu',)).fetchone()),(request,'unconfirmed',None))

    def test_close_rechecks_authority_after_sql_commit_wait_but_retains_cancel_marker(self):
        self.enable();original=download_control.authority;calls=[0];ready=threading.Event();committing=threading.Event();errors=[];threads=[]
        original_connect=sqlite3.connect
        def reader():
            try:
                with original_connect(self.state/'actions.sqlite',timeout=3) as db:
                    db.execute('BEGIN');db.execute('SELECT * FROM node_actions').fetchall();ready.set()
                    if not committing.wait(timeout=3):raise AssertionError('关闭事务未尝试提交')
                    (self.state/'policy.json').write_text(canonical(dict(self.policy,enabled=False)))
            except BaseException as error:errors.append(error);ready.set()
        def authority(*args,**kwargs):
            result=original(*args,**kwargs);calls[0]+=1
            if calls[0]==3:
                thread=threading.Thread(target=reader);threads.append(thread);thread.start();self.assertTrue(ready.wait(timeout=3))
            return result
        def connect(*args,**kwargs):
            db=original_connect(*args,**kwargs);db.set_trace_callback(lambda sql:committing.set() if sql=='COMMIT' and ready.is_set() else None);return db
        try:
            with patch.object(download_control,'authority',side_effect=authority),patch('core.database.sqlite3.connect',side_effect=connect):response=self.call('download.close',self.close_params())
        finally:
            committing.set()
            for thread in threads:thread.join(timeout=4);self.assertFalse(thread.is_alive())
        self.assertEqual(errors,[]);self.assertFalse(response['ok'],response)
        self.request_sha=self.close_params()['request_sha256'];self.assertEqual(self.ref()['result']['state'],'cancelled');self.assertEqual(self.calls,[])

    def test_close_and_run_refuse_unknown_task_path_including_dangling_link(self):
        self.enable();path=self.downloads/('download-'+'1'*32)
        for kind in ('dangling','fifo','directory'):
            if kind=='dangling':path.symlink_to(self.root/'absent')
            elif kind=='fifo':os.mkfifo(path,0o600)
            else:path.mkdir(mode=0o700)
            before=path.lstat()
            for method,params in [('download.close',self.close_params()),('download.run',self.params())]:
                with self.subTest(kind=kind,method=method):
                    self.assertFalse(self.call(method,params)['ok']);self.assertEqual(path.lstat(),before)
                    with self.node.journal().connect() as db:self.assertEqual(db.execute('SELECT count(*) FROM node_actions').fetchone()[0],0)
            if kind=='directory':path.rmdir()
            else:path.unlink()
        self.assertEqual(self.calls,[])

    def fetch(self,url,**params):
        self.calls.append(params['offset'])
        if self.fetch_hook is not None:self.fetch_hook(params)
        return dict(data=self.body[params['offset']:params['offset']+params['length']],offset=params['offset'],total_size=len(self.body),source_host='models.example.org',etag='"v1"',resume_supported=True)

    def test_closed_download_or_unowned_control_never_creates_task(self):
        self.assertFalse(self.call()['ok']);self.assertFalse((self.state/'actions.sqlite').exists());self.assertEqual(self.calls,[])
        self.policy['enabled']=True;self.config['enabled']=True;self.node=self.make_node();self.assertFalse(self.call()['ok']);self.assertEqual(list(self.downloads.iterdir()),[])

    def test_success_is_idempotent_and_bound_to_original_actor_root_and_manifest(self):
        self.enable();result=self.call();self.assertTrue(result['ok'],result);value=result['result'];self.request_sha=value['request_sha256']
        self.assertEqual(value['state'],'succeeded');self.assertEqual(value['committed_bytes'],len(self.body));self.assertFalse(value['receipt']['deployable']);self.assertEqual(self.calls,[0,4*1024*1024]);self.assertEqual(self.call()['result'],value)
        self.assertEqual(self.ref()['result'],value)
        for changes in [dict(actor_key_sha256='f'*64),dict(root_id='unknown'),dict(registry_sha256='f'*64),dict(task_id='3'*32)]:
            with self.subTest(changes=changes):self.assertFalse(self.call(params=dict(self.params(),**changes))['ok'])

    def test_report_revision_survives_process_reload_and_wall_clock_rollback(self):
        self.enable();self.fetch_hook=lambda params:(_ for _ in ()).throw(ValueError('断网'))
        with patch.object(download_control.time,'time',return_value=1010.):first=self.call()
        self.assertTrue(first['ok'],first);self.assertEqual(first['result']['state'],'paused');revision=first['result']['report_revision'];self.fetch_hook=None;self.node=self.make_node()
        with patch.object(download_control.time,'time',return_value=1005.):second=self.call('download.resume')
        self.assertEqual(second['result']['state'],'succeeded');self.assertGreater(second['result']['report_revision'],revision);self.assertLess(second['result']['updated_at'],first['result']['updated_at'])
        self.assertEqual(self.call()['result'],second['result']);ref={k:self.params()[k] for k in ('node_id','generation','task_id','action_id')};ref.update(request_sha256=second['result']['request_sha256'],expected_boot=BOOT)
        self.assertEqual(self.call('download.verify',ref)['result']['report_revision'],second['result']['report_revision'])

    def test_cancel_during_fresh_verify_stops_hashing_without_rewriting_original_success(self):
        self.enable();first=self.call();ref={k:self.params()[k] for k in ('node_id','generation','task_id','action_id')};ref.update(request_sha256=first['result']['request_sha256']);publish=download_control.DownloadStaging.publish
        def cancel(stage):
            self.assertTrue(self.call('download.signal',dict(ref,command='cancel'))['ok']);return publish(stage)
        with patch.object(download_control.DownloadStaging,'publish',cancel):verified=self.call('download.verify',dict(ref,expected_boot=BOOT))
        self.assertFalse(verified['ok']);self.assertEqual(self.call('download.status',ref)['result'],first['result']);self.assertEqual(self.call('download.close',self.close_params())['result'],first['result'])
        self.call('download.resume');self.assertFalse(self.call('download.verify',dict(ref,expected_boot=BOOT))['ok'])

    def test_paused_completed_candidate_requires_explicit_original_resume_before_verify(self):
        self.enable();first=self.call();ref={k:self.params()[k] for k in ('node_id','generation','task_id','action_id')};ref.update(request_sha256=first['result']['request_sha256']);self.assertTrue(self.call('download.signal',dict(ref,command='pause'))['ok'])
        self.assertFalse(self.call('download.verify',dict(ref,expected_boot=BOOT))['ok']);resumed=self.call('download.resume')['result'];self.assertEqual(resumed['state'],'succeeded');self.assertEqual(resumed['receipt'],first['result']['receipt']);self.assertGreater(resumed['report_revision'],first['result']['report_revision'])
        self.assertTrue(self.call('download.verify',dict(ref,expected_boot=BOOT))['ok']);self.assertEqual(self.calls,[0,4*1024*1024])

    def test_wrong_boot_low_space_or_unmanaged_root_never_fetches(self):
        self.enable();self.assertFalse(self.call(params=dict(self.params(),expected_boot='aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'))['ok'])
        with patch.object(download_control,'available_bytes',return_value=1):self.assertFalse(self.call()['ok'])
        (self.downloads/'existing-model').write_bytes(b'preserve');self.assertFalse(self.call()['ok']);self.assertEqual(self.calls,[]);self.assertEqual((self.downloads/'existing-model').read_bytes(),b'preserve')

    def test_pending_original_gpu_action_blocks_new_download(self):
        self.enable()
        with self.node.journal().connect(write=True) as db:db.execute('INSERT INTO node_actions VALUES (?,?,?,NULL)',('original-gpu',canonical(dict(kind='model.probe')),'unconfirmed'))
        self.assertFalse(self.call()['ok']);self.assertEqual(self.calls,[])

    def test_network_failure_pauses_and_explicit_resume_keeps_same_prefix(self):
        self.enable()
        def fail(params):
            if params['offset']>0:raise ValueError('合成断网 secret-signature')
        self.fetch_hook=fail;first=self.call();self.assertTrue(first['ok'],first);self.assertEqual(first['result']['state'],'paused');self.assertNotIn('secret-signature',canonical(first));self.request_sha=first['result']['request_sha256']
        self.assertEqual(self.call()['result'],first['result']);self.assertEqual(self.calls,[0,4*1024*1024]);self.fetch_hook=None
        result=self.call('download.resume');self.assertEqual(result['result']['state'],'succeeded');self.assertEqual(self.calls,[0,4*1024*1024,4*1024*1024]);self.assertEqual(self.ref()['result'],result['result'])

    def test_live_progress_pause_and_resume_without_repeating_committed_segment(self):
        self.enable();entered=threading.Event();release=threading.Event();results=[]
        def wait(params):
            if params['offset']>0:entered.set();release.wait(timeout=4)
        self.fetch_hook=wait;thread=threading.Thread(target=lambda:results.append(self.call()));thread.start()
        try:
            self.assertTrue(entered.wait(timeout=3))
            with self.node.journal().connect() as db:self.request_sha=db.execute('SELECT request_sha256 FROM download_requests').fetchone()[0]
            progress=self.ref();self.assertTrue(progress['ok'],progress);self.assertEqual(progress['result']['committed_bytes'],4*1024*1024)
            ref=dict(**{key:self.params()[key] for key in ('node_id','generation','task_id','action_id')},request_sha256=self.request_sha,command='pause')
            self.assertTrue(self.call('download.signal',ref)['ok'])
        finally:release.set();thread.join(timeout=5);self.assertFalse(thread.is_alive())
        self.assertEqual(results[0]['result']['state'],'paused');self.fetch_hook=None;self.assertEqual(self.call('download.resume')['result']['state'],'succeeded')

    def test_cancelled_task_keeps_files_and_never_resumes(self):
        self.enable();self.fetch_hook=lambda params:(_ for _ in ()).throw(ValueError('断网'))
        first=self.call();self.request_sha=first['result']['request_sha256'];ref=dict(**{key:self.params()[key] for key in ('node_id','generation','task_id','action_id')},request_sha256=self.request_sha,command='cancel')
        cancelled=self.call('download.signal',ref);self.assertEqual(cancelled['result']['state'],'cancelled');self.assertTrue((self.downloads/('download-'+'1'*32)).exists());self.fetch_hook=None
        self.assertEqual(self.call('download.resume')['result']['state'],'cancelled');self.assertEqual(self.calls,[0])

    def test_policy_or_component_change_after_fetch_does_not_append(self):
        self.enable()
        def change(params):(self.state/'policy.json').write_text(canonical(dict(self.policy,enabled=False)))
        self.fetch_hook=change;result=self.call();self.assertTrue(result['ok'],result);self.assertEqual(result['result']['state'],'needs_attention');self.assertEqual(result['result']['committed_bytes'],0)
        path=self.downloads/('download-'+'1'*32)/'payload/weights.bin';self.assertEqual(path.read_bytes(),b'')

    def test_capabilities_separate_downloads_from_other_control_switches(self):
        caps=self.call('capabilities',{})['result'];self.assertEqual(caps['download_protocol'],1);self.assertFalse(caps['downloads']);self.assertEqual(caps['download_roots'],['weights'])
        self.enable();self.assertTrue(self.call('capabilities',{})['result']['downloads'])

    def test_accepted_cancel_survives_network_failure_and_cannot_be_resumed(self):
        self.enable()
        def cancel_then_fail(params):
            with self.node.journal().connect() as db:sha=db.execute('SELECT request_sha256 FROM download_requests').fetchone()[0]
            ref=dict(**{key:self.params()[key] for key in ('node_id','generation','task_id','action_id')},request_sha256=sha,command='cancel')
            self.assertTrue(self.call('download.signal',ref)['ok']);raise ValueError('受理取消后的合成断网')
        self.fetch_hook=cancel_then_fail;result=self.call();self.assertEqual(result['result']['state'],'cancelled')
        self.fetch_hook=None;self.assertEqual(self.call('download.resume')['result']['state'],'cancelled');self.assertEqual(self.calls,[0])

    def test_unacknowledged_cancel_is_settled_before_resume_not_cleared(self):
        self.enable();self.fetch_hook=lambda params:(_ for _ in ()).throw(ValueError('断网'));first=self.call();value=first['result'];value['state']='running'
        with self.node.journal().connect(write=True) as db:db.execute("UPDATE download_requests SET command='cancel',result=?",(canonical(value),))
        self.fetch_hook=None;result=self.call('download.resume');self.assertEqual(result['result']['state'],'cancelled');self.assertEqual(self.calls,[0])

    def test_paused_download_blocks_other_node_mutations_until_cancelled(self):
        self.enable();self.fetch_hook=lambda params:(_ for _ in ()).throw(ValueError('断网'));first=self.call()
        from agents.runtime_control import operation_lock
        with self.assertRaises(ValueError):
            with operation_lock(self.node):pass
        action=dict(node_id='worker',generation='owner-one',task_id='other',action_id='other',operation='start',target='qwen',expected_boot=BOOT,require_blocked=True)
        denied=self.call('action',action);self.assertFalse(denied['ok']);self.assertEqual(denied['error']['code'],'control_rejected')
        ref=dict(**{key:self.params()[key] for key in ('node_id','generation','task_id','action_id')},request_sha256=first['result']['request_sha256'],command='cancel')
        self.assertEqual(self.call('download.signal',ref)['result']['state'],'cancelled')
        with operation_lock(self.node):pass

    def test_later_pause_never_downgrades_an_accepted_cancel(self):
        self.enable();entered=threading.Event();release=threading.Event();results=[]
        self.fetch_hook=lambda params:(entered.set(),release.wait(timeout=3));thread=threading.Thread(target=lambda:results.append(self.call()));thread.start()
        try:
            self.assertTrue(entered.wait(timeout=2))
            with self.node.journal().connect() as db:sha=db.execute('SELECT request_sha256 FROM download_requests').fetchone()[0]
            ref=dict(**{key:self.params()[key] for key in ('node_id','generation','task_id','action_id')},request_sha256=sha)
            self.assertTrue(self.call('download.signal',dict(ref,command='cancel'))['ok']);self.assertTrue(self.call('download.signal',dict(ref,command='pause'))['ok'])
        finally:release.set();thread.join(timeout=4);self.assertFalse(thread.is_alive())
        self.assertEqual(results[0]['result']['state'],'cancelled');self.fetch_hook=None;self.assertEqual(self.call('download.resume')['result']['state'],'cancelled');self.assertEqual(self.calls,[0])

    def test_late_resume_progress_keeps_the_exact_original_cancelled_record(self):
        self.enable();self.fetch_hook=lambda params:(_ for _ in ()).throw(ValueError('断网'));first=self.call();self.fetch_hook=None
        entered=threading.Event();release=threading.Event();results=[];original=download_control._persist
        def wait(*args,**kwargs):
            if args[3]['state']=='running':entered.set();release.wait(timeout=3)
            return original(*args,**kwargs)
        with patch.object(download_control,'_persist',side_effect=wait):
            thread=threading.Thread(target=lambda:results.append(self.call('download.resume')));thread.start()
            try:
                self.assertTrue(entered.wait(timeout=2));ref=dict(**{key:self.params()[key] for key in ('node_id','generation','task_id','action_id')},request_sha256=first['result']['request_sha256'],command='cancel')
                cancelled=self.call('download.signal',ref);self.assertEqual(cancelled['result']['state'],'cancelled')
            finally:release.set();thread.join(timeout=4);self.assertFalse(thread.is_alive())
        self.assertEqual(results[0]['result'],cancelled['result'])

    def test_revocation_after_node_result_commit_never_returns_cached_success(self):
        self.enable();original=download_control._persist
        def persist(*args,**kwargs):
            guard=kwargs.get('success_guard')
            if guard is not None:
                calls=[0]
                def revoke():
                    calls[0]+=1
                    if calls[0]==2:(self.state/'policy.json').write_text(canonical(dict(self.policy,enabled=False)))
                    return guard()
                kwargs['success_guard']=revoke
            return original(*args,**kwargs)
        with patch.object(download_control,'_persist',side_effect=persist):result=self.call()
        self.assertEqual(result['result']['state'],'needs_attention');self.assertIsNone(result['result']['receipt'])
        with self.node.journal().connect() as db:self.assertEqual(db.execute('SELECT status FROM node_actions').fetchone()[0],'unconfirmed')

    def test_actual_component_bundle_pin_accepts_complete_copy_and_rejects_drift_before_append(self):
        self.enable();self.patches[2].stop();package=self.root/'component';package.mkdir(mode=0o700);source=Path(__file__).resolve().parent.parent
        contents={name:(source/name).read_text() for name in download_control.CONTROL_FILES};digest=hashlib.sha256(canonical(contents).encode()).hexdigest()
        for name,content in dict(contents,**{'release.json':canonical(dict(version='0.9.0',digest=digest))}).items():
            path=package/name;path.parent.mkdir(mode=0o700,exist_ok=True);path.write_text(content);path.chmod(0o600)
        self.config['component_digest']=digest;self.node=self.make_node();self.node.component_root=package
        self.assertEqual(self.call()['result']['state'],'succeeded')
        def drift(params):(package/'agents/download_worker.py').write_text('# 合成源码漂移\n')
        self.fetch_hook=drift;result=self.call(params=dict(self.params(),task_id='3'*32,action_id='4'*32))
        self.assertEqual(result['result']['state'],'needs_attention');self.assertEqual(result['result']['committed_bytes'],0)
        self.assertEqual((self.downloads/('download-'+'3'*32)/'payload/weights.bin').read_bytes(),b'')

    def test_real_hot_node_journal_recovers_before_download_barrier_query(self):
        self.enable();self.fetch_hook=lambda params:(_ for _ in ()).throw(ValueError('断网'));first=self.call();self.assertEqual(first['result']['state'],'paused')
        path=self.state/'actions.sqlite';program='import sqlite3,os,sys\ndb=sqlite3.connect(sys.argv[1]);db.execute("PRAGMA cache_size=1");db.execute("PRAGMA cache_spill=1");db.execute("BEGIN IMMEDIATE");db.execute("UPDATE download_requests SET result=?",("x"*400000,));os._exit(17)\n'
        result=subprocess.run([sys.executable,'-I','-c',program,str(path)],capture_output=True,text=True,timeout=3);self.assertEqual(result.returncode,17,result.stderr)
        journal=Path(str(path)+'-journal');self.assertTrue(journal.exists());self.assertNotEqual(journal.read_bytes()[:8],b'\x00'*8)
        self.fetch_hook=None;resumed=self.call('download.resume');self.assertTrue(resumed['ok'],resumed);self.assertEqual(resumed['result']['state'],'succeeded')

    def test_describe_exposes_only_fixed_catalog_and_fresh_boot_without_creating_actions(self):
        result=self.call('download.describe',{});self.assertTrue(result['ok'],result);value=result['result']
        self.assertEqual(value['roots'],self.config['roots']);self.assertEqual(value['boot_id'],BOOT);self.assertFalse(value['enabled'])
        self.assertEqual(value['policy_sha256'],hashlib.sha256(canonical(self.policy).encode()).hexdigest());self.assertFalse((self.state/'actions.sqlite').exists())

    def test_fresh_verify_rehashes_original_asset_and_rejects_changed_content(self):
        self.enable();first=self.call();self.assertEqual(first['result']['state'],'succeeded')
        params=dict(**{key:self.params()[key] for key in ('node_id','generation','task_id','action_id')},request_sha256=first['result']['request_sha256'],expected_boot=BOOT)
        verified=self.call('download.verify',params);self.assertTrue(verified['ok'],verified);self.assertEqual(verified['result']['receipt'],first['result']['receipt']);self.assertEqual(self.calls,[0,4*1024*1024])
        path=self.downloads/('download-'+'1'*32)/'payload/weights.bin'
        with path.open('r+b') as stream:stream.write(b'X')
        self.assertFalse(self.call('download.verify',params)['ok']);self.assertEqual(self.call()['result'],first['result'])

    def test_cancelled_asset_cannot_be_verified_or_registered(self):
        self.enable();self.fetch_hook=lambda params:(_ for _ in ()).throw(ValueError('断网'));first=self.call()
        params=dict(**{key:self.params()[key] for key in ('node_id','generation','task_id','action_id')},request_sha256=first['result']['request_sha256'])
        self.assertEqual(self.call('download.signal',dict(params,command='cancel'))['result']['state'],'cancelled')
        self.assertFalse(self.call('download.verify',dict(params,expected_boot=BOOT))['ok'])

    def test_verify_rechecks_current_terminal_state_after_acquiring_node_lock(self):
        self.enable();first=self.call();params=dict(**{key:self.params()[key] for key in ('node_id','generation','task_id','action_id')},request_sha256=first['result']['request_sha256'],expected_boot=BOOT);original=download_control.operation_lock
        @contextmanager
        def changed(node,download_action=None):
            with original(node,download_action):
                value=dict(first['result'],state='needs_attention',receipt=None,reason='authority_or_integrity_unconfirmed')
                with node.journal().connect(write=True) as db:
                    db.execute('UPDATE download_requests SET result=?',(canonical(value),));db.execute("UPDATE node_actions SET status='unconfirmed',result=?",(canonical(dict(ok=True,result=value)),))
                yield
        with patch.object(download_control,'operation_lock',side_effect=changed):response=self.call('download.verify',params)
        self.assertFalse(response['ok'])
