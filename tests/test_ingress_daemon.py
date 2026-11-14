"""真实Unix内核身份、独立迁移worker及停止；Node类实际执行，设备为夹具。"""
import fcntl
import json
import os
import subprocess
import threading
import time
import unittest

from controller.daemon import ControllerServer,rpc_exchange
from controller.rpc import RPCService
import test_ingress_rpc as fixture


class IngressDaemonTests(unittest.TestCase):
    def setUp(self):
        self.f=fixture.IngressRPCTests();self.f.setUp();self.addCleanup(self.f.doCleanups);self.service=self.f.service;self.root=self.f.root;self.start();self.addCleanup(self.stop)
    def start(self):
        self.server=ControllerServer(self.root,self.service);self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start()
    def stop(self):
        self.server.shutdown();self.thread.join(4);self.assertFalse(self.thread.is_alive())
    def call(self,method,params=None):
        value=rpc_exchange(self.root/'control.sock',dict(version=1,id='kernel-ingress',method=method,params=params or {}));self.assertTrue(value['ok'],value);return value['result']
    def ready(self):
        end=time.monotonic()+3
        while time.monotonic()<end:
            caps=self.call('system.capabilities')
            if caps.get('ingress_actions'):return caps
            time.sleep(.02)
        self.fail('迁移后台未就绪：'+str(caps))
    def submit(self,plan=None,key='migration',action='migrate_ingress'):
        self.ready();plan=plan or self.call('ingress.preview');self.plan=plan
        return self.call('tasks.submit',dict(key=key,action=action,payload={k:plan[k] for k in ('preview_id','plan_sha256','control_generation')}))
    def wait(self,task_id,states):
        end=time.monotonic()+4
        while time.monotonic()<end:
            task=self.call('tasks.get',dict(task_id=task_id))
            if task['status'] in states:return task
            time.sleep(.02)
        self.fail('任务未到预期状态：'+str(task))
    def writes(self):return self.f.writes()
    def test_kernel_submission_runs_once_on_independent_nondaemon_worker(self):
        task=self.submit();self.assertEqual(task['actor'],'uid:'+str(os.geteuid()));self.wait(task['id'],('succeeded',))
        self.assertEqual([r['method'] for r in self.writes()],['ingress.migration.prepare','ingress.migration.apply']);self.assertFalse(self.server.ingress_worker.daemon)
        self.assertTrue(self.call('tasks.find',dict(key='migration'))['task']['id']==task['id']);self.assertEqual(self.call('tasks.submit',dict(key='migration',action='migrate_ingress',payload=task['payload']))['id'],task['id'])
    def test_lost_prepare_restart_only_queries_then_public_explicit_recovery_completes(self):
        runner=self.f.f.transport.runner;lost=[]
        def drop(command,**kwargs):
            value=runner(command,**kwargs)
            if json.loads(kwargs['input'])['method']=='ingress.migration.prepare' and not lost:lost.append(True);raise subprocess.TimeoutExpired(command,kwargs['timeout'])
            return value
        self.f.f.transport.runner=drop;task=self.submit();self.wait(task['id'],('needs_attention',));self.stop();self.f.f.transport.runner=runner;before=len(self.writes())
        self.service=RPCService(self.root);self.service.ingress_transport=self.f.f.transport;self.start();self.ready();time.sleep(.25)
        self.assertEqual(self.call('tasks.get',dict(task_id=task['id']))['status'],'needs_attention');self.assertEqual(len(self.writes()),before)
        plan=self.call('ingress.recovery.preview',dict(task_id=task['id'],direction='apply'));ticket=self.submit(plan,key='recovery',action='recover_ingress');self.wait(ticket['id'],('succeeded',));self.assertEqual(self.call('tasks.get',dict(task_id=task['id']))['status'],'succeeded');self.assertEqual(len(self.writes()),before+1)
    def test_lost_apply_gate_closed_is_reconciled_without_repeating_writes(self):
        runner=self.f.f.transport.runner
        def drop(command,**kwargs):
            value=runner(command,**kwargs)
            if json.loads(kwargs['input'])['method']=='ingress.migration.apply':
                self.f.f.control['ingress_migration']=False;self.f.f.write('control.json',self.f.f.control);raise subprocess.TimeoutExpired(command,kwargs['timeout'])
            return value
        self.f.f.transport.runner=drop;task=self.submit();self.wait(task['id'],('succeeded',));caps=self.call('system.capabilities');self.assertFalse(caps['ingress_migration']);self.assertEqual(caps['ingress_actions'],[]);self.assertEqual(len(self.writes()),2)
    def test_blocked_general_inspector_cannot_starve_migration_worker(self):
        entered=threading.Event();release=threading.Event()
        def inspect():entered.set();release.wait(4);return dict(synthetic=True)
        self.service.inspector=inspect
        try:
            self.call('tasks.submit',dict(key='inspect',action='inspect',payload={}));self.assertTrue(entered.wait(2));task=self.submit();self.wait(task['id'],('succeeded',));self.assertFalse(release.is_set())
        finally:release.set()
    def test_public_cancel_is_local_and_explicit_rollback_keeps_same_original_backup(self):
        entered=threading.Event();release=threading.Event();runner=self.f.f.transport.runner
        def hold(command,**kwargs):
            value=runner(command,**kwargs)
            if json.loads(kwargs['input'])['method']=='ingress.migration.prepare':entered.set();release.wait(4)
            return value
        self.f.f.transport.runner=hold
        try:
            task=self.submit();self.assertTrue(entered.wait(2));started=time.monotonic();self.assertEqual(self.call('tasks.cancel',dict(task_id=task['id']))['status'],'needs_attention');self.assertLess(time.monotonic()-started,1);release.set()
            self.wait(task['id'],('needs_attention',));self.f.f.transport.runner=runner
            end=time.monotonic()+3
            while self.server.ingress_worker_state.get('active_task_id') is not None and time.monotonic()<end:time.sleep(.02)
            plan=self.call('ingress.recovery.preview',dict(task_id=task['id'],direction='rollback'));request=self.submit(plan,key='rollback',action='recover_ingress');self.wait(request['id'],('succeeded',));self.assertEqual(self.call('tasks.get',dict(task_id=task['id']))['status'],'rolled_back')
            self.assertEqual([r['method'] for r in self.writes()],['ingress.migration.prepare','ingress.migration.rollback'])
        finally:release.set()
    def test_shutdown_waits_for_inflight_worker_and_keeps_daemon_flock_until_return(self):
        entered=threading.Event();release=threading.Event();runner=self.f.f.transport.runner;errors=[]
        def hold(command,**kwargs):
            value=runner(command,**kwargs)
            if json.loads(kwargs['input'])['method']=='ingress.migration.prepare':entered.set();release.wait(4)
            return value
        def close():
            try:self.stop()
            except Exception as error:errors.append(error)
        self.f.f.transport.runner=hold;task=self.submit();self.assertTrue(entered.wait(2));shutdown=threading.Thread(target=close);shutdown.start()
        try:
            self.assertTrue(self.server.stopping.wait(2));self.assertTrue(shutdown.is_alive())
            with (self.root/'daemon.lock').open('a') as stream:
                with self.assertRaises(BlockingIOError):fcntl.flock(stream,fcntl.LOCK_EX|fcntl.LOCK_NB)
            release.set();shutdown.join(5);self.assertFalse(shutdown.is_alive());self.assertEqual(errors,[]);self.assertFalse((self.root/'control.sock').exists())
            with (self.root/'daemon.lock').open('a') as stream:fcntl.flock(stream,fcntl.LOCK_EX|fcntl.LOCK_NB)
            self.assertEqual(self.service.tasks.get(task['id'])['status'],'needs_attention');self.assertEqual(len(self.writes()),1)
        finally:release.set();shutdown.join(5)
    def test_transport_configuration_stays_closed_without_config_or_on_readonly_service(self):
        from controller.ingress_transport import configure_ingress_transport
        empty=RPCService(self.root/'empty');configure_ingress_transport(empty,self.root/'empty');self.assertIsNone(empty.ingress_transport)
        configure_ingress_transport(self.service,self.f.f.root,home=self.f.f.home,runner=self.f.f.runner);self.assertTrue(self.service.ingress_transport.ready())
        self.service.read_only=True;configure_ingress_transport(self.service,self.f.f.root,home=self.f.f.home,runner=self.f.f.runner);self.assertIsNone(self.service.ingress_transport)
