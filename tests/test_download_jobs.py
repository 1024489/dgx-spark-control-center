"""后台长请求与原节点状态/信号协作，观察歧义不重发下载。"""
import copy
import subprocess
import threading
import unittest

from controller.download_tasks import Downloads
from unittest.mock import patch
import test_download_tasks as fixture


class DownloadJobsTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixture.DownloadTaskTests();self.fixture.setUp();self.addCleanup(self.fixture.doCleanups);self.store=self.fixture.store
        self.calls=[];self.on_run=None;self.on_verify=None;self.latest=None;self.delayed=False;self.stop_seen=False;self.failed_status=False;self.closed=False;self.pause_completes=False;self.finished=threading.Event();self.node_completed=False;self.verify_delayed=False;self.verify_stop_seen=False
        self.jobs=Downloads(self.store,self,self.fixture.authority);plan=self.fixture.preview();self.task_id=self.fixture.submit(plan)['id']

    def catalog(self,node,write=False):return copy.deepcopy(self.fixture.catalog)

    def exchange(self,node,request,spec,*,cancel_event=None):
        method=request['method'];self.calls.append(copy.deepcopy(request));self.assertEqual(node,'worker');self.assertEqual(request['params']['task_id'],self.task_id)
        if method=='download.run':
            self.latest=self.fixture.report(self.task_id,'running')
            if self.on_run:self.on_run()
            if self.delayed:
                self.assertIsNotNone(cancel_event)
                for unused in range(300):
                    if self.finished.wait(timeout=.01):return dict(ok=True,result=self.latest)
                    if cancel_event.is_set():break
                else:raise AssertionError('本次调用未被回收')
                self.stop_seen=True;raise subprocess.TimeoutExpired('fixed',3)
            self.node_completed=True;return dict(ok=True,result=self.fixture.report(self.task_id))
        if method=='download.status':
            if self.failed_status:return dict(ok=False,error=dict(code='control_rejected'))
            return dict(ok=True,result=self.latest)
        if method=='download.signal':
            self.latest=self.fixture.report(self.task_id,'paused' if request['params']['command']=='pause' else 'cancelled')
            if self.pause_completes:self.finished.set()
            return dict(ok=True,result=self.latest)
        if method=='download.close':
            self.closed=True;self.latest=self.fixture.report(self.task_id,'succeeded' if self.node_completed else 'cancelled');return dict(ok=True,result=self.latest)
        if method=='download.verify':
            if self.on_verify:self.on_verify()
            if self.verify_delayed:
                if cancel_event is None:raise AssertionError('长核验未提供本次调用取消信号')
                if not cancel_event.wait(timeout=3):raise AssertionError('核验调用未被回收')
                self.verify_stop_seen=True;raise subprocess.TimeoutExpired('verify',3)
            return dict(ok=True,result=self.fixture.verification(self.task_id))
        raise AssertionError(method)

    def test_background_run_verifies_and_registers_without_mac_client(self):
        self.jobs.run(self.task_id,poll_interval=.01)
        self.assertEqual(self.store.get(self.task_id)['status'],'succeeded');self.assertEqual(self.fixture.count('download_assets'),1);self.assertEqual(self.fixture.count('resource_locks'),0)
        self.assertEqual([r['method'] for r in self.calls],['download.run','download.verify'])

    def test_ambiguous_long_call_queries_same_action_without_repeating_run(self):
        def lost():raise subprocess.TimeoutExpired('fixed',1)
        self.on_run=lost;self.jobs.run(self.task_id,poll_interval=.01)
        self.assertEqual(self.store.get(self.task_id)['status'],'needs_attention');self.assertEqual(self.fixture.count('resource_locks'),2)
        self.assertEqual([r['method'] for r in self.calls].count('download.run'),1);self.assertIn('download.status',[r['method'] for r in self.calls])

    def test_cancel_before_request_arrival_closes_original_and_reaps_local_call(self):
        self.delayed=True;self.failed_status=True;self.on_run=lambda:self.store.signal_download(self.task_id,'cancel',self.fixture.authority)
        self.jobs.run(self.task_id,poll_interval=.01)
        self.assertTrue(self.closed);self.assertTrue(self.stop_seen);self.assertEqual(self.store.get(self.task_id)['status'],'cancelled');self.assertEqual(self.fixture.count('resource_locks'),0)
        self.assertEqual([r['method'] for r in self.calls].count('download.run'),1);self.assertEqual(self.fixture.count('download_assets'),0)

    def test_permission_revocation_requests_pause_and_keeps_original_locks(self):
        self.delayed=True;self.on_run=lambda:self.fixture.state.update(role='operator')
        self.jobs.run(self.task_id,poll_interval=.01)
        self.assertTrue(self.stop_seen);self.assertEqual(self.fixture.count('resource_locks'),2);self.assertEqual(self.fixture.count('download_assets'),0)
        self.assertEqual(self.store.download(self.task_id)['command'],'pause');self.assertIn('download.signal',[r['method'] for r in self.calls])
        self.assertEqual(self.store.get(self.task_id)['status'],'needs_attention')

    def test_user_pause_waits_for_original_run_response_and_preserves_paused_state(self):
        self.delayed=True;self.pause_completes=True;self.on_run=lambda:self.store.signal_download(self.task_id,'pause',self.fixture.authority)
        self.jobs.run(self.task_id,poll_interval=.01)
        self.assertFalse(self.stop_seen);self.assertEqual(self.store.get(self.task_id)['status'],'paused');self.assertEqual(self.fixture.count('resource_locks'),2);self.assertEqual(self.fixture.count('download_assets'),0)

    def test_shutdown_keeps_unconfirmed_remote_intent_and_reaps_local_call(self):
        self.delayed=True;stopping=threading.Event();self.on_run=stopping.set
        self.jobs.run(self.task_id,poll_interval=.01,stopping=stopping)
        self.assertTrue(self.stop_seen);self.assertEqual(self.store.get(self.task_id)['status'],'needs_attention');self.assertEqual(self.fixture.count('resource_locks'),2)
        self.assertEqual([r['method'] for r in self.calls].count('download.run'),1)

    def test_reconcile_after_coordinator_restart_reads_original_without_restart(self):
        self.store.claim_download(self.task_id,self.fixture.authority);self.store.begin_download(self.task_id,self.fixture.authority);self.store.reconcile_interrupted();self.store.reconcile_download_calls();self.latest=self.fixture.report(self.task_id,'running')
        self.jobs.reconcile(self.task_id)
        self.assertEqual(self.store.get(self.task_id)['status'],'needs_attention');self.assertEqual([r['method'] for r in self.calls],['download.status']);self.assertEqual(self.fixture.count('resource_locks'),2)

    def test_reconcile_completed_node_requires_new_verify_before_asset(self):
        self.store.claim_download(self.task_id,self.fixture.authority);self.store.begin_download(self.task_id,self.fixture.authority);self.store.reconcile_interrupted();self.store.reconcile_download_calls();self.latest=self.fixture.report(self.task_id)
        self.jobs.reconcile(self.task_id)
        self.assertEqual(self.store.get(self.task_id)['status'],'succeeded');self.assertEqual([r['method'] for r in self.calls],['download.status','download.verify'])

    def reconcile_revoked(self,change):
        self.store.claim_download(self.task_id,self.fixture.authority);self.store.begin_download(self.task_id,self.fixture.authority);self.store.reconcile_interrupted();self.store.reconcile_download_calls();self.latest=self.fixture.report(self.task_id,'running');self.fixture.state.update(change)
        self.jobs.reconcile(self.task_id);self.assertEqual(self.store.download(self.task_id)['command'],'pause');self.assertEqual(self.store.get(self.task_id)['status'],'needs_attention');self.assertEqual(self.fixture.count('resource_locks'),2)
        self.assertEqual([r['method'] for r in self.calls],['download.signal']);self.assertEqual(self.fixture.count('download_assets'),0)

    def test_reconcile_after_restart_with_revoked_actor_requests_original_pause(self):self.reconcile_revoked(dict(role='operator'))
    def test_reconcile_after_restart_with_download_switch_closed_requests_original_pause(self):self.reconcile_revoked(dict(downloads=False))

    def cancel_during_verify(self,recovery):
        self.on_verify=lambda:self.store.signal_download(self.task_id,'cancel',self.fixture.authority)
        if recovery:
            self.store.claim_download(self.task_id,self.fixture.authority);self.store.begin_download(self.task_id,self.fixture.authority);self.store.reconcile_interrupted();self.store.reconcile_download_calls();self.latest=self.fixture.report(self.task_id);self.node_completed=True;self.jobs.reconcile(self.task_id)
        else:self.jobs.run(self.task_id,poll_interval=.01)
        self.assertTrue(self.closed);self.assertEqual(self.store.get(self.task_id)['status'],'cancelled');self.assertEqual(self.fixture.count('resource_locks'),0);self.assertEqual(self.fixture.count('download_assets'),0)
        self.assertEqual(self.store.download(self.task_id)['report']['state'],'succeeded');self.assertEqual(self.calls[-1]['method'],'download.close')

    def test_cancel_during_run_verification_closes_completed_node_and_skips_asset(self):self.cancel_during_verify(False)
    def test_cancel_during_reconcile_verification_closes_completed_node_and_skips_asset(self):self.cancel_during_verify(True)

    def test_concurrent_reconcile_closure_reaps_original_pending_call(self):
        self.delayed=True
        def close_elsewhere():
            self.store.signal_download(self.task_id,'cancel',self.fixture.authority);self.jobs.reconcile(self.task_id)
        self.on_run=close_elsewhere;self.jobs.run(self.task_id,poll_interval=.01)
        self.assertTrue(self.closed);self.assertTrue(self.stop_seen);self.assertEqual(self.store.get(self.task_id)['status'],'cancelled');self.assertEqual(self.fixture.count('resource_locks'),0)

    def test_shutdown_during_long_verify_reaps_call_and_keeps_unknown_locks(self):
        self.verify_delayed=True;stopping=threading.Event();self.on_verify=stopping.set
        self.jobs.run(self.task_id,poll_interval=.01,stopping=stopping)
        self.assertTrue(self.verify_stop_seen);self.assertEqual(self.store.get(self.task_id)['status'],'needs_attention');self.assertEqual(self.fixture.count('resource_locks'),2);self.assertEqual(self.fixture.count('download_assets'),0)

    def test_revocation_during_long_verify_reaps_call_and_keeps_unknown_locks(self):
        self.verify_delayed=True;self.on_verify=lambda:self.fixture.state.update(role='operator')
        self.jobs.run(self.task_id,poll_interval=.01)
        self.assertTrue(self.verify_stop_seen);self.assertEqual(self.store.get(self.task_id)['status'],'needs_attention');self.assertEqual(self.store.download(self.task_id)['command'],'pause');self.assertEqual(self.fixture.count('download_assets'),0)

    def test_verify_receive_time_is_frozen_before_monitor_authority_delay(self):
        ready=threading.Event();checking=threading.Event();received=threading.Event();delayed=[False];original=self.fixture.authority
        def verify():ready.set();self.assertTrue(checking.wait(timeout=2))
        def authority(actor):
            if ready.is_set() and not delayed[0]:
                delayed[0]=True;checking.set();received.wait(timeout=.1);self.fixture.now=1121.
            return original(actor)
        def now():
            value=self.fixture.now
            if threading.current_thread().name=='download-verify':received.set()
            return value
        self.on_verify=verify;self.jobs.authority=authority
        with patch('controller.download_tasks.time.time',side_effect=now):self.jobs.run(self.task_id,poll_interval=.01)
        self.assertEqual(self.store.get(self.task_id)['status'],'needs_attention');self.assertEqual(self.fixture.count('resource_locks'),2);self.assertEqual(self.fixture.count('download_assets'),0)

    def test_acknowledged_pause_is_not_resent_but_new_user_pause_gets_new_fence(self):
        self.store.claim_download(self.task_id,self.fixture.authority);self.store.begin_download(self.task_id,self.fixture.authority);self.store.signal_download(self.task_id,'pause',self.fixture.authority);self.latest=self.fixture.report(self.task_id,'running')
        self.jobs.reconcile(self.task_id);first=self.store.download(self.task_id);self.assertTrue(first['command_ack']);self.jobs.reconcile(self.task_id)
        self.assertEqual([r['method'] for r in self.calls],['download.signal','download.status'])
        self.store.signal_download(self.task_id,'pause',self.fixture.authority);second=self.store.download(self.task_id);self.assertNotEqual(first['command_id'],second['command_id']);self.assertFalse(second['command_ack']);self.jobs.reconcile(self.task_id)
        self.assertEqual([r['method'] for r in self.calls].count('download.signal'),2)

    def test_unconfirmed_close_never_finishes_cancel_or_releases_locks(self):
        self.store.claim_download(self.task_id,self.fixture.authority);self.store.begin_download(self.task_id,self.fixture.authority);self.store.signal_download(self.task_id,'cancel',self.fixture.authority);self.latest=self.fixture.report(self.task_id,'running');original=self.exchange
        def denied(node,request,spec,**kwargs):
            if request['method']=='download.close':return dict(ok=False,error=dict(code='control_rejected'))
            return original(node,request,spec,**kwargs)
        self.exchange=denied;self.jobs.reconcile(self.task_id)
        self.assertEqual(self.fixture.count('resource_locks'),2);self.assertEqual(self.store.get(self.task_id)['status'],'needs_attention')
