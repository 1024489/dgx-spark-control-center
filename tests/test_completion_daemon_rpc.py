"""真实Unix身份、后台与固定通道；Node及Root均为隔离夹具。"""
import os
import threading
import time
import unittest
from unittest.mock import patch
from controller.daemon import rpc_exchange
import test_completion_dispatch as dispatch
import test_completion_acceptance_wiring as acceptance


class CompletionDaemonRPCTests(unittest.TestCase):
    write=dispatch.CompletionDispatchTests.write
    description=dispatch.CompletionDispatchTests.description
    call=dispatch.CompletionDispatchTests.call
    receipt=dispatch.CompletionDispatchTests.receipt
    runner=dispatch.CompletionDispatchTests.runner
    authority=dispatch.CompletionDispatchTests.authority
    perform=dispatch.CompletionDispatchTests.perform
    both=dispatch.CompletionDispatchTests.both
    locks=dispatch.CompletionDispatchTests.locks
    observe=dispatch.CompletionDispatchTests.observe
    new_boot=dispatch.CompletionDispatchTests.new_boot
    save=dispatch.CompletionDispatchTests.save
    preview=dispatch.CompletionDispatchTests.preview
    calls_for=dispatch.CompletionDispatchTests.calls_for
    def setUp(self):
        self.remote_marker=None;self.lose_reply=False;self.revoke_on_send_capability=False;self.late_capabilities=0;self.on_complete=lambda:None;self.fence_capability=1
        acceptance.CompletionAcceptanceWiringTests.setUp(self)
        self.service.fleet.collect=lambda nodes,**kwargs:self.reader.collect(nodes)
        self.service.maintenance_health=lambda:dict(self.server.maintenance_worker_state,alive=self.server.maintenance_worker.is_alive() and not self.server.stopping.is_set())
        self.clock_patch=patch('time.time',side_effect=lambda:self.now);self.clock_patch.start()
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start();self.addCleanup(self.stop)
        self.wait_ready()
    def stop(self):
        try:self.server.shutdown();self.thread.join(5);self.assertFalse(self.thread.is_alive())
        finally:self.clock_patch.stop()
    def rpc(self,method,params):return rpc_exchange(self.root/'control.sock',dict(version=1,id='completion-unix',method=method,params=params))
    def wait_ready(self):
        deadline=time.monotonic()+5
        while time.monotonic()<deadline:
            if self.server.maintenance_worker.is_alive() and self.server.maintenance_worker_state.get('status')=='ready':return
            time.sleep(.02)
        self.fail('隔离维护后台未就绪')
    def params(self,key='explicit-one'):
        return dict(task_id=self.task['id'],key=key,preview_id=self.candidate['preview_id'],plan_sha256=self.candidate['plan_sha256'],expected_actor='uid:'+str(os.getuid()))
    def find(self,key='explicit-one'):
        return self.rpc('maintenance.completion.find',dict(task_id=self.task['id'],key=key,expected_actor='uid:'+str(os.getuid())))
    def wait_state(self,key,states):
        deadline=time.monotonic()+5
        while time.monotonic()<deadline:
            result=self.find(key)
            if result['ok'] and result['result']['intent'] is not None and result['result']['intent']['state'] in states:return result['result']['intent']
            time.sleep(.02)
        self.fail('未观察到预期原收尾状态：'+repr(result))
    def test_confirmed_request_is_sent_once_by_background_and_not_replayed(self):
        result=self.rpc('maintenance.completion.accept',self.params());self.assertTrue(result['ok'],result)
        value=self.wait_state('explicit-one',{'confirmed'});self.assertEqual(value['request_id'],result['result']['intent']['request_id'])
        self.assertEqual(len(self.calls_for('power.complete')),1);self.assertTrue(self.locks())
        again=self.rpc('maintenance.completion.accept',self.params());self.assertTrue(again['ok'],again)
        self.assertEqual(again['result']['intent']['request_id'],value['request_id']);self.assertEqual(len(self.calls_for('power.complete')),1)
    def test_lost_node_reply_requires_explicit_original_reconcile_without_resend(self):
        self.lose_reply=True;result=self.rpc('maintenance.completion.accept',self.params());self.assertTrue(result['ok'],result)
        self.wait_state('explicit-one',{'sending'});deadline=time.monotonic()+4
        while time.monotonic()<deadline and len(self.calls_for('power.complete'))<1:time.sleep(.02)
        self.assertEqual(len(self.calls_for('power.complete')),1)
        self.control['completion_recovery']=False;self.write('control.json',self.control)
        params=dict(task_id=self.task['id'],key='explicit-one',expected_actor='uid:'+str(os.getuid()))
        result=self.rpc('maintenance.completion.reconcile',params);self.assertTrue(result['ok'],result);self.assertEqual(result['result']['state'],'confirmed')
        self.assertEqual(len(self.calls_for('power.complete')),1);self.assertTrue(self.locks())
    def test_stale_candidate_or_wrong_identity_never_accepts(self):
        wrong=self.params();wrong['expected_actor']='uid:999';self.assertFalse(self.rpc('maintenance.completion.accept',wrong)['ok'])
        self.now=self.candidate['expires_at']+1;self.assertFalse(self.rpc('maintenance.completion.accept',self.params())['ok'])
        self.assertEqual(self.calls_for('power.complete'),[]);self.assertIsNone(self.find()['result']['intent'])

    def test_restart_does_not_resend_sending_intent(self):
        from controller.daemon import ControllerServer
        self.lose_reply=True;self.assertTrue(self.rpc('maintenance.completion.accept',self.params())['ok'])
        deadline=time.monotonic()+4
        while time.monotonic()<deadline and len(self.calls_for('power.complete'))<1:time.sleep(.02)
        self.assertEqual(len(self.calls_for('power.complete')),1);self.wait_state('explicit-one',{'sending'})
        self.server.shutdown();self.thread.join(5);self.assertFalse(self.thread.is_alive())
        self.server=ControllerServer(self.root,self.service);self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start();self.wait_ready()
        time.sleep(.35);self.assertEqual(len(self.calls_for('power.complete')),1)
        self.assertEqual(self.find()['result']['intent']['state'],'sending');self.assertTrue(self.locks())

    def test_expired_unsent_request_is_explicitly_replaced_through_rpc(self):
        self.fence_capability=None
        first=self.rpc('maintenance.completion.accept',self.params());self.assertTrue(first['ok'],first)
        old=first['result']['intent'];self.now=self.candidate['expires_at']+1
        candidate=self.executor.preview_power_completion(self.task['id'],'worker','uid:501',daemon_lock=self.server.lock,guard=self.service.recovery_control_guard)
        params=dict(task_id=self.task['id'],key='explicit-two',preview_id=candidate['preview_id'],plan_sha256=candidate['plan_sha256'],expected_actor='uid:'+str(os.getuid()),replace_request_id=old['request_id'])
        result=self.rpc('maintenance.completion.replace',params);self.assertTrue(result['ok'],result)
        self.assertEqual(result['result']['intent']['state'],'accepted');self.assertNotEqual(result['result']['intent']['request_id'],old['request_id'])
        self.assertEqual(self.find()['result']['intent']['state'],'replaced');self.assertEqual(self.calls_for('power.complete'),[]);self.assertTrue(self.locks())

if __name__=='__main__':unittest.main()
