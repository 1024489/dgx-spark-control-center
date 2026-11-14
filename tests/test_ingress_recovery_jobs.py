"""显式恢复执行、迟到屏障和中断只读核对；运行实际Node类，设备为夹具。"""
import json
import subprocess
import threading
import unittest
from unittest.mock import patch

import test_ingress_tasks as fixture


class IngressRecoveryJobTests(unittest.TestCase):
    def setUp(self):
        self.f=fixture.IngressTaskTests();self.f.setUp();self.addCleanup(self.f.doCleanups);self.stopped=False
        from controller.ingress_tasks import IngressRecoveryStore,IngressRecoveryJobs
        self.store=IngressRecoveryStore(self.f.store.path,clock=lambda:self.f.now[0]);self.f.store=self.store
        self.jobs=IngressRecoveryJobs(self.store,self.f.f.transport,self.f.authority,stopping=lambda:self.stopped)
    def primary(self,prepared=True):
        self.f.start()
        if prepared:self.f.send('prepare')
        else:self.original_command=self.store.new_command(self.f.task['id'],'prepare',self.f.plan['current_boot'],self.f.authority)
        self.store.attention(self.f.task['id'])
    def request(self,direction='apply',key='recovery'):
        self.plan=self.jobs.recovery_preview('admin',self.f.task['id'],direction=direction)
        self.ticket=self.store.submit_recovery('admin',key,{k:self.plan[k] for k in ('preview_id','plan_sha256','control_generation')},self.f.authority);return self.ticket
    def writes(self):return [v for v in self.f.f.remote_calls if v['method'] in ('ingress.migration.prepare','ingress.migration.apply','ingress.migration.rollback')]
    def lose(self,method):
        original=self.f.f.transport.runner;lost=[]
        def runner(command,**kwargs):
            value=original(command,**kwargs)
            if json.loads(kwargs['input'])['method']==method and not lost:lost.append(True);raise subprocess.TimeoutExpired(command,kwargs['timeout'])
            return value
        self.f.f.transport.runner=runner;return original
    def test_explicit_continue_runs_new_ordered_apply_and_finishes_original(self):
        self.primary();self.request();result=self.jobs.run_recovery(self.ticket['id'])
        self.assertEqual(result['status'],'succeeded');self.assertEqual(self.store.get(self.f.task['id'])['status'],'succeeded');self.assertEqual(self.f.locks(),[])
        self.assertEqual([v['method'] for v in self.writes()],['ingress.migration.prepare','ingress.migration.apply'])
        before=len(self.f.f.remote_calls);self.assertEqual(self.jobs.run_recovery(self.ticket['id']),result);self.assertEqual(len(self.f.f.remote_calls),before)
    def test_unprepared_explicit_rollback_fences_late_original_prepare(self):
        self.primary(False);self.request('rollback');self.jobs.run_recovery(self.ticket['id'])
        self.assertEqual(self.store.get(self.f.task['id'])['status'],'cancelled');self.assertEqual(self.f.locks(),[])
        self.assertEqual(self.writes()[-1]['params']['command_revision'],2);self.assertIsNone(self.writes()[-1]['params']['plan_sha256'])
        args={k:v for k,v in self.original_command.items() if k!='operation'}
        response=self.f.f.runner([],input=json.dumps(dict(version=1,id='late',method='ingress.migration.prepare',params=args)))
        self.assertFalse(json.loads(response.stdout)['ok']);self.assertFalse(self.f.f.m.plan_path.exists())
    def test_unprepared_explicit_continue_prepares_then_applies_with_higher_revisions(self):
        self.primary(False);self.request();self.jobs.run_recovery(self.ticket['id'])
        self.assertEqual([v['params']['command_revision'] for v in self.writes()],[2,3]);self.assertEqual(self.store.get(self.f.task['id'])['status'],'succeeded')
    def test_lost_apply_only_queries_after_gate_closed_without_resend(self):
        self.primary();self.request();original=self.lose('ingress.migration.apply')
        with self.assertRaises(subprocess.TimeoutExpired):self.jobs.run_recovery(self.ticket['id'])
        self.f.f.transport.runner=original;self.f.f.control['ingress_migration']=False;self.f.f.write('control.json',self.f.f.control);self.f.permissions.update(ingress_migration=False,execution_ready=False)
        before=len(self.writes());self.assertEqual(self.jobs.reconcile_recovery(self.ticket['id'])['status'],'succeeded');self.assertEqual(len(self.writes()),before);self.assertEqual(self.f.locks(),[])
    def test_lost_prepare_never_auto_applies_during_reconcile_or_restart(self):
        self.primary(False);self.request();original=self.lose('ingress.migration.prepare')
        with self.assertRaises(subprocess.TimeoutExpired):self.jobs.run_recovery(self.ticket['id'])
        self.f.f.transport.runner=original;before=len(self.writes());self.store.reconcile_interrupted()
        self.assertEqual(self.jobs.reconcile_recovery(self.ticket['id'])['status'],'needs_attention')
        with self.assertRaises(ValueError):self.jobs.run_recovery(self.ticket['id'])
        self.assertEqual(len(self.writes()),before);self.assertEqual(len(self.f.locks()),2)
    def test_stop_after_intent_blocks_network_and_retains_original_locks(self):
        self.primary();self.request();original=self.store.new_recovery_command;before=len(self.writes())
        def allocate(*args,**kwargs):value=original(*args,**kwargs);self.stopped=True;return value
        with patch.object(self.store,'new_recovery_command',side_effect=allocate),self.assertRaises(ValueError):self.jobs.run_recovery(self.ticket['id'])
        self.assertEqual(len(self.writes()),before);self.assertEqual(len(self.f.locks()),2)
    def test_stop_during_sql_admission_is_rechecked_before_network(self):
        self.primary();self.request();original=self.store.admit_recovery;before=len(self.writes())
        def admit(*args,**kwargs):value=original(*args,**kwargs);self.stopped=True;return value
        with patch.object(self.store,'admit_recovery',side_effect=admit),self.assertRaises(ValueError):self.jobs.run_recovery(self.ticket['id'])
        self.assertEqual(len(self.writes()),before);self.assertEqual(len(self.f.locks()),2)
    def test_explicit_new_confirmation_can_acknowledge_completed_cancelled_request(self):
        self.primary();self.request();original=self.lose('ingress.migration.apply')
        with self.assertRaises(subprocess.TimeoutExpired):self.jobs.run_recovery(self.ticket['id'])
        self.f.f.transport.runner=original;old=self.ticket;self.store.cancel_recovery(old['id'],'admin',self.f.authority);before=len(self.writes())
        self.request(key='confirm-complete');self.jobs.run_recovery(self.ticket['id'])
        self.assertEqual(len(self.writes()),before);self.assertEqual(self.store.get(old['id'])['status'],'needs_attention');self.assertEqual(self.store.get(self.f.task['id'])['status'],'succeeded')
    def test_late_original_prepare_after_null_confirmation_requires_new_preview(self):
        self.primary(False);self.request('rollback');command=self.original_command
        self.f.f.transport.exchange('prepare',self.f.spec,self.f.plan['migration_id'],current_boot=command['expected_boot'],command_revision=command['command_revision'],command_key=command['command_key'])
        before=len(self.writes())
        with self.assertRaises(ValueError):self.jobs.run_recovery(self.ticket['id'])
        self.assertEqual(len(self.writes()),before);self.assertEqual(len(self.f.locks()),2)
        self.request('rollback',key='confirmed-plan');self.jobs.run_recovery(self.ticket['id']);self.assertEqual(self.store.get(self.f.task['id'])['status'],'rolled_back')
    def test_queued_or_superseded_recovery_reconcile_sends_nothing(self):
        self.primary();self.request();first=self.ticket;before=len(self.f.f.remote_calls)
        self.assertEqual(self.jobs.reconcile_recovery(first['id']),first);self.assertEqual(len(self.f.f.remote_calls),before)
        self.store.claim_recovery(first['id'],self.f.authority);self.store.reconcile_interrupted();self.request('rollback',key='new');before=len(self.f.f.remote_calls)
        self.assertEqual(self.jobs.reconcile_recovery(first['id'])['status'],'needs_attention');self.assertEqual(len(self.f.f.remote_calls),before)
    def test_two_run_callers_cannot_let_loser_mark_winner_interrupted(self):
        self.primary();self.request();barrier=threading.Barrier(2);entered=threading.Event();release=threading.Event();loser=threading.Event();get=self.store.get;exchange=self.f.f.transport.exchange;seen=set();mutex=threading.Lock();results=[];errors=[]
        def snapshot(task_id):
            result=get(task_id);name=threading.current_thread().name
            with mutex:first=name in ('recover-a','recover-b') and name not in seen;seen.add(name)
            if first:barrier.wait(3)
            return result
        def gate(operation,*args,**kwargs):
            if operation=='find':
                entered.set()
                if not release.wait(3):raise AssertionError('赢家挂闸未释放')
            return exchange(operation,*args,**kwargs)
        def run():
            try:results.append(self.jobs.run_recovery(self.ticket['id']))
            except Exception as error:errors.append(error)
            finally:loser.set()
        threads=[threading.Thread(target=run,name=n) for n in ('recover-a','recover-b')]
        try:
            with patch.object(self.store,'get',side_effect=snapshot),patch.object(self.f.f.transport,'exchange',side_effect=gate):
                for thread in threads:thread.start()
                self.assertTrue(entered.wait(3));self.assertTrue(loser.wait(3));self.assertEqual(get(self.ticket['id'])['status'],'running');release.set()
                for thread in threads:thread.join(4)
            self.assertTrue(all(not t.is_alive() for t in threads));self.assertEqual(len(errors),1);self.assertEqual(len(results),1);self.assertEqual(results[0]['status'],'succeeded')
        finally:
            release.set()
            for thread in threads:thread.join(4)
