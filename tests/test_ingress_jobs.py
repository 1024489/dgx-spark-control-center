"""初始迁移执行器及中断后只读核对；实际Node类运行，外部设备为夹具。"""
import json
import subprocess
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
