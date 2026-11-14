"""隔离节点固定通道：唯一领取后发送原收尾，丢回执只查询。"""
import copy
import json
import subprocess
import unittest
from unittest.mock import patch
from controller.errors import UnconfirmedNodeAction
import test_completion_acceptance_wiring as fixture


class CompletionDispatchTests(unittest.TestCase):
    write=fixture.CompletionAcceptanceWiringTests.write
    description=fixture.CompletionAcceptanceWiringTests.description
    call=fixture.CompletionAcceptanceWiringTests.call
    receipt=fixture.CompletionAcceptanceWiringTests.receipt
    authority=fixture.CompletionAcceptanceWiringTests.authority
    perform=fixture.CompletionAcceptanceWiringTests.perform
    both=fixture.CompletionAcceptanceWiringTests.both
    locks=fixture.CompletionAcceptanceWiringTests.locks
    observe=fixture.CompletionAcceptanceWiringTests.observe
    new_boot=fixture.CompletionAcceptanceWiringTests.new_boot
    save=fixture.CompletionAcceptanceWiringTests.save
    preview=fixture.CompletionAcceptanceWiringTests.preview
    accept=fixture.CompletionAcceptanceWiringTests.accept
    def setUp(self):
        self.remote_marker=None;self.lose_reply=False;self.revoke_on_send_capability=False;self.late_capabilities=0;self.on_complete=lambda:None;self.fence_capability=1
        fixture.CompletionAcceptanceWiringTests.setUp(self);self.accepted=self.accept();self.calls.clear()
        self.executor.authority=self.service.maintenance_authority
    def runner(self,command,**kwargs):
        request=json.loads(kwargs['input']);method=request['method'];node='worker'
        if method=='power.complete':
            self.calls.append((node,request,kwargs));self.on_complete();params=request['params'];root=copy.deepcopy(self.value)
            self.remote_marker=dict(protocol_version=1,scope='power_interlock_release',**params,original_expected_boot=self.intent['expected_boot'],root_receipt=root,interlock_released=True,completed_at=self.now,power_confirmed=False,services_restored=False,business_verified=False)
            if self.lose_reply:raise subprocess.TimeoutExpired(command,kwargs['timeout'])
            return subprocess.CompletedProcess(command,0,json.dumps(dict(version=1,id=request['id'],ok=True,result=self.remote_marker)),'')
        if method=='power.completion':
            self.calls.append((node,request,kwargs));result=dict(protocol_version=1,scope='power_interlock_status',**request['params'],completion=copy.deepcopy(self.remote_marker))
            return subprocess.CompletedProcess(command,0,json.dumps(dict(version=1,id=request['id'],ok=True,result=result)),'')
        response=fixture.CompletionAcceptanceWiringTests.runner(self,command,**kwargs)
        if method=='capabilities':
            body=json.loads(response.stdout);body['result'].update(component_version='0.15.0',power_completion_protocol=1,power_completion_cancel_fence=self.fence_capability,power_completion=True)
            if self.revoke_on_send_capability and hasattr(self,'accepted') and len(self.calls_for('power.status'))>=2:
                self.late_capabilities+=1
                if self.late_capabilities>=2:self.server.roles={501:'viewer'}
            return subprocess.CompletedProcess(command,0,json.dumps(body),response.stderr)
        return response
    def send(self):
        with patch('time.time',side_effect=lambda:self.now):return self.executor.send_power_completion('uid:501','request-one')
    def readback(self):
        with patch('time.time',side_effect=lambda:self.now):return self.executor.reconcile_power_completion('uid:501','request-one')
    def calls_for(self,method):return [request for _,request,_ in self.calls if request['method']==method]
    def test_send_once_then_readback_exact_original(self):
        locks=list(self.locks());value=self.send();self.assertEqual(value['state'],'confirmed')
        self.assertEqual(value['receipt'],self.remote_marker);self.assertEqual(self.calls_for('power.complete'),[self.accepted['request']])
        self.assertEqual(self.service.tasks.checkpoints(self.task['id'])['maintenance-completion:worker'],self.remote_marker);self.assertEqual(self.locks(),locks)
        with self.assertRaises(ValueError):self.send()
        self.assertEqual(len(self.calls_for('power.complete')),1);self.assertFalse(value['services_restored']);self.assertFalse(value['business_verified'])
    def test_lost_reply_never_resends_and_original_query_can_confirm(self):
        self.lose_reply=True
        with self.assertRaises(UnconfirmedNodeAction):self.send()
        self.assertEqual(len(self.calls_for('power.complete')),1);self.control['completion_recovery']=False;self.write('control.json',self.control)
        self.assertEqual(self.readback()['state'],'confirmed');self.assertEqual(len(self.calls_for('power.complete')),1)
        self.assertTrue(self.locks())
    def test_guard_failure_after_commit_is_reported_as_query_only(self):
        from contextlib import contextmanager
        real=self.service.recovery_control_guard;checks=[]
        @contextmanager
        def guard():
            with real() as check:
                def wrapped():
                    check();checks.append(True)
                    if len(checks)==3:raise ValueError('模拟提交后来源锁失效')
                yield wrapped
        self.service.recovery_control_guard=guard
        with self.assertRaises(UnconfirmedNodeAction):self.send()
        self.assertEqual(len(checks),3);self.assertEqual(self.calls_for('power.complete'),[])
        self.service.recovery_control_guard=real
        with self.service.tasks.connect() as db:self.assertEqual(db.execute('SELECT status FROM maintenance_completion_intents').fetchone()[0],'sending')
        with self.assertRaises(ValueError):self.send()
        self.assertEqual(self.readback()['state'],'pending');self.assertEqual(self.calls_for('power.complete'),[]);self.assertTrue(self.locks())

    def test_guard_exit_failure_after_send_is_reported_as_query_only(self):
        from contextlib import contextmanager
        real=self.service.recovery_control_guard
        @contextmanager
        def guard():
            with real() as check:yield check
            raise ValueError('模拟保护退出故障')
        self.service.recovery_control_guard=guard
        with self.assertRaises(UnconfirmedNodeAction):self.send()
        self.assertEqual(len(self.calls_for('power.complete')),1);self.service.recovery_control_guard=real
        self.assertEqual(self.readback()['state'],'confirmed');self.assertEqual(len(self.calls_for('power.complete')),1)

    def test_node_without_fence_remains_unclaimed(self):
        self.fence_capability=None
        with self.assertRaises(ValueError):self.send()
        with self.service.tasks.connect() as db:self.assertEqual(db.execute('SELECT status FROM maintenance_completion_intents').fetchone()[0],'accepted')
        self.assertEqual(self.calls_for('power.complete'),[]);self.assertTrue(self.locks())
    def test_dispatch_keeps_source_guards_without_holding_database_write_lock(self):
        import fcntl,os,sqlite3
        def inspect():
            with sqlite3.connect(self.service.tasks.path,timeout=.2) as db:
                db.execute('BEGIN IMMEDIATE');self.assertEqual(db.execute('SELECT status FROM maintenance_completion_intents').fetchone()[0],'sending');db.rollback()
            for name in ('control-setup.lock','reader-setup.lock'):
                fd=os.open(self.root/name,os.O_RDWR|os.O_NOFOLLOW)
                try:
                    with self.assertRaises(BlockingIOError):fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                finally:os.close(fd)
        self.on_complete=inspect;self.assertEqual(self.send()['state'],'confirmed')
    def test_parent_and_ordinary_cancel_remain_fenced_during_dispatch(self):
        def inspect():
            with self.assertRaises(ValueError):self.service.tasks.transition(self.task['id'],'verifying','模拟并发迁移')
            with self.assertRaises(ValueError):self.service.maintenance_store.request_cancel(self.task['id'],'uid:501',self.service.maintenance_authority)
            self.assertTrue(self.locks())
        self.on_complete=inspect;self.assertEqual(self.send()['state'],'confirmed')

    def test_overlapping_dispatches_send_only_one_original_request(self):
        import threading
        barrier=threading.Barrier(2);results=[];exchange=self.service.power_transport.exchange
        def simultaneous(node,request,spec,**kwargs):
            if request['method']=='power.status' and not getattr(threading.current_thread(),'sampled',False):
                threading.current_thread().sampled=True;barrier.wait(timeout=5)
            return exchange(node,request,spec,**kwargs)
        def run():
            try:results.append(self.executor.send_power_completion('uid:501','request-one'))
            except Exception as error:results.append(error)
        with patch('time.time',side_effect=lambda:self.now),patch.object(self.service.power_transport,'exchange',side_effect=simultaneous):
            threads=[threading.Thread(target=run) for _ in range(2)]
            for thread in threads:thread.start()
            for thread in threads:thread.join(8)
        self.assertTrue(all(not thread.is_alive() for thread in threads));self.assertEqual(sum(isinstance(value,dict) and value['state']=='confirmed' for value in results),1)
        self.assertEqual(sum(isinstance(value,ValueError) for value in results),1);self.assertEqual(len(self.calls_for('power.complete')),1)

    def test_revocation_after_claim_refuses_before_fixed_node_write(self):
        self.revoke_on_send_capability=True
        with self.assertRaises(UnconfirmedNodeAction):self.send()
        self.assertEqual(self.calls_for('power.complete'),[])
        with self.service.tasks.connect() as db:self.assertEqual(db.execute('SELECT status FROM maintenance_completion_intents').fetchone()[0],'sending')
        self.assertTrue(self.locks())

if __name__=='__main__':unittest.main()
