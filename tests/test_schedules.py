"""预约修订和触发入队原子持久，实际执行前重核权限与时间窗口。"""
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from controller.rpc import Principal, RPCService
from controller.daemon import ControllerServer, rpc_exchange
from test_modes import mode
from test_registry import document as registry_document
from test_executor import Adapter


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name); self.service = RPCService(self.root)
        self.admin = Principal('uid:501', 'admin'); self.start = time.time() + 100

    def call(self, method, params=None, principal=None):
        return self.service.handle({'version':1,'id':'schedule-request','method':method,'params':params or {}}, principal or self.admin)

    def document(self, **changes):
        return {'name':'每日巡检','description':'','action':'inspect','payload':{},'first_run_at':self.start,
                'interval_seconds':None,'timezone':'Asia/Shanghai','enabled':True,'grace_seconds':10, **changes}

    def save(self, doc=None, key='create', schedule_id=None, revision=None):
        payload = {'document': self.document() if doc is None else doc}
        if schedule_id is not None: payload.update(schedule_id=schedule_id, expected_revision=revision)
        result = self.call('tasks.submit', {'key':key,'action':'schedule_save','payload':payload})
        self.assertTrue(result['ok'], result)
        task = result['result']; saved = self.call('tasks.result', {'task_id':task['id']})['result']['schedule']['after']
        return task, saved

    def tick(self, now=None, roles=None):
        return self.service.poll_schedules({self.admin.identity:'admin'} if roles is None else roles, now=self.start if now is None else now)

    def runs(self): return self.call('schedules.runs')['result']['items']

    def prepare_mode(self):
        self.service.mode_adapter_factory = lambda task_id: None; self.service.control_generation = 'generation-1'
        item = self.service.modes.save(mode())
        return item, self.document(action='apply_mode', payload={'mode_id':item['id'],'revision':1,'control_generation':'generation-1'})

    def test_capabilities_roles_and_supported_actions_are_explicit(self):
        caps = self.call('system.capabilities')['result']
        self.assertTrue(caps.get('schedules')); self.assertEqual(caps['schedule_task_actions'], ['schedule_archive','schedule_save'])
        self.assertEqual(caps['scheduled_actions'], ['create_backup','inspect']); self.assertEqual(caps['schedule_timezones'], ['Asia/Shanghai','UTC'])
        for principal in [Principal('operator','operator'), Principal('viewer','viewer')]:
            self.assertEqual(self.call('system.capabilities',principal=principal)['result']['schedule_task_actions'], [])
            request={'key':'denied','action':'schedule_save','payload':{'document':self.document()}}
            self.assertEqual(self.call('tasks.submit',request,principal)['error']['code'],'forbidden')
        self.service.read_only=True
        self.assertEqual(self.call('system.capabilities')['result']['scheduled_actions'], [])

    def test_save_revision_replay_archive_and_withdrawal_are_durable_tasks(self):
        task, first = self.save(); self.assertEqual((first['revision'],first['owner']),(1,self.admin.identity))
        self.assertEqual(task['status'],'succeeded'); self.assertEqual(task['action'],'schedule_save')
        second_doc=self.document(name='新名称')
        _,second=self.save(second_doc,'edit',first['id'],1); self.assertEqual(second['revision'],2)
        self.assertEqual(self.call('schedules.get',{'schedule_id':first['id'],'revision':1})['result'],first)
        self.assertEqual(self.save()[0]['id'],task['id'])
        stale={'key':'stale','action':'schedule_archive','payload':{'schedule_id':first['id'],'expected_revision':1}}
        self.assertFalse(self.call('tasks.submit',stale)['ok'])
        archived=self.call('tasks.submit',dict(stale,key='archive',payload={'schedule_id':first['id'],'expected_revision':2}))
        self.assertTrue(archived['ok'],archived); self.assertEqual(self.call('schedules.list')['result']['items'],[])
        self.assertTrue(self.call('schedules.list',{'include_archived':True})['result']['items'][0]['archived'])
        pending={'key':'withdrawn','action':'schedule_save','payload':{'document':self.document()}}
        self.assertTrue(self.call('tasks.withdraw',pending)['result']['withdrawn'])
        self.assertFalse(self.call('tasks.submit',pending)['ok'])

    def test_one_shot_runs_once_and_reopen_preserves_original_task(self):
        _,saved=self.save(); summary=self.tick(); self.assertEqual(summary['submitted'],1)
        run=self.runs()[0]; task=self.service.tasks.get(run['task_id'])
        self.assertEqual((run['revision'],run['slot_index'],run['status']),(1,0,'submitted'))
        self.assertEqual((task['actor'],task['action'],task['payload']),(self.admin.identity,'inspect',{}))
        self.assertIsNone(self.call('schedules.list')['result']['items'][0]['runtime']['next_at'])
        self.tick(); self.service=RPCService(self.root); self.tick(now=self.start+1000)
        self.assertEqual(len(self.runs()),1); self.assertEqual(self.service.tasks.get(task['id']),task)
        self.assertEqual(len(self.service.tasks.list()),2)

    def test_late_periodic_schedule_only_submits_latest_slot_and_records_misses(self):
        _,saved=self.save(self.document(interval_seconds=60))
        self.tick(now=self.start+185)
        run=self.runs()[0]; self.assertEqual((run['slot_index'],run['skipped_slots']),(3,3))
        self.assertEqual(run['scheduled_at'],self.start+180)
        runtime=self.call('schedules.list')['result']['items'][0]['runtime']
        self.assertEqual((runtime['next_index'],runtime['next_at']),(4,self.start+240))
        self.tick(now=self.start+185); self.assertEqual(len(self.runs()),1)
        self.tick(now=self.start+240)
        self.assertEqual(self.runs()[0]['status'],'skipped_overlap')
        self.assertEqual(len([t for t in self.service.tasks.list() if t['action']=='inspect']),1)

    def test_expired_one_shot_and_clock_rollback_never_backfill(self):
        self.save(); self.tick(now=self.start+11)
        self.assertEqual(self.runs()[0]['status'],'missed'); self.assertIsNone(self.runs()[0]['task_id'])
        self.tick(now=self.start-1); self.tick(now=self.start)
        self.assertEqual(len(self.runs()),1); self.assertEqual(len(self.service.tasks.list()),1)

    def test_permissions_and_observer_state_are_rechecked_at_dispatch(self):
        _,saved=self.save(); self.tick(roles={self.admin.identity:'viewer'})
        self.assertEqual(self.runs()[0]['status'],'skipped_authorization')
        self.save(self.document(first_run_at=self.start+60),'new')
        self.service.read_only=True; self.tick(now=self.start+60)
        self.assertEqual(self.runs()[0]['status'],'skipped_capability')
        self.assertEqual(len([t for t in self.service.tasks.list() if t['action']=='inspect']),0)

    def test_mode_schedule_pins_revision_and_protects_its_reference(self):
        item,doc=self.prepare_mode(); self.save(doc)
        with self.assertRaises(ValueError): self.service.modes.delete(item['id'])
        self.service.modes.save(mode('修订二'),item['id'],expected_revision=1)
        self.tick(); run=self.runs()[0]; task=self.service.tasks.get(run['task_id'])
        self.assertEqual(task['payload'],doc['payload']); self.assertEqual(task['payload']['revision'],1)
        self.assertIsNone(self.service.scheduled_task_rejection(task['id'],{self.admin.identity:'operator'},now=self.start+1))
        self.assertEqual(self.service.scheduled_task_rejection(task['id'],{self.admin.identity:'admin'},now=self.start+11),'expired')
        self.assertEqual(self.service.scheduled_task_rejection(task['id'],{self.admin.identity:'viewer'},now=self.start+1),'role_revoked')

    def test_queued_inspection_cannot_start_after_its_window(self):
        self.save();self.tick();task_id=self.runs()[0]['task_id']
        self.assertEqual(self.service.scheduled_task_rejection(task_id,{self.admin.identity:'admin'},now=self.start+11),'expired')

    def test_clock_rollback_cannot_start_an_already_queued_mode_early(self):
        _,doc=self.prepare_mode();self.save(doc);self.tick();task_id=self.runs()[0]['task_id']
        self.assertEqual(self.service.scheduled_task_rejection(task_id,{self.admin.identity:'admin'},now=self.start-1),'not_due')

    def test_all_simultaneous_short_window_schedules_are_considered_in_one_tick(self):
        for index in range(21):self.save(self.document(name='预约'+str(index),grace_seconds=1),key='create-'+str(index))
        summary=self.tick()
        self.assertEqual(summary['considered'],21)
        self.assertEqual(len(self.runs()),21)
        self.assertTrue(all(r['status']=='submitted' for r in self.runs()))

    def test_changed_generation_or_catalog_prevents_mode_dispatch(self):
        item,doc=self.prepare_mode(); self.save(doc)
        self.service.control_generation='generation-2'; self.tick()
        self.assertEqual(self.runs()[0]['reason'],'control_generation_changed')
        self.assertIsNone(self.runs()[0]['task_id'])
        self.service.control_generation='generation-1'
        self.save(dict(doc,first_run_at=self.start+60),'new')
        self.service.registry.save(registry_document(),0); self.tick(now=self.start+60)
        self.assertEqual(self.runs()[0]['reason'],'catalog_changed')

    def test_concurrent_dispatchers_do_not_create_duplicate_occurrences_or_tasks(self):
        self.save()
        with ThreadPoolExecutor(max_workers=4) as pool: results=list(pool.map(lambda _:self.tick(),range(8)))
        self.assertEqual(sum(r['submitted'] for r in results),1)
        self.assertEqual(len(self.runs()),1); self.assertEqual(len(self.service.tasks.list()),2)

    def test_overlapping_mode_occurrences_do_not_queue_two_configuration_changes(self):
        _,doc=self.prepare_mode();self.save(doc)
        self.save(dict(doc,name='同一时间的第二个模式'),'second')
        self.tick()
        self.assertEqual([r['status'] for r in self.runs()],['skipped_overlap','submitted'])
        self.assertEqual(len([t for t in self.service.tasks.list() if t['action']=='apply_mode']),1)

    def test_edit_does_not_change_already_accepted_original_occurrence(self):
        _,saved=self.save(); self.tick(); original=self.runs()[0]
        task=self.service.tasks.get(original['task_id'])
        self.save(self.document(first_run_at=self.start+60),'edit',saved['id'],1)
        self.tick(now=self.start+60)
        self.assertEqual(self.runs()[0]['status'],'skipped_overlap')
        self.assertEqual(self.service.tasks.get(task['id']),task)
        self.assertEqual(self.runs()[-1]['revision'],1)

    def test_invalid_fields_times_and_unbounded_reads_are_rejected(self):
        for changes in [{'action':'shell'}, {'payload':{'command':'reboot'}}, {'interval_seconds':True}, {'interval_seconds':1},
                        {'first_run_at':True}, {'first_run_at':float('nan')}, {'first_run_at':time.time()-1},
                        {'timezone':'outside'}, {'grace_seconds':301}, {'owner':'forged'}]:
            request={'key':'invalid','action':'schedule_save','payload':{'document':self.document(**changes)}}
            self.assertFalse(self.call('tasks.submit',request)['ok'],changes)
        for method in ['schedules.list','schedules.runs']:
            for params in [{'limit':True},{'limit':201},{'before':0},{'before':True},{'path':'/outside'}]:
                self.assertFalse(self.call(method,params)['ok'])
        self.assertEqual(self.service.tasks.list(),[])


class ScheduleDaemonTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.release=threading.Event();self.entered=threading.Event();self.mode_calls=[]
        self.service=RPCService(self.root,mode_adapter_factory=lambda task_id:self.mode_calls.append(task_id))
        self.service.control_generation='generation-1'
        self.service.inspector=lambda:{'healthy':True}
        self.start_server()
        self.addCleanup(self.stop)

    def start_server(self):
        self.server=ControllerServer(self.root,self.service);self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start()

    def stop(self):
        self.release.set();self.server.shutdown();self.thread.join(3)

    def call(self,method,params=None):return rpc_exchange(self.root/'control.sock',{'version':1,'id':'socket','method':method,'params':params or {}})

    def save(self,action='inspect',payload=None,grace=10):
        doc={'name':'离线预约','description':'','action':action,'payload':payload or {},'first_run_at':time.time()+.3,'interval_seconds':None,'timezone':'Asia/Shanghai','enabled':True,'grace_seconds':grace}
        result=self.call('tasks.submit',{'key':'schedule-create','action':'schedule_save','payload':{'document':doc}})
        self.assertTrue(result['ok'],result);return doc

    def wait(self,predicate,seconds=4):
        deadline=time.monotonic()+seconds
        while time.monotonic()<deadline:
            value=predicate()
            if value:return value
            time.sleep(.02)
        self.fail('预约或任务未在限定时间内到达预期状态')

    def test_disconnected_client_and_coordinator_reopen_keep_one_original_task(self):
        self.save()
        # 提交连接已关闭；以下直接观察原SQLite，客户端没有维持RPC连接。
        task=self.wait(lambda:next((t for t in self.service.tasks.list() if t['action']=='inspect' and t['status']=='succeeded'),None))
        self.assertEqual(task['actor'],'uid:'+str(os.geteuid()))
        self.assertEqual(len(self.service.tasks.list()),2)
        self.stop();self.service=RPCService(self.root);self.start_server()
        self.assertEqual(self.call('tasks.get',{'task_id':task['id']})['result'],task)
        self.assertEqual(len(self.call('schedules.runs')['result']['items']),1)
        self.assertTrue(self.call('system.capabilities')['result']['schedule_monitor']['alive'])

    def test_scheduler_is_independent_of_blocked_task_worker(self):
        def inspect():self.entered.set();self.release.wait(5);return {'healthy':True}
        self.service.inspector=inspect
        initial=self.call('tasks.submit',{'key':'blocked','action':'inspect','payload':{}})['result']
        self.assertTrue(self.entered.wait(1));self.save()
        run=self.wait(lambda:next((r for r in self.service.schedules.runs()['items'] if r['status']=='submitted'),None),seconds=3)
        self.assertEqual(self.service.tasks.get(run['task_id'])['status'],'queued')
        self.assertEqual(self.service.tasks.get(initial['id'])['status'],'running');self.assertFalse(self.release.is_set())

    def test_expired_queued_mode_does_not_reach_its_adapter(self):
        def inspect():self.entered.set();self.release.wait(5);return {'healthy':True}
        self.service.inspector=inspect
        self.call('tasks.submit',{'key':'blocked','action':'inspect','payload':{}});self.assertTrue(self.entered.wait(1))
        item=self.service.modes.save(mode())
        self.save('apply_mode',{'mode_id':item['id'],'revision':1,'control_generation':'generation-1'},grace=2)
        run=self.wait(lambda:next((r for r in self.service.schedules.runs()['items'] if r['status']=='submitted'),None),seconds=2)
        self.wait(lambda:time.time()>run['scheduled_at']+2.1,seconds=3)
        self.release.set()
        self.wait(lambda:self.service.tasks.get(run['task_id'])['status']=='failed')
        self.assertEqual(self.mode_calls,[])

    def test_expired_queued_inspection_never_calls_the_collector(self):
        calls=[]
        def inspect():calls.append('collect');self.entered.set();self.release.wait(5);return {'healthy':True}
        self.service.inspector=inspect
        self.call('tasks.submit',{'key':'blocked','action':'inspect','payload':{}});self.assertTrue(self.entered.wait(1))
        self.save(grace=2)
        run=self.wait(lambda:next((r for r in self.service.schedules.runs()['items'] if r['status']=='submitted'),None),seconds=2)
        self.wait(lambda:time.time()>run['scheduled_at']+2.1,seconds=3);self.release.set()
        self.wait(lambda:self.service.tasks.get(run['task_id'])['status'] in ('failed','succeeded'))
        self.assertEqual(self.service.tasks.get(run['task_id'])['status'],'failed');self.assertEqual(calls,['collect'])

    def test_factory_that_crosses_window_does_not_reach_drain_or_apply(self):
        adapter=Adapter()
        def factory(task_id):self.entered.set();self.release.wait(5);return adapter
        self.service.mode_adapter_factory=factory;item=self.service.modes.save(mode())
        self.save('apply_mode',{'mode_id':item['id'],'revision':1,'control_generation':'generation-1'},grace=2)
        self.assertTrue(self.entered.wait(2))
        run=self.service.schedules.runs()['items'][0]
        self.wait(lambda:time.time()>run['scheduled_at']+2.1,seconds=3);self.release.set()
        self.wait(lambda:self.service.tasks.get(run['task_id'])['status'] in ('failed','succeeded'))
        self.assertEqual(self.service.tasks.get(run['task_id'])['status'],'failed');self.assertEqual(adapter.calls,[])

    def test_role_revoked_during_locked_snapshot_does_not_reach_device_mutation(self):
        adapter=Adapter();original=adapter.snapshot;count=[0]
        def snapshot():
            count[0]+=1
            if count[0]==2:self.entered.set();self.release.wait(5)
            return original()
        adapter.snapshot=snapshot;self.service.mode_adapter_factory=lambda task_id:adapter
        item=self.service.modes.save(mode());self.save('apply_mode',{'mode_id':item['id'],'revision':1,'control_generation':'generation-1'})
        self.assertTrue(self.entered.wait(2));run=self.service.schedules.runs()['items'][0]
        self.server.roles[os.geteuid()]='viewer';self.release.set()
        self.wait(lambda:self.service.tasks.get(run['task_id'])['status'] in ('failed','succeeded'))
        self.assertEqual(self.service.tasks.get(run['task_id'])['status'],'failed');self.assertEqual(adapter.calls,[])
        self.assertEqual(adapter.catalog['services']['chat2']['state'],'running')

    def test_role_revoked_while_final_database_read_is_blocked_is_not_a_stale_snapshot(self):
        adapter=Adapter();self.service.mode_adapter_factory=lambda task_id:adapter
        original=self.service.scheduled_task_rejection
        reached=threading.Event();locked=threading.Event();reading=threading.Event();returned=threading.Event()
        seen=[]
        def check(task_id,roles,*,now=None):
            if threading.current_thread().name=='spark-worker':
                seen.append(task_id)
                if len(seen)==2:
                    reached.set();locked.wait(3);reading.set()
                    result=original(task_id,roles,now=now);returned.set();return result
            return original(task_id,roles,now=now)
        self.service.scheduled_task_rejection=check
        item=self.service.modes.save(mode());self.save('apply_mode',{'mode_id':item['id'],'revision':1,'control_generation':'generation-1'})
        self.assertTrue(reached.wait(2))
        connection=sqlite3.connect(self.root/'control.sqlite',timeout=1,isolation_level=None)
        try:
            connection.execute('BEGIN EXCLUSIVE');locked.set()
            self.assertTrue(reading.wait(1));self.assertFalse(returned.wait(.05))
            self.server.roles[os.geteuid()]='viewer'
        finally:
            connection.rollback();connection.close();locked.set()
        task_id=seen[-1]
        self.wait(lambda:self.service.tasks.get(task_id)['status'] in ('failed','succeeded'))
        self.assertEqual(self.service.tasks.get(task_id)['status'],'failed');self.assertEqual(adapter.calls,[])

    def test_readonly_changed_during_last_metadata_read_is_rechecked(self):
        adapter=Adapter();self.service.mode_adapter_factory=lambda task_id:adapter
        original=self.service.schedules.task_rejection
        reached=threading.Event();locked=threading.Event();reading=threading.Event();returned=threading.Event()
        seen=[]
        def check(*args,**kwargs):
            if threading.current_thread().name=='spark-worker':
                seen.append(args[0])
                if len(seen)==2:
                    reached.set();locked.wait(3);reading.set()
                    result=original(*args,**kwargs);returned.set();return result
            return original(*args,**kwargs)
        self.service.schedules.task_rejection=check
        item=self.service.modes.save(mode());self.save('apply_mode',{'mode_id':item['id'],'revision':1,'control_generation':'generation-1'})
        self.assertTrue(reached.wait(2))
        connection=sqlite3.connect(self.root/'control.sqlite',timeout=1,isolation_level=None)
        try:
            connection.execute('BEGIN EXCLUSIVE');locked.set()
            self.assertTrue(reading.wait(1));self.assertFalse(returned.wait(.05));self.service.read_only=True
        finally:
            connection.rollback();connection.close();locked.set()
        task_id=seen[-1]
        self.wait(lambda:self.service.tasks.get(task_id)['status'] in ('failed','succeeded'))
        self.assertEqual(self.service.tasks.get(task_id)['status'],'failed');self.assertEqual(adapter.calls,[])


if __name__=='__main__':unittest.main()
