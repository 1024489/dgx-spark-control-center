"""统一下载任务必须原子受理并复用任务中心的身份、撤销和节点互斥。"""
import copy
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from controller.download_tasks import DownloadStore, Downloads
from controller.store import TaskStore
from core.database import canonical
from core.registry import RegistryStore

BOOT='11111111-2222-3333-4444-555555555555'


class DownloadTaskTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.path=Path(self.temp.name)/'control.sqlite'
        self.store=DownloadStore(self.path);self.registry=RegistryStore(self.path)
        self.document=dict(version=1,nodes={'worker':dict(label='下载节点',role='spark',reserved_memory_gib=4)},services={});self.registry.save(self.document,0)
        self.now=1000.;self.actor='uid:501';self.state=dict(role='admin',read_only=False,downloads=True,generation='owner-one');self.calls=[];self.catalog_hook=None
        self.catalog=dict(node_id='worker',generation='owner-one',expected_boot=BOOT,policy_sha256='b'*64,component_digest='c'*64,transport_pin='d'*64,roots={'weights':dict(path='/private/downloads',identity=dict(device=1,inode=2))},allowed_hosts=['models.example.org'],reserve_bytes=1024**3,enabled=True)
        owner=self
        class Transport:
            def catalog(self,node,write=False):
                owner.calls.append((node,write))
                if owner.catalog_hook:owner.catalog_hook()
                return copy.deepcopy(owner.catalog)
        self.jobs=Downloads(self.store,Transport(),self.authority)
        self.manifest=dict(schema_version=1,source_revision='a'*40,files=[dict(path='model.bin',url='https://models.example.org/file',size=8,sha256=hashlib.sha256(b'abcdefgh').hexdigest())])
        self.clock=patch('controller.download_tasks.time.time',side_effect=lambda:self.now);self.clock.start();self.addCleanup(self.clock.stop)

    def authority(self,actor):
        self.assertEqual(actor,self.actor);return copy.deepcopy(self.state)

    def preview(self):return self.jobs.preview(self.actor,'worker','weights',self.manifest)

    def payload(self,plan):return {key:copy.deepcopy(plan[key]) for key in ('node_id','root_id','manifest','checked_at','plan_sha256')}

    def submit(self,plan=None,key='download'):
        plan=plan or self.preview();return self.store.submit_download(self.actor,key,self.payload(plan),plan,self.authority)

    def running(self):
        task=self.submit();self.store.claim_download(task['id'],self.authority);self.store.begin_download(task['id'],self.authority);return task['id']

    def report(self,task_id,state='succeeded'):
        spec=self.store.download(task_id)['spec'];params=spec['request']
        receipt=dict(schema_version=1,task_id=task_id,manifest_sha256=params['manifest_sha256'],source_revision='a'*40,payload_path=spec['root']['path']+'/download-'+task_id+'/payload',total_bytes=8,files=[dict(path='model.bin',size=8,sha256=self.manifest['files'][0]['sha256'],identity=[1,4,8,5,6])],directories={'':[1,3,4096,5,6]},download_verified=True,deployable=False)
        return dict(schema_version=1,report_revision={'running':2,'paused':3,'succeeded':4,'cancelled':4,'needs_attention':5}[state],node_id='worker',generation='owner-one',task_id=task_id,action_id=params['action_id'],request_sha256=spec['request_sha256'],manifest_sha256=params['manifest_sha256'],root_id='weights',state=state,committed_bytes=8 if state=='succeeded' else 4,total_bytes=8,initialized=True,reason=None if state in ('succeeded','running') else 'cancel_requested' if state=='cancelled' else 'pause_requested',receipt=receipt if state=='succeeded' else None,updated_at=self.now)

    def verification(self,task_id):
        report=self.report(task_id);return {**{k:report[k] for k in ('schema_version','report_revision','node_id','generation','task_id','action_id','request_sha256','manifest_sha256','receipt')},'boot_id':BOOT,'verified_at':self.now}

    def count(self,table):
        with self.store.connect() as db:return db.execute('SELECT count(*) FROM '+table).fetchone()[0]

    def test_preview_starts_expiry_before_node_io_and_has_explicit_space_uncertainty(self):
        self.catalog_hook=lambda:setattr(self,'now',1030.)
        plan=self.preview();self.assertEqual(plan['checked_at'],1000.);self.assertEqual(plan['expires_at'],1120.)
        self.assertEqual(plan['total_bytes'],8);self.assertEqual(plan['file_count'],1);self.assertEqual(plan['reserve_bytes'],1024**3)
        self.assertIsNone(plan['available_bytes']);self.assertFalse(plan['deployable']);self.assertEqual(self.count('tasks'),0)

    def test_preview_denies_observer_operator_closed_readonly_or_unknown_node_before_network(self):
        for change in (dict(role='observer'),dict(role='operator'),dict(downloads=False),dict(read_only=True)):
            original=copy.deepcopy(self.state);self.state.update(change)
            with self.subTest(change=change),self.assertRaises(ValueError):self.preview()
            self.state=original
        with self.assertRaises(ValueError):self.jobs.preview(self.actor,'unknown','weights',self.manifest)
        self.assertEqual(self.calls,[]);self.assertEqual(self.count('tasks'),0)

    def test_admission_atomically_binds_original_plan_request_and_server_actor(self):
        plan=self.preview();task=self.submit(plan);record=self.store.download(task['id']);spec=record['spec'];params=spec['request']
        self.assertEqual(task['action'],'download_model');self.assertEqual(task['actor'],self.actor);self.assertEqual(task['status'],'queued')
        self.assertEqual(params['task_id'],task['id']);self.assertRegex(params['action_id'],r'^[0-9a-f]{32}$');self.assertEqual(params['actor_key_sha256'],hashlib.sha256(self.actor.encode()).hexdigest())
        self.assertEqual(record['plan'],plan);self.assertFalse(record['dispatched']);self.assertIsNone(record['command'])
        frozen={k:v for k,v in params.items() if k!='expected_boot'};frozen.update(kind='download',policy_sha256=spec['policy_sha256'],root=spec['root'])
        self.assertEqual(spec['request_sha256'],hashlib.sha256(canonical(frozen).encode()).hexdigest());self.assertEqual(self.count('tasks'),1);self.assertEqual(self.count('download_tasks'),1)
        self.assertLess(len(canonical(self.store.checkpoints(task['id'])).encode()),2048)

    def test_reopen_same_key_keeps_exact_original_without_fresh_authorization_or_plan(self):
        plan=self.preview();first=self.submit(plan);original=self.store.download(first['id']);self.now=5000.;self.state['downloads']=False
        reopened=DownloadStore(self.path);self.assertEqual(reopened.submit_download(self.actor,'download',self.payload(plan),plan,self.authority),first)
        self.assertEqual(reopened.download(first['id']),original);self.assertEqual(self.count('tasks'),1)
        changed=self.payload(plan);changed['root_id']='other'
        with self.assertRaises(ValueError):reopened.submit_download(self.actor,'download',changed,plan,self.authority)

    def test_withdrawal_shares_actor_key_and_prevents_late_admission(self):
        plan=self.preview();payload=self.payload(plan);self.assertTrue(self.store.withdraw(self.actor,'download','download_model',payload)['withdrawn'])
        with self.assertRaises(ValueError):self.submit(plan)
        self.assertEqual(self.count('tasks'),0);self.assertEqual(self.count('download_tasks'),0)

    def test_submit_and_withdraw_race_has_one_durable_outcome(self):
        plan=self.preview();payload=self.payload(plan)
        def submit():
            try:return self.submit(plan)
            except ValueError:return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            first=pool.submit(submit);second=pool.submit(self.store.withdraw,self.actor,'download','download_model',payload);task=first.result();withdrawn=second.result()
        self.assertEqual(self.count('tasks'),0 if withdrawn['withdrawn'] else 1)
        self.assertEqual(self.count('download_tasks'),self.count('tasks'))
        if task:self.assertEqual(task,withdrawn['task'])

    def test_shared_task_idempotency_key_cannot_be_reused_for_download(self):
        plan=self.preview();self.store.submit(self.actor,'download','inspect',{})
        with self.assertRaises(ValueError):self.submit(plan)
        self.assertEqual(self.count('download_tasks'),0)

    def test_current_authority_registry_and_expiry_are_checked_on_new_admission(self):
        plan=self.preview()
        for change in (dict(role='operator'),dict(read_only=True),dict(downloads=False),dict(generation='owner-two')):
            original=copy.deepcopy(self.state);self.state.update(change)
            with self.subTest(change=change),self.assertRaises(ValueError):self.submit(plan)
            self.state=original
        self.now=1121.
        with self.assertRaises(ValueError):self.submit(plan)
        self.now=1000.;self.registry.save(self.document,1)
        with self.assertRaises(ValueError):self.submit(plan)
        self.assertEqual(self.count('tasks'),0)

    def test_sql_admission_wait_cannot_extend_confirmation_deadline(self):
        plan=self.preview();db=sqlite3.connect(self.path);db.execute('BEGIN IMMEDIATE');started=threading.Event();result=[]
        def submit():
            started.set()
            try:result.append(self.submit(plan))
            except ValueError:result.append('rejected')
        thread=threading.Thread(target=submit);thread.start()
        try:self.assertTrue(started.wait(timeout=2));self.now=1121.
        finally:db.rollback();db.close();thread.join(timeout=4)
        self.assertFalse(thread.is_alive());self.assertEqual(result,['rejected']);self.assertEqual(self.count('download_tasks'),0)

    def test_forged_actor_target_manifest_catalog_or_plan_hash_never_admits(self):
        plan=self.preview()
        for field,value in [('actor','another-admin'),('node_id','unknown'),('total_bytes',9),('manifest_sha256','f'*64),('plan_sha256','f'*64)]:
            altered=copy.deepcopy(plan);altered[field]=value
            if field!='plan_sha256':altered['plan_sha256']=hashlib.sha256(canonical({k:v for k,v in altered.items() if k!='plan_sha256'}).encode()).hexdigest()
            with self.subTest(field=field),self.assertRaises(ValueError):self.store.submit_download(self.actor,'download',self.payload(altered),altered,self.authority)
        self.assertEqual(self.count('tasks'),0)

    def test_claim_uses_existing_gpu_node_lock_without_modifying_original(self):
        plan=self.preview();gpu=self.store.submit(self.actor,'gpu','verify_recipe_model',{});self.store.claim(gpu['id'],['node:worker'])
        download=self.submit(plan)
        with self.assertRaises(ValueError):self.store.claim_download(download['id'],self.authority)
        with self.store.connect() as db:self.assertEqual(db.execute("SELECT task_id FROM resource_locks WHERE resource='node:worker'").fetchone()[0],gpu['id'])
        self.assertEqual(self.store.get(download['id'])['status'],'queued');self.assertFalse(self.store.download(download['id'])['dispatched'])

    def test_claim_and_dispatch_intent_are_persistent_before_any_network_send(self):
        task=self.submit();self.store.claim_download(task['id'],self.authority);self.assertEqual(self.store.get(task['id'])['status'],'checking')
        record=self.store.begin_download(task['id'],self.authority);self.assertTrue(record['dispatched']);self.assertEqual(self.store.get(task['id'])['status'],'running')
        with self.store.connect() as db:locks=[row['resource'] for row in db.execute('SELECT resource FROM resource_locks WHERE task_id=? ORDER BY resource',(task['id'],))]
        self.assertEqual(locks,['download-root:worker:1:2','node:worker']);self.assertIn('download-intent',self.store.checkpoints(task['id']))
        TaskStore(self.path).reconcile_interrupted();self.assertEqual(self.store.get(task['id'])['status'],'needs_attention')
        self.assertEqual(DownloadStore(self.path).download(task['id']),record)

    def test_begin_rechecks_authority_and_keeps_claimed_locks_without_dispatch(self):
        task=self.submit();self.store.claim_download(task['id'],self.authority);self.state['role']='operator'
        with self.assertRaises(ValueError):self.store.begin_download(task['id'],self.authority)
        self.assertEqual(self.store.get(task['id'])['status'],'checking');self.assertFalse(self.store.download(task['id'])['dispatched']);self.assertEqual(self.count('resource_locks'),2)

    def test_failure_during_record_insertion_rolls_back_entire_admission(self):
        plan=self.preview()
        with self.store.connect(write=True) as db:db.execute("CREATE TRIGGER fail_download BEFORE INSERT ON download_tasks BEGIN SELECT RAISE(ABORT,'synthetic rollback'); END")
        with self.assertRaises(sqlite3.IntegrityError):self.submit(plan)
        self.assertEqual(self.count('tasks'),0);self.assertEqual(self.count('task_events'),0);self.assertEqual(self.count('task_checkpoints'),0)

    def test_slow_authority_check_cannot_admit_or_dispatch_an_expired_plan(self):
        plan=self.preview()
        def delayed(actor):self.now=1121.;return self.authority(actor)
        with self.assertRaises(ValueError):self.store.submit_download(self.actor,'download',self.payload(plan),plan,delayed)
        self.assertEqual(self.count('tasks'),0);self.now=1000.;task=self.submit(plan);self.store.claim_download(task['id'],self.authority)
        with self.assertRaises(ValueError):self.store.begin_download(task['id'],delayed)
        self.assertFalse(self.store.download(task['id'])['dispatched']);self.assertNotIn('download-intent',self.store.checkpoints(task['id']))

    def test_post_commit_authority_delay_never_returns_expired_request_for_send(self):
        task=self.submit();self.store.claim_download(task['id'],self.authority);calls=[0]
        def delayed(actor):
            calls[0]+=1
            if calls[0]==2:self.now=1121.
            return self.authority(actor)
        with self.assertRaises(ValueError):self.store.begin_download(task['id'],delayed)
        record=self.store.download(task['id']);self.assertTrue(record['dispatched']);self.assertIn('download-intent',self.store.checkpoints(task['id']));self.assertEqual(self.count('resource_locks'),2)

    def test_final_record_read_wait_cannot_return_expired_request_for_send(self):
        task=self.submit();self.store.claim_download(task['id'],self.authority);original=self.store.download
        def delayed(task_id):
            result=original(task_id);self.now=1121.;return result
        with patch.object(self.store,'download',side_effect=delayed):
            with self.assertRaises(ValueError):self.store.begin_download(task['id'],self.authority)
        self.assertTrue(original(task['id'])['dispatched']);self.assertEqual(self.count('resource_locks'),2)

    def test_paused_report_is_nonterminal_retains_both_locks_and_survives_restart(self):
        task_id=self.running();report=self.report(task_id,'paused');self.store.save_download_report(task_id,report)
        self.assertEqual(self.store.get(task_id)['status'],'paused');self.assertEqual(self.count('resource_locks'),2)
        self.assertEqual(TaskStore(self.path).reconcile_interrupted(),[]);self.assertEqual(DownloadStore(self.path).download(task_id)['report'],report)
        with self.assertRaises(ValueError):self.registry.save(self.document,1)

    def test_progress_is_bound_to_original_and_does_not_duplicate_identical_events(self):
        task_id=self.running();report=self.report(task_id,'running');self.store.save_download_report(task_id,report);events=self.store.events(task_id)
        self.store.save_download_report(task_id,report);self.assertEqual(self.store.events(task_id),events)
        for change in [dict(task_id='f'*32),dict(request_sha256='f'*64),dict(committed_bytes=True),dict(root_id='other')]:
            with self.subTest(change=change),self.assertRaises(ValueError):self.store.save_download_report(task_id,dict(report,**change))
        self.assertEqual(self.store.download(task_id)['report'],report)

    def test_cancel_before_dispatch_finishes_without_node_close_or_new_request(self):
        task=self.submit();self.store.claim_download(task['id'],self.authority);self.store.signal_download(task['id'],'cancel',self.authority)
        self.assertEqual(self.store.get(task['id'])['status'],'cancelled');self.assertEqual(self.count('resource_locks'),0);self.assertFalse(self.store.download(task['id'])['dispatched'])
        with self.assertRaises(ValueError):self.store.begin_download(task['id'],self.authority)

    def test_cancel_after_dispatch_retains_locks_until_fixed_close_acknowledges(self):
        task_id=self.running();self.store.signal_download(task_id,'cancel',self.authority);self.store.save_download_report(task_id,self.report(task_id,'cancelled'))
        self.assertEqual(self.store.get(task_id)['status'],'needs_attention');self.assertEqual(self.count('resource_locks'),2)
        with self.assertRaises(ValueError):self.store.confirm_download_close(task_id,self.report(task_id,'cancelled'))
        request=self.store.record_download_close(task_id);self.assertEqual(request['method'],'download.close');self.assertIn('manifest',request['params'])
        self.store.confirm_download_close(task_id,self.report(task_id,'cancelled'));self.assertEqual(self.store.get(task_id)['status'],'cancelled');self.assertEqual(self.count('resource_locks'),0)

    def test_close_failure_or_wrong_binding_never_releases_locks(self):
        task_id=self.running();self.store.signal_download(task_id,'cancel',self.authority);self.store.record_download_close(task_id)
        for report in [self.report(task_id,'running'),dict(self.report(task_id,'cancelled'),request_sha256='f'*64)]:
            with self.assertRaises(ValueError):self.store.confirm_download_close(task_id,report)
        self.assertEqual(self.count('resource_locks'),2);self.assertEqual(self.store.get(task_id)['status'],'running')

    def test_cancel_is_monotonic_and_protective_when_new_download_switch_is_closed(self):
        task_id=self.running();self.state['downloads']=False;self.store.signal_download(task_id,'cancel',self.authority);self.store.signal_download(task_id,'pause',self.authority)
        self.assertEqual(self.store.download(task_id)['command'],'cancel');self.assertEqual(self.count('resource_locks'),2)

    def test_already_downloaded_close_does_not_register_asset_or_claim_files_absent(self):
        task_id=self.running();self.store.signal_download(task_id,'cancel',self.authority);self.store.record_download_close(task_id);self.store.confirm_download_close(task_id,self.report(task_id))
        self.assertEqual(self.store.get(task_id)['status'],'cancelled');self.assertEqual(self.store.download(task_id)['report']['state'],'succeeded');self.assertEqual(self.count('download_assets'),0)
        result=self.store.checkpoints(task_id)['download-result'];self.assertEqual(result['node_state'],'succeeded');self.assertIsNone(result['asset_id']);self.assertEqual(self.count('resource_locks'),0)

    def test_cached_success_does_not_register_without_fresh_verify_intent(self):
        task_id=self.running();self.store.save_download_report(task_id,self.report(task_id));self.assertEqual(self.store.get(task_id)['status'],'verifying')
        with self.assertRaises(ValueError):self.store.register_download(task_id,self.verification(task_id),self.now,self.authority)
        self.assertEqual(self.count('download_assets'),0);self.assertEqual(self.count('resource_locks'),2)

    def test_fresh_verification_registers_one_asset_and_bounded_task_result(self):
        task_id=self.running();self.store.save_download_report(task_id,self.report(task_id));request=self.store.record_download_verify(task_id,self.authority)
        self.assertEqual(request['method'],'download.verify');self.assertEqual(request['params']['expected_boot'],BOOT)
        verified=self.verification(task_id);self.store.register_download(task_id,verified,self.now,self.authority)
        self.assertEqual(self.store.get(task_id)['status'],'succeeded');self.assertEqual(self.count('resource_locks'),0);self.assertEqual(self.count('download_assets'),1)
        asset=self.store.asset(task_id);self.assertEqual(asset['manifest'],self.manifest);self.assertEqual(asset['receipt'],verified['receipt']);self.assertFalse(asset['deployable'])
        listing=self.store.assets();self.assertEqual(listing[0]['asset_id'],task_id);self.assertNotIn('receipt',listing[0]);self.assertNotIn('manifest',listing[0])
        self.assertLess(len(canonical(self.store.checkpoints(task_id)).encode()),4096)

    def reject_registration(self,change):
        task_id=self.running();self.store.save_download_report(task_id,self.report(task_id));self.store.record_download_verify(task_id,self.authority);verified=self.verification(task_id);received=self.now
        if change=='cancel':self.store.signal_download(task_id,'cancel',self.authority)
        elif change=='role':self.state['role']='operator'
        elif change=='expired':self.now=1121.
        elif change=='boot':verified['boot_id']='aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
        else:verified['receipt']['files'][0]['identity'][3]+=1
        with self.assertRaises(ValueError):self.store.register_download(task_id,verified,received,self.authority)
        self.assertEqual(self.count('download_assets'),0);self.assertEqual(self.count('resource_locks'),2)

    def test_cancel_between_verify_and_register_prevents_asset(self):self.reject_registration('cancel')
    def test_revocation_between_verify_and_register_prevents_asset(self):self.reject_registration('role')
    def test_expired_observation_between_verify_and_register_prevents_asset(self):self.reject_registration('expired')
    def test_wrong_verify_boot_prevents_asset(self):self.reject_registration('boot')
    def test_verification_receipt_differs_from_original_prevents_asset(self):self.reject_registration('receipt')

    def test_old_progress_cannot_replace_new_success_but_new_integrity_failure_is_kept(self):
        task_id=self.running();complete=self.report(task_id);complete['updated_at']=1010.;self.store.save_download_report(task_id,complete)
        old=self.report(task_id,'running');old['updated_at']=1005.;self.store.save_download_report(task_id,old)
        self.assertEqual(self.store.download(task_id)['report'],complete);self.assertEqual(self.store.get(task_id)['status'],'verifying')
        same_time=dict(old,committed_bytes=8,updated_at=1010.);self.store.save_download_report(task_id,same_time);self.assertEqual(self.store.download(task_id)['report'],complete)
        changed=dict(complete,state='needs_attention',report_revision=5,receipt=None,reason='authority_or_integrity_unconfirmed',updated_at=1011.);self.store.save_download_report(task_id,changed)
        self.assertEqual(self.store.download(task_id)['report'],changed);self.assertEqual(self.store.get(task_id)['status'],'needs_attention')

    def test_later_report_cannot_roll_back_committed_bytes(self):
        task_id=self.running();first=self.report(task_id,'running');self.store.save_download_report(task_id,first)
        with self.assertRaises(ValueError):self.store.save_download_report(task_id,dict(first,report_revision=3,committed_bytes=0,updated_at=1011.))
        self.assertEqual(self.store.download(task_id)['report'],first)

    def reject_registration_wait(self,change):
        task_id=self.running();self.store.save_download_report(task_id,self.report(task_id));self.store.record_download_verify(task_id,self.authority);verified=self.verification(task_id);received=self.now
        original=sqlite3.connect;reader=original(self.path);reader.execute('BEGIN');reader.execute('SELECT * FROM tasks').fetchall();waiting=threading.Event();result=[]
        def connect(*args,**kwargs):
            db=original(*args,**kwargs);db.set_trace_callback(lambda sql:waiting.set() if sql in ('BEGIN EXCLUSIVE','COMMIT') else None);return db
        def register():
            try:result.append(self.store.register_download(task_id,verified,received,self.authority))
            except ValueError:result.append('rejected')
        try:
            with patch('core.database.sqlite3.connect',side_effect=connect):
                thread=threading.Thread(target=register);thread.start();self.assertTrue(waiting.wait(timeout=3))
                if change=='role':self.state['role']='operator'
                elif change=='read_only':self.state['read_only']=True
                else:self.now=1121.
                reader.rollback();reader.close();reader=None;thread.join(timeout=4)
            self.assertFalse(thread.is_alive());self.assertEqual(result,['rejected']);self.assertEqual(self.count('download_assets'),0);self.assertEqual(self.count('resource_locks'),2);self.assertEqual(self.store.get(task_id)['status'],'verifying')
        finally:
            if reader is not None:reader.rollback();reader.close()

    def test_register_sql_wait_then_role_revocation_keeps_asset_private(self):self.reject_registration_wait('role')
    def test_register_sql_wait_then_readonly_keeps_asset_private(self):self.reject_registration_wait('read_only')
    def test_register_sql_wait_then_observation_expiry_keeps_asset_private(self):self.reject_registration_wait('expired')

    def test_asset_summary_listing_never_reads_full_plan_or_receipt(self):
        task_id=self.running();self.store.save_download_report(task_id,self.report(task_id));self.store.record_download_verify(task_id,self.authority);self.store.register_download(task_id,self.verification(task_id),self.now,self.authority);original=sqlite3.connect
        def authorize(action,table,column,*unused):
            if action==sqlite3.SQLITE_READ and (table,column) in {('download_assets','verification'),('download_tasks','plan')}:return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        def connect(*args,**kwargs):
            db=original(*args,**kwargs);db.set_authorizer(authorize);return db
        with patch('core.database.sqlite3.connect',side_effect=connect):summary=self.store.assets()[0]
        self.assertEqual(summary['asset_id'],task_id);self.assertEqual(summary['total_bytes'],8);self.assertNotIn('manifest',summary);self.assertNotIn('receipt',summary)

    def test_report_revision_orders_new_completion_and_integrity_failure_after_clock_rollback(self):
        task_id=self.running();first=dict(self.report(task_id,'running'),updated_at=1010.);self.store.save_download_report(task_id,first)
        completed=dict(self.report(task_id),updated_at=1005.);self.store.save_download_report(task_id,completed);self.assertEqual(self.store.get(task_id)['status'],'verifying');self.assertEqual(self.store.download(task_id)['report'],completed)
        failed=dict(completed,state='needs_attention',report_revision=5,receipt=None,reason='authority_or_integrity_unconfirmed',updated_at=1000.);self.store.save_download_report(task_id,failed)
        self.assertEqual(self.store.get(task_id)['status'],'needs_attention');self.assertEqual(self.store.download(task_id)['report'],failed)

    def test_same_report_revision_with_conflicting_content_is_rejected(self):
        task_id=self.running();first=self.report(task_id,'running');self.store.save_download_report(task_id,first)
        with self.assertRaises(ValueError):self.store.save_download_report(task_id,dict(first,updated_at=1011.))

    def test_asset_summary_migration_preserves_original_registered_asset(self):
        task_id=self.running();self.store.save_download_report(task_id,self.report(task_id));self.store.record_download_verify(task_id,self.authority);original=self.store.register_download(task_id,self.verification(task_id),self.now,self.authority)
        with self.store.connect(write=True) as db:
            db.execute('ALTER TABLE download_assets RENAME TO previous_assets')
            db.execute('CREATE TABLE download_assets(seq INTEGER PRIMARY KEY AUTOINCREMENT,task_id TEXT NOT NULL UNIQUE REFERENCES download_tasks(task_id),verification TEXT NOT NULL,registered_at REAL NOT NULL)')
            db.execute('INSERT INTO download_assets SELECT seq,task_id,verification,registered_at FROM previous_assets');db.execute('DROP TABLE previous_assets')
        reopened=DownloadStore(self.path);self.assertEqual(reopened.asset(task_id),original);self.assertEqual(reopened.assets()[0]['asset_id'],task_id)

    def test_old_signal_ack_cannot_acknowledge_a_newer_pause_intent(self):
        task_id=self.running();self.store.signal_download(task_id,'pause',self.authority);first=self.store.download(task_id)['command_id'];self.store.signal_download(task_id,'pause',self.authority);second=self.store.download(task_id)['command_id']
        self.assertNotEqual(first,second);self.store.ack_download_signal(task_id,first);self.assertFalse(self.store.download(task_id)['command_ack']);self.store.ack_download_signal(task_id,second);self.assertTrue(self.store.download(task_id)['command_ack'])
