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
