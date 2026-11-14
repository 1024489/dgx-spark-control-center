"""初始迁移执行器及中断后只读核对；实际Node类运行，外部设备为夹具。"""
import json
import subprocess
import sqlite3
import threading
import unittest
from unittest.mock import patch

import test_ingress_tasks as fixture


class IngressJobTests(unittest.TestCase):
    def setUp(self):
        self.f=fixture.IngressTaskTests();self.f.setUp();self.addCleanup(self.f.doCleanups);self.stopped=False
        from controller.ingress_tasks import IngressJobs
        self.jobs=IngressJobs(self.f.store,self.f.f.transport,self.f.authority,stopping=lambda:self.stopped)
    def submit(self):
        self.f.plan=self.jobs.preview('admin');self.f.task=self.f.submit(self.f.plan);return self.f.task
    def methods(self):return [v['method'] for v in self.f.f.remote_calls if v['method'].startswith('ingress.migration.') and not v['method'].endswith(('.find','.status'))]
    def perform(self):
        return self.jobs.run(self.f.task['id'])
    def lose(self,method):
        original=self.f.f.transport.runner;lost=[]
        def runner(command,**kwargs):
            result=original(command,**kwargs)
            if json.loads(kwargs['input'])['method']==method and not lost:lost.append(True);raise subprocess.TimeoutExpired(command,kwargs['timeout'])
            return result
        self.f.f.transport.runner=runner;return original
    def test_run_prepares_applies_then_independently_queries_actual_group(self):
        task=self.submit();value=self.perform();self.assertEqual(value['status'],'succeeded');self.assertEqual(value['id'],task['id'])
        self.assertEqual(self.methods(),['ingress.migration.prepare','ingress.migration.apply']);self.assertEqual(self.f.locks(),[])
        self.assertEqual(self.f.f.remote_calls[-1]['method'],'ingress.migration.find')
        before=len(self.f.f.remote_calls);self.assertEqual(self.perform(),value);self.assertEqual(len(self.f.f.remote_calls),before)
    def test_lost_apply_reply_reconciles_when_gate_closed_without_resending(self):
        self.submit();original=self.lose('ingress.migration.apply')
        with self.assertRaises(subprocess.TimeoutExpired):self.perform()
        self.assertEqual(self.f.store.get(self.f.task['id'])['status'],'needs_attention');self.assertEqual(len(self.f.locks()),2)
        self.f.f.transport.runner=original;self.f.f.control['ingress_migration']=False;self.f.f.write('control.json',self.f.f.control);self.f.permissions.update(ingress_migration=False,execution_ready=False)
        value=self.jobs.reconcile(self.f.task['id']);self.assertEqual(value['status'],'succeeded');self.assertEqual(self.f.locks(),[])
        self.assertEqual(self.methods(),['ingress.migration.prepare','ingress.migration.apply'])
    def test_lost_prepare_reply_only_queries_and_preserves_locks_without_auto_apply(self):
        self.submit();original=self.lose('ingress.migration.prepare')
        with self.assertRaises(subprocess.TimeoutExpired):self.perform()
        self.f.f.transport.runner=original;value=self.jobs.reconcile(self.f.task['id'])
        self.assertEqual(value['status'],'needs_attention');self.assertEqual(self.methods(),['ingress.migration.prepare']);self.assertEqual(len(self.f.locks()),2)
    def test_source_drift_before_intent_fails_without_node_write_and_releases_locks(self):
        self.submit();path=self.f.f.m.fixture.paths['qwen'];path.write_bytes(path.read_bytes()+b'# changed\n')
        with self.assertRaises(ValueError):self.perform()
        self.assertEqual(self.f.store.get(self.f.task['id'])['status'],'failed');self.assertEqual(self.methods(),[]);self.assertEqual(self.f.locks(),[])
    def test_shutdown_before_start_preserves_queue_and_never_claims_or_sends(self):
        self.submit();self.stopped=True;self.assertEqual(self.perform()['status'],'queued');self.assertEqual(self.methods(),[]);self.assertEqual(self.f.locks(),[])
    def test_shutdown_after_intent_keeps_unknown_original_instead_of_replaying(self):
        self.submit();original=self.f.store.new_command
        def allocated(*args,**kwargs):value=original(*args,**kwargs);self.stopped=True;return value
        with patch.object(self.f.store,'new_command',side_effect=allocated),self.assertRaises(ValueError):self.perform()
        self.assertEqual(self.methods(),[]);self.assertEqual(len(self.f.locks()),2)
        self.stopped=False;self.assertEqual(self.jobs.reconcile(self.f.task['id'])['status'],'needs_attention');self.assertEqual(self.methods(),[])
    def test_failed_result_commit_after_real_apply_is_resolved_by_readonly_query(self):
        self.submit();original=self.f.store.observe
        def observe(task_id,value,authority):
            if value['command']['operation']=='apply':raise OSError('夹具回执落库失败')
            return original(task_id,value,authority)
        with patch.object(self.f.store,'observe',side_effect=observe),self.assertRaises(OSError):self.perform()
        self.assertEqual(self.f.store.get(self.f.task['id'])['status'],'needs_attention');self.assertEqual(len(self.f.locks()),2)
        self.assertEqual(self.jobs.reconcile(self.f.task['id'])['status'],'succeeded');self.assertEqual(self.methods(),['ingress.migration.prepare','ingress.migration.apply'])
    def test_new_rollback_job_keeps_original_migration_and_allocates_next_global_revision(self):
        self.submit();self.perform();original=self.f.plan['migration_id']
        self.f.plan=self.jobs.preview('admin',direction='rollback');self.assertEqual(self.f.plan['migration_id'],original)
        self.f.task=self.f.submit(self.f.plan,key='rollback-job');value=self.perform();self.assertEqual(value['status'],'rolled_back')
        self.assertEqual(self.f.store.origin(self.f.spec['node_id'],self.f.spec['generation'])['last_revision'],3);self.assertEqual(self.f.locks(),[])
    def test_cancellation_after_prepare_prevents_apply_and_does_not_unlock_unknown_group(self):
        self.submit();original=self.f.store.observe
        def observe(task_id,value,authority):
            result=original(task_id,value,authority)
            if value['command']['operation']=='prepare':self.f.store.request_cancel(task_id,'admin',authority)
            return result
        with patch.object(self.f.store,'observe',side_effect=observe),self.assertRaises(ValueError):self.perform()
        self.assertEqual(self.methods(),['ingress.migration.prepare']);self.assertEqual(self.f.store.get(self.f.task['id'])['status'],'needs_attention');self.assertEqual(len(self.f.locks()),2)

    def test_reconcile_does_not_touch_a_queue_that_has_not_started(self):
        task=self.submit();before=len(self.f.f.remote_calls)
        self.assertEqual(self.jobs.reconcile(task['id']),task);self.assertEqual(len(self.f.f.remote_calls),before);self.assertEqual(self.f.locks(),[])

    def test_stop_during_real_sql_admission_wait_never_reaches_node_write(self):
        self.submit();entered=threading.Event();go=threading.Event();waiting=threading.Event();errors=[];original=sqlite3.connect;admit=self.f.store.admit
        locker=original(self.f.store.path,isolation_level=None)
        def gate(*args,**kwargs):
            entered.set()
            if not go.wait(3):raise AssertionError('准入挂闸未释放')
            return admit(*args,**kwargs)
        def connect(*args,**kwargs):
            db=original(*args,**kwargs);db.set_trace_callback(lambda sql:waiting.set() if entered.is_set() and sql=='BEGIN EXCLUSIVE' else None);return db
        def perform():
            try:self.perform()
            except Exception as error:errors.append(error)
        try:
            with patch.object(self.f.store,'admit',side_effect=gate),patch('core.database.sqlite3.connect',side_effect=connect):
                thread=threading.Thread(target=perform);thread.start();self.assertTrue(entered.wait(3));locker.execute('BEGIN IMMEDIATE');go.set();self.assertTrue(waiting.wait(2));self.stopped=True;locker.rollback();thread.join(3)
            self.assertFalse(thread.is_alive());self.assertTrue(errors);self.assertEqual(self.methods(),[]);self.assertEqual(len(self.f.locks()),2)
        finally:go.set();locker.rollback();locker.close();thread.join(3)

    def test_stop_from_admission_authority_is_rechecked_before_network_write(self):
        self.submit();authority=self.jobs.authority;admit=self.f.store.admit;inside=[False]
        def current(actor):
            value=authority(actor)
            if inside[0]:self.stopped=True
            return value
        def gate(*args,**kwargs):inside[0]=True;return admit(*args,**kwargs)
        self.jobs.authority=current
        with patch.object(self.f.store,'admit',side_effect=gate),self.assertRaises(ValueError):self.perform()
        self.assertEqual(self.methods(),[]);self.assertEqual(len(self.f.locks()),2)

    def test_losing_concurrent_run_never_cleans_the_winners_state_or_locks(self):
        task=self.submit();barrier=threading.Barrier(2);catalog_entered=threading.Event();release=threading.Event();loser_done=threading.Event();errors=[];results=[]
        get=self.f.store.get;catalog=self.f.f.transport.catalog;seen=set();mutex=threading.Lock()
        def snapshot(task_id):
            value=get(task_id);name=threading.current_thread().name
            with mutex:first=name in ('migration-a','migration-b') and name not in seen;seen.add(name)
            if first:barrier.wait(3)
            return value
        def gated(*args,**kwargs):
            if kwargs.get('write'):
                catalog_entered.set()
                if not release.wait(3):raise AssertionError('赢家挂闸未释放')
            return catalog(*args,**kwargs)
        def perform():
            try:results.append(self.perform())
            except Exception as error:errors.append(error)
            finally:loser_done.set()
        threads=[threading.Thread(target=perform,name=name) for name in ('migration-a','migration-b')]
        try:
            with patch.object(self.f.store,'get',side_effect=snapshot),patch.object(self.f.f.transport,'catalog',side_effect=gated):
                for thread in threads:thread.start()
                self.assertTrue(catalog_entered.wait(3));self.assertTrue(loser_done.wait(3))
                self.assertEqual(get(task['id'])['status'],'checking');self.assertEqual(len(self.f.locks()),2);release.set()
                for thread in threads:thread.join(4)
            self.assertTrue(all(not thread.is_alive() for thread in threads));self.assertEqual(len(errors),1);self.assertEqual(len(results),1);self.assertEqual(results[0]['status'],'succeeded')
            self.assertEqual(self.methods(),['ingress.migration.prepare','ingress.migration.apply'])
        finally:
            release.set()
            for thread in threads:thread.join(4)

    def test_unsent_source_drift_can_be_freshly_confirmed_without_rewriting_failed_history(self):
        first=self.submit();old=self.f.plan;self.f.f.m.fixture.paths['qwen'].touch()
        with self.assertRaises(ValueError):self.perform()
        before=json.dumps(self.f.store.checkpoints(first['id']),sort_keys=True)
        replacement=self.jobs.preview('admin');self.assertNotEqual(replacement['spec']['source_sha256'],old['spec']['source_sha256'])
        self.assertEqual(self.f.store.origin(self.f.spec['node_id'],self.f.spec['generation'])['spec']['source_sha256'],old['spec']['source_sha256'])
        self.f.plan=replacement;self.f.task=self.f.submit(replacement,key='freshly-confirmed');self.assertEqual(self.perform()['status'],'succeeded')
        self.assertEqual(json.dumps(self.f.store.checkpoints(first['id']),sort_keys=True),before)
        with self.f.store.connect() as db:
            _,historical,_=self.f.store.task_plan(db,first['id']);self.assertEqual(historical['spec']['source_sha256'],old['spec']['source_sha256'])

    def test_after_real_rollback_apply_reuses_backup_and_cannot_rebase_an_issued_origin(self):
        self.submit();self.perform();origin=self.f.plan['migration_id'];backup=self.f.f.m.plan_path.read_bytes()
        self.f.plan=self.jobs.preview('admin',direction='rollback');self.f.task=self.f.submit(self.f.plan,key='real-rollback');self.perform()
        fresh=self.f.f.transport.catalog();self.assertNotEqual(fresh['source_sha256'],self.f.plan['spec']['source_sha256'])
        with self.assertRaises(ValueError):self.f.store.create_preview('admin',fresh,self.f.authority,migration_id=origin)
        self.f.plan=self.jobs.preview('admin');self.f.task=self.f.submit(self.f.plan,key='apply-original-again');self.assertEqual(self.perform()['status'],'succeeded')
        self.assertEqual(self.f.f.m.plan_path.read_bytes(),backup);self.assertEqual(self.f.store.origin(self.f.spec['node_id'],self.f.spec['generation'])['last_revision'],4)
        self.assertEqual(self.methods(),['ingress.migration.prepare','ingress.migration.apply','ingress.migration.rollback','ingress.migration.apply'])
