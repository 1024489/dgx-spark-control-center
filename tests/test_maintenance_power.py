"""原维护电源执行、部分失败取消及恢复；设备和电源全部为夹具。"""
import copy
import hashlib
import json
import subprocess
import sqlite3
import threading
import time
import unittest
from unittest.mock import patch
from controller.errors import UnconfirmedNodeAction
from controller.maintenance_drain import MaintenanceDrainAdapter
import test_maintenance_preparation as preparation


class MaintenancePowerTests(unittest.TestCase):
    write=preparation.PreparedServicesTests.write
    description=preparation.PreparedServicesTests.description
    call=preparation.PreparedServicesTests.call
    receipt=preparation.PreparedServicesTests.receipt
    authority=preparation.PreparedServicesTests.authority
    def setUp(self):
        self.power_effects=[];self.power_values={};self.reject_node=None;self.unknown_node=None;self.lose_node=None;self.cancel_fail=set();self.elapsed=None;self.power_times=[]
        preparation.PreparedServicesTests.setUp(self)
        from controller.maintenance_power import MaintenancePower
        self.executor=MaintenancePower(self.service,self.authority)
    def runner(self,command,**kwargs):
        request=json.loads(kwargs['input']);method=request['method'];p=request['params']
        if method not in ('power.schedule','power.status','power.cancel'):return preparation.PreparedServicesTests.runner(self,command,**kwargs)
        self.calls.append((p['node_id'],request,kwargs));node=p['node_id'];action=p['action_id']
        self.power_times.append((node,method,self.elapsed,kwargs['timeout']))
        if method=='power.schedule':
            self.power_effects.append((node,method));now=time.time();phase='rejected' if self.reject_node==node else 'unconfirmed' if self.unknown_node==node else 'arranged'
            self.power_values[action]=dict(p,protocol_version=1,phase=phase,unit='spark-maint-'+hashlib.sha256((node+':'+action).encode()).hexdigest(),created_at=now,not_before=now+60,cancel_before=now+55,current_boot=p['expected_boot'],execution_revoked=False,timer_stop_confirmed=False,power_confirmed=False,business_verified=False)
            if self.lose_node==node:
                if self.elapsed is not None:self.elapsed+=kwargs['timeout']
                raise subprocess.TimeoutExpired(command,kwargs['timeout'])
        elif method=='power.cancel':
            self.power_effects.append((node,method))
            if node in self.cancel_fail:
                if self.elapsed is not None:self.elapsed+=kwargs['timeout']
                raise subprocess.TimeoutExpired(command,kwargs['timeout'])
            if action not in self.power_values:
                now=time.time();self.power_values[action]=dict(p,protocol_version=1,phase='cancelled',unit='spark-maint-'+hashlib.sha256((node+':'+action).encode()).hexdigest(),created_at=now,not_before=now+60,cancel_before=now+55,current_boot=p['expected_boot'],execution_revoked=True,timer_stop_confirmed=True,power_confirmed=False,business_verified=False)
            else:self.power_values[action].update(phase='cancelled',execution_revoked=True,timer_stop_confirmed=True)
        result=copy.deepcopy(self.power_values[action]);self.after(node,method)
        return subprocess.CompletedProcess(command,0,json.dumps(dict(version=1,id=request['id'],ok=True,result=result)),'')
    def perform(self,method='execute',*args):
        def adapter(*a,**kw):return MaintenanceDrainAdapter(*a,sleep=lambda _:None,poll_interval=0,drain_timeout=.05,load_timeout=.05,**kw)
        with patch.object(self.service.fleet,'collect',side_effect=lambda nodes,**kw:self.reader.collect(nodes)),patch('controller.maintenance_preparation.MaintenanceDrainAdapter',side_effect=adapter):return getattr(self.executor,method)(self.task['id'],*args)
    def both(self):
        result=self.call(params=dict(action='reboot',nodes=['head','worker'],registry_revision=1));self.assertTrue(result['ok'],result);self.plan=result['result'];self.task=self.service.maintenance_store.submit_maintenance('uid:501','both',{k:self.plan[k] for k in ('preview_id','plan_sha256','control_generation')},self.authority)
    def locks(self):
        with self.service.tasks.connect() as db:return db.execute('SELECT resource FROM resource_locks WHERE task_id=?',(self.task['id'],)).fetchall()
    def test_successful_arrangement_is_verifying_with_locks_and_no_power_or_business_success(self):
        result=self.perform();self.assertEqual(self.power_effects,[('worker','power.schedule')]);self.assertEqual(self.service.tasks.get(self.task['id'])['status'],'verifying');self.assertTrue(self.locks())
        self.assertEqual(result['scope'],'power_arrangements_only');self.assertFalse(result['power_confirmed']);self.assertFalse(result['business_verified']);self.assertFalse(result['services_restored'])
        self.assertLess(self.effects.index(('worker','auxiliary_stop','')),len(self.effects));self.assertFalse(any(op in ('start','open') for _,op,_ in self.effects))
    def test_two_nodes_are_arranged_worker_then_coordinator(self):
        self.both();self.perform();self.assertEqual(self.power_effects,[('worker','power.schedule'),('head','power.schedule')])
    def test_second_node_unknown_cancels_both_originals_without_repeating_schedule(self):
        self.both();self.unknown_node='head'
        with self.assertRaises(UnconfirmedNodeAction):self.perform()
        self.assertEqual(self.power_effects,[('worker','power.schedule'),('head','power.schedule'),('worker','power.cancel'),('head','power.cancel')]);self.assertEqual(self.service.tasks.get(self.task['id'])['status'],'cancelled');self.assertFalse(self.locks())
        self.assertTrue(self.service.tasks.checkpoints(self.task['id'])['maintenance-result']['service_recovery_required'])
    def test_lost_first_arrangement_reply_cancels_original_and_never_arranges_head(self):
        self.both();self.lose_node='worker'
        with self.assertRaises(UnconfirmedNodeAction):self.perform()
        self.assertEqual(self.power_effects,[('worker','power.schedule'),('worker','power.cancel')]);self.assertEqual(self.service.tasks.get(self.task['id'])['status'],'cancelled')
    def test_one_failed_cancel_does_not_skip_other_node_and_keeps_all_locks(self):
        self.both();self.unknown_node='head';self.cancel_fail={'head'}
        with self.assertRaises(UnconfirmedNodeAction):self.perform()
        self.assertEqual(self.power_effects[-2:],[('worker','power.cancel'),('head','power.cancel')]);self.assertEqual(self.service.tasks.get(self.task['id'])['status'],'needs_attention');self.assertTrue(self.locks())
    def test_rejected_original_is_already_closed_and_only_arranged_worker_needs_cancel(self):
        self.both();self.reject_node='head'
        with self.assertRaises(UnconfirmedNodeAction):self.perform()
        self.assertEqual(self.power_effects,[('worker','power.schedule'),('head','power.schedule'),('worker','power.cancel')]);self.assertEqual(self.service.tasks.get(self.task['id'])['status'],'cancelled');self.assertFalse(self.locks())
    def test_reopen_reconciles_original_status_without_preparation_or_schedule_replay(self):
        self.perform();before=list(self.effects);self.service.tasks.reconcile_interrupted();self.control['power_maintenance']=False;self.write('control.json',self.control)
        value=self.perform('reconcile');self.assertEqual(value['nodes']['worker']['phase'],'arranged');self.assertEqual(self.effects,before);self.assertEqual(self.power_effects,[('worker','power.schedule')]);self.assertTrue(self.locks());self.assertFalse(value['power_confirmed'])
        with self.assertRaises(ValueError):self.perform()
        self.assertEqual(self.effects,before)
    def test_cancel_after_closure_uses_original_and_does_not_restore_services(self):
        self.perform();self.control['power_maintenance']=False;self.write('control.json',self.control);self.perform('cancel','uid:501')
        self.assertEqual(self.power_effects,[('worker','power.schedule'),('worker','power.cancel')]);self.assertFalse(self.locks());self.assertFalse(self.service.tasks.checkpoints(self.task['id'])['maintenance-result']['services_restored'])
    def test_revoke_actor_during_last_power_handshake_prevents_schedule_but_safety_cancel_still_runs(self):
        def revoke(node,method):
            if method=='power.describe' and 'maintenance-intent:worker' in self.service.tasks.checkpoints(self.task['id']):self.actor_role='viewer'
        self.after=revoke
        with self.assertRaises(UnconfirmedNodeAction):self.perform()
        self.assertEqual(self.power_effects,[('worker','power.cancel')]);self.assertTrue(self.locks());self.assertEqual(self.service.tasks.get(self.task['id'])['status'],'needs_attention')
    def test_unknown_service_preparation_never_arranges_power_or_releases_locks(self):
        self.lost='vector_block'
        with self.assertRaises(UnconfirmedNodeAction):self.perform()
        self.assertEqual(self.power_effects,[]);self.assertTrue(self.locks());self.assertEqual(self.service.tasks.get(self.task['id'])['status'],'needs_attention')
    def test_local_abort_update_failure_still_cancels_every_persisted_original(self):
        self.both();self.unknown_node='head'
        def break_update(node,method):
            if method=='power.schedule' and node=='head':
                with self.service.tasks.connect(write=True) as db:db.execute("CREATE TRIGGER reject_abort BEFORE UPDATE ON tasks BEGIN SELECT RAISE(ABORT,'fixture update unavailable'); END")
        self.after=break_update
        with self.assertRaises((UnconfirmedNodeAction,sqlite3.DatabaseError)):self.perform()
        self.assertEqual(self.power_effects[-2:],[('worker','power.cancel'),('head','power.cancel')]);self.assertTrue(self.locks());self.assertNotEqual(self.service.tasks.get(self.task['id'])['status'],'cancelled')
    def test_final_cancel_waits_for_sql_readers_before_current_admin_check(self):
        self.perform();self.service.maintenance_store.request_cancel(self.task['id'],'uid:501',self.authority)
        original=self.service.tasks.checkpoints(self.task['id'])['maintenance-intent:worker']['request']['params'];value=self.power_values[original['action_id']];value.update(phase='cancelled',execution_revoked=True,timer_stop_confirmed=True);self.service.maintenance_store.record_power_result(self.task['id'],'worker',value)
        blocker=sqlite3.connect(self.service.tasks.path);blocker.execute('BEGIN');blocker.execute('SELECT * FROM tasks').fetchall();started=threading.Event();errors=[]
        def finish():
            started.set()
            try:self.service.maintenance_store.finish_cancel(self.task['id'],'uid:501',self.authority)
            except Exception as error:errors.append(error)
        thread=threading.Thread(target=finish);thread.start()
        try:self.assertTrue(started.wait(2));time.sleep(.08);self.assertTrue(thread.is_alive());self.actor_role='viewer'
        finally:blocker.rollback();blocker.close();thread.join(3)
        self.assertFalse(thread.is_alive());self.assertTrue(errors);self.assertTrue(self.locks());self.assertNotEqual(self.service.tasks.get(self.task['id'])['status'],'cancelled')
    def test_request_cancel_waits_for_sql_readers_before_current_admin_check(self):
        self.perform();blocker=sqlite3.connect(self.service.tasks.path);blocker.execute('BEGIN');blocker.execute('SELECT * FROM tasks').fetchall();started=threading.Event();errors=[]
        def cancel():
            started.set()
            try:self.service.maintenance_store.request_cancel(self.task['id'],'uid:501',self.authority)
            except Exception as error:errors.append(error)
        thread=threading.Thread(target=cancel);thread.start()
        try:self.assertTrue(started.wait(2));time.sleep(.08);self.assertTrue(thread.is_alive());self.actor_role='viewer'
        finally:blocker.rollback();blocker.close();thread.join(3)
        self.assertFalse(thread.is_alive());self.assertTrue(errors);self.assertFalse(self.service.tasks.cancel_requested(self.task['id']))
    def test_slow_second_arrangement_is_bounded_and_cancelled_before_first_timer_deadline(self):
        self.both();self.lose_node='head';self.elapsed=0.;start=time.time()
        with patch('time.monotonic',side_effect=lambda:self.elapsed),patch('time.time',side_effect=lambda:start+self.elapsed):
            with self.assertRaises(UnconfirmedNodeAction):self.perform()
        self.assertLess(self.elapsed,40);self.assertTrue(all(timeout<=10 for _,_,_,timeout in self.power_times));self.assertEqual(self.power_effects[-2:],[('worker','power.cancel'),('head','power.cancel')])
    def test_one_slow_cancel_keeps_other_original_within_shared_budget(self):
        self.both();self.unknown_node='head';self.cancel_fail={'worker'};self.elapsed=0.;start=time.time()
        with patch('time.monotonic',side_effect=lambda:self.elapsed),patch('time.time',side_effect=lambda:start+self.elapsed):
            with self.assertRaises(UnconfirmedNodeAction):self.perform()
        self.assertLessEqual(self.elapsed,20);self.assertEqual(self.power_effects[-2:],[('worker','power.cancel'),('head','power.cancel')]);self.assertTrue(self.locks())
    def test_exclusive_database_failure_does_not_prevent_cached_original_cancellations(self):
        self.both();self.unknown_node='head';blocker=sqlite3.connect(self.service.tasks.path);connect=sqlite3.connect
        def block(node,method):
            if method=='power.schedule' and node=='head':blocker.execute('BEGIN EXCLUSIVE')
        def fast_connect(*args,**kwargs):
            kwargs['timeout']=.03;return connect(*args,**kwargs)
        self.after=block
        try:
            with patch('core.database.sqlite3.connect',side_effect=fast_connect),self.assertRaises((sqlite3.Error,UnconfirmedNodeAction)):self.perform()
            self.assertEqual(self.power_effects[-2:],[('worker','power.cancel'),('head','power.cancel')])
        finally:blocker.rollback();blocker.close()
        self.assertTrue(self.locks());self.assertNotEqual(self.service.tasks.get(self.task['id'])['status'],'cancelled')
    def test_sql_waits_cannot_artificially_exhaust_still_open_second_timer_budget(self):
        self.both();self.elapsed=0.;start=time.time();self.cancel_fail={'worker'}
        def delay(node,method):
            if method=='power.schedule':self.elapsed+=9.9
        def sql_wait(*args):
            self.elapsed+=5;raise sqlite3.OperationalError('fixture SQL wait expired')
        self.after=delay
        with patch('time.monotonic',side_effect=lambda:self.elapsed),patch('time.time',side_effect=lambda:start+self.elapsed),patch.object(self.service.maintenance_store,'record_arrangements',side_effect=sql_wait),patch.object(self.service.maintenance_store,'abort_arrangements',side_effect=sql_wait),self.assertRaises(UnconfirmedNodeAction):self.perform()
        second=[r for r in self.power_times if r[0]=='head' and r[1]=='power.cancel'];self.assertTrue(second);self.assertGreaterEqual(second[0][3],2);self.assertTrue(self.locks())
    def test_admin_cancel_keeps_snapshot_when_database_becomes_exclusive_before_request(self):
        self.perform();blocker=sqlite3.connect(self.service.tasks.path);connect=sqlite3.connect;request=self.service.maintenance_store.request_cancel
        def blocked_request(*args):blocker.execute('BEGIN EXCLUSIVE');return request(*args)
        def fast_connect(*args,**kwargs):kwargs['timeout']=.03;return connect(*args,**kwargs)
        try:
            with patch.object(self.service.maintenance_store,'request_cancel',side_effect=blocked_request),patch('core.database.sqlite3.connect',side_effect=fast_connect),self.assertRaises((sqlite3.Error,UnconfirmedNodeAction)):self.perform('cancel','uid:501')
            self.assertEqual(self.power_effects,[('worker','power.schedule'),('worker','power.cancel')])
        finally:blocker.rollback();blocker.close()
        self.assertTrue(self.locks());self.assertNotEqual(self.service.tasks.get(self.task['id'])['status'],'cancelled')
    def test_expired_timer_window_and_closed_switch_still_allow_original_cancel_fence(self):
        self.perform();self.control['power_maintenance']=False;self.write('control.json',self.control);later=time.time()+120
        with patch('time.time',return_value=later):self.perform('cancel','uid:501')
        self.assertEqual(self.power_effects,[('worker','power.schedule'),('worker','power.cancel')]);self.assertEqual(self.service.tasks.get(self.task['id'])['status'],'cancelled');self.assertFalse(self.locks())
    def test_cancel_transaction_uses_newly_arranged_nodes_instead_of_old_queued_snapshot(self):
        self.both();request=self.service.maintenance_store.request_cancel
        def arrange_before_request(*args):self.perform();return request(*args)
        with patch.object(self.service.maintenance_store,'request_cancel',side_effect=arrange_before_request):self.perform('cancel','uid:501')
        self.assertEqual(self.power_effects,[('worker','power.schedule'),('head','power.schedule'),('worker','power.cancel'),('head','power.cancel')]);self.assertFalse(self.locks());self.assertEqual(self.service.tasks.get(self.task['id'])['status'],'cancelled')
