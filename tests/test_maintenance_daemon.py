"""真实Unix身份及独立维护后台；Node/Root/设备仍为明确夹具。"""
import os
import json
import subprocess
import sys
from pathlib import Path
import threading
import time
import unittest
from unittest.mock import patch
from controller.daemon import ControllerServer,rpc_exchange
from controller.maintenance_drain import MaintenanceDrainAdapter
from controller.rpc import RPCService
from controller.power_transport import PowerControlTransport
from controller.maintenance_transport import MaintenanceControlTransport
import test_maintenance_power as fixture


class MaintenanceDaemonTests(unittest.TestCase):
    write=fixture.MaintenancePowerTests.write
    description=fixture.MaintenancePowerTests.description
    call=fixture.MaintenancePowerTests.call
    receipt=fixture.MaintenancePowerTests.receipt
    runner=fixture.MaintenancePowerTests.runner
    authority=fixture.MaintenancePowerTests.authority
    def setUp(self):
        fixture.MaintenancePowerTests.setUp(self);self.service.maintenance_store.request_cancel(self.task['id'],'uid:501',self.authority)
        def adapter(*args,**kwargs):return MaintenanceDrainAdapter(*args,sleep=lambda _:None,poll_interval=0,drain_timeout=.05,load_timeout=.05,**kwargs)
        p=patch('controller.maintenance_preparation.MaintenanceDrainAdapter',side_effect=adapter);p.start();self.addCleanup(p.stop)
        self.start();self.addCleanup(self.stop)
    def start(self):
        self.service.fleet.collect=lambda nodes,**kwargs:self.reader.collect(nodes)
        self.server=ControllerServer(self.root,self.service);self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start()
    def stop(self):
        self.server.shutdown();self.thread.join(3);self.assertFalse(self.thread.is_alive())
    def socket_call(self,method,params=None):return rpc_exchange(self.root/'control.sock',dict(version=1,id='maintenance-kernel',method=method,params={} if params is None else params))
    def ready(self):
        until=time.monotonic()+1
        while time.monotonic()<until:
            caps=self.socket_call('system.capabilities')['result']
            if caps['maintenance_actions']:break
            time.sleep(.02)
        self.assertEqual(caps['maintenance_actions'],['maintain_power']);self.assertTrue(caps['maintenance_monitor']['alive'])
    def submit(self):
        self.ready();preview=self.socket_call('maintenance.preview',dict(action='reboot',nodes=['worker'],registry_revision=1));self.assertTrue(preview['ok'],preview);self.plan=preview['result']
        value=self.socket_call('tasks.submit',dict(key='kernel-maintenance',action='maintain_power',payload={k:self.plan[k] for k in ('preview_id','plan_sha256','control_generation')}));self.assertTrue(value['ok'],value);return value['result']
    def wait_status(self,task_id,statuses):
        until=time.monotonic()+3
        while time.monotonic()<until:
            task=self.socket_call('tasks.get',dict(task_id=task_id))['result']
            if task['status'] in statuses:return task
            time.sleep(.02)
        self.fail('原维护未到预期状态：'+str(task))
    def test_kernel_submission_runs_once_without_client_and_cancel_after_closure_finishes_original(self):
        task=self.submit();self.assertEqual(task['actor'],'uid:'+str(os.getuid()));self.wait_status(task['id'],('verifying',));self.assertEqual(self.power_effects,[('worker','power.schedule')])
        result=self.socket_call('tasks.result',dict(task_id=task['id']))['result'];self.assertFalse(result['maintenance-arrangements']['power_confirmed'])
        self.control['power_maintenance']=False;self.write('control.json',self.control);self.assertTrue(self.socket_call('tasks.cancel',dict(task_id=task['id']))['ok']);self.wait_status(task['id'],('cancelled',));self.assertEqual(self.power_effects,[('worker','power.schedule'),('worker','power.cancel')])
        result=self.socket_call('tasks.result',dict(task_id=task['id']))['result'];self.assertTrue(result['maintenance-result']['service_recovery_required']);self.assertFalse(result['maintenance-result']['services_restored'])
    def test_restart_only_observes_original_and_never_repeats_schedule_or_preparation(self):
        task=self.submit();self.wait_status(task['id'],('verifying',));before=list(self.effects);self.stop();self.control['power_maintenance']=False;self.write('control.json',self.control)
        self.service=RPCService(self.root);self.service.power_transport=PowerControlTransport(self.root,home=self.home,runner=self.runner);self.service.preparation_transport=MaintenanceControlTransport(self.root,home=self.home,runner=self.runner);self.start()
        self.wait_status(task['id'],('needs_attention',));until=time.monotonic()+2
        while time.monotonic()<until:
            saved=self.socket_call('tasks.result',dict(task_id=task['id']))['result']
            if 'maintenance-observation' in saved:break
            time.sleep(.02)
        self.assertIn('maintenance-observation',saved);self.assertEqual(self.effects,before);self.assertEqual(self.power_effects,[('worker','power.schedule')]);self.assertTrue(self.socket_call('tasks.cancel',dict(task_id=task['id']))['ok']);self.wait_status(task['id'],('cancelled',))
    def test_restart_can_settle_same_authorized_cancel_ticket_without_replaying_work(self):
        task=self.submit();self.wait_status(task['id'],('verifying',));self.cancel_fail={'worker'};self.socket_call('tasks.cancel',dict(task_id=task['id']));self.wait_status(task['id'],('needs_attention',));self.stop()
        ticket=self.service.tasks.checkpoints(task['id'])['maintenance-cancel-request'];before=list(self.effects);self.cancel_fail=set();self.control['power_maintenance']=False;self.write('control.json',self.control)
        self.service=RPCService(self.root);self.service.power_transport=PowerControlTransport(self.root,home=self.home,runner=self.runner);self.service.preparation_transport=MaintenanceControlTransport(self.root,home=self.home,runner=self.runner);self.start();self.wait_status(task['id'],('cancelled',))
        self.assertEqual(self.service.tasks.checkpoints(task['id'])['maintenance-cancel-request'],ticket);self.assertEqual(self.effects,before);self.assertEqual(self.power_effects,[('worker','power.schedule'),('worker','power.cancel'),('worker','power.cancel')])
        self.assertEqual(len({request['params']['action_id'] for _,request,_ in self.calls if request['method']=='power.cancel'}),1)
    def test_public_worker_observes_new_boot_and_keeps_original_locks_for_recovery(self):
        task=self.submit();self.wait_status(task['id'],('verifying',));before=list(self.effects)
        intent=self.service.tasks.checkpoints(task['id'])['maintenance-intent:worker']['request']['params'];value=self.power_values[intent['action_id']];value.update(phase='sent',current_boot='aaaaaaaa-1111-4111-8111-111111111111');later=time.time()+65;self.service.maintenance_store.clock=lambda:later
        until=time.monotonic()+5
        while time.monotonic()<until:
            result=self.socket_call('tasks.result',dict(task_id=task['id']))['result']
            if 'maintenance-reboot-evidence' in result:break
            time.sleep(.02)
        self.assertIn('maintenance-reboot-evidence',result);self.assertTrue(result['maintenance-observation']['report']['power_confirmed']);self.assertFalse(result['maintenance-observation']['report']['services_restored']);self.assertEqual(self.effects,before)
        with self.service.tasks.connect() as db:self.assertGreater(db.execute('SELECT COUNT(*) FROM resource_locks WHERE task_id=?',(task['id'],)).fetchone()[0],0)
        self.assertEqual(self.socket_call('tasks.get',dict(task_id=task['id']))['result']['status'],'needs_attention');self.assertEqual(self.power_effects,[('worker','power.schedule')])
    def test_cancel_failure_is_attempted_once_per_explicit_request_and_retry_uses_same_original(self):
        task=self.submit();self.wait_status(task['id'],('verifying',));self.cancel_fail={'worker'};self.socket_call('tasks.cancel',dict(task_id=task['id']));self.wait_status(task['id'],('needs_attention',));time.sleep(.35)
        self.assertEqual(self.power_effects,[('worker','power.schedule'),('worker','power.cancel')]);self.assertTrue(any('原维护取消未完成' in row['message'] for row in self.service.tasks.events(task['id'])));self.cancel_fail=set();self.socket_call('tasks.cancel',dict(task_id=task['id']));self.wait_status(task['id'],('cancelled',));self.assertEqual(self.power_effects,[('worker','power.schedule'),('worker','power.cancel'),('worker','power.cancel')])
        cancels=[request['params']['action_id'] for _,request,_ in self.calls if request['method']=='power.cancel'];self.assertEqual(len(set(cancels)),1)
    def test_blocked_readonly_status_cannot_starve_new_original_cancel(self):
        started=threading.Event();release=threading.Event();runner=self.service.power_transport.runner
        def blocked_status(command,**kwargs):
            if json.loads(kwargs['input'])['method']=='power.status':
                started.set()
                if not release.wait(kwargs['timeout']):raise subprocess.TimeoutExpired(command,kwargs['timeout'])
            return runner(command,**kwargs)
        self.service.power_transport.runner=blocked_status
        try:
            task=self.submit();self.wait_status(task['id'],('verifying',));self.assertTrue(started.wait(4));self.assertTrue(self.socket_call('tasks.cancel',dict(task_id=task['id']))['ok'])
            until=time.monotonic()+3
            while time.monotonic()<until and ('worker','power.cancel') not in self.power_effects:time.sleep(.02)
            self.assertIn(('worker','power.cancel'),self.power_effects);self.assertEqual(sum(method=='power.schedule' for _,method in self.power_effects),1)
        finally:release.set()
    def test_sigterm_process_waits_for_inflight_maintenance_cleanup_before_exit(self):
        preview=self.socket_call('maintenance.preview',dict(action='reboot',nodes=['worker'],registry_revision=1));self.assertTrue(preview['ok'],preview);plan=preview['result'];self.stop()
        self.service.maintenance_store.submit_maintenance(plan['actor'],'shutdown-maintenance',{k:plan[k] for k in ('preview_id','plan_sha256','control_generation')},self.authority)
        program=r'''
import signal,sys,threading,time
from pathlib import Path
from types import SimpleNamespace
root=Path(sys.argv[1]);sys.path.insert(0,sys.argv[2])
from controller.rpc import RPCService
from controller.daemon import ControllerServer
from controller.maintenance_power import MaintenancePower
service=RPCService(root);service.power_transport=SimpleNamespace(ready=lambda:True,topology=dict(generation='owner-one'));service.preparation_transport=SimpleNamespace(ready=lambda:True)
def cleanup(self,task_id):
 self.store.claim_maintenance(task_id,self.authority);(root/'maintenance-cleanup-started').write_text('fixture')
 assert server.stopping.wait(8)
 time.sleep(11.2)
 (root/'maintenance-cleanup-finished').write_text('fixture cleanup complete');self.store.abort_arrangements(task_id)
MaintenancePower.execute=cleanup
server=ControllerServer(root,service);stopped=threading.Event()
signal.signal(signal.SIGTERM,lambda *_:stopped.set())
thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
try:assert stopped.wait(20)
finally:server.shutdown();thread.join()
'''
        process=subprocess.Popen([sys.executable,'-I','-B','-c',program,str(self.root),str(Path(__file__).resolve().parents[1])],cwd=self.root,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        try:
            until=time.monotonic()+3
            while time.monotonic()<until and not (self.root/'maintenance-cleanup-started').exists():time.sleep(.02)
            self.assertTrue((self.root/'maintenance-cleanup-started').exists());process.terminate();out,err=process.communicate(timeout=20)
            self.assertEqual(process.returncode,0,err);self.assertTrue((self.root/'maintenance-cleanup-finished').exists())
        finally:
            if process.poll() is None:process.kill();process.wait()
