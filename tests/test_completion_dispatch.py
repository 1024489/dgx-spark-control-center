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
        self.remote_marker=None;self.lose_reply=False;self.revoke_on_send_capability=False
        fixture.CompletionAcceptanceWiringTests.setUp(self);self.accepted=self.accept();self.calls.clear()
        self.executor.authority=self.service.maintenance_authority
    def runner(self,command,**kwargs):
        request=json.loads(kwargs['input']);method=request['method'];node='worker'
        if method=='power.complete':
            self.calls.append((node,request,kwargs));params=request['params'];root=copy.deepcopy(self.value)
            self.remote_marker=dict(protocol_version=1,scope='power_interlock_release',**params,original_expected_boot=self.intent['expected_boot'],root_receipt=root,interlock_released=True,completed_at=self.now,power_confirmed=False,services_restored=False,business_verified=False)
            if self.lose_reply:raise subprocess.TimeoutExpired(command,kwargs['timeout'])
            return subprocess.CompletedProcess(command,0,json.dumps(dict(version=1,id=request['id'],ok=True,result=self.remote_marker)),'')
        if method=='power.completion':
            self.calls.append((node,request,kwargs));result=dict(protocol_version=1,scope='power_interlock_status',**request['params'],completion=copy.deepcopy(self.remote_marker))
            return subprocess.CompletedProcess(command,0,json.dumps(dict(version=1,id=request['id'],ok=True,result=result)),'')
        response=fixture.CompletionAcceptanceWiringTests.runner(self,command,**kwargs)
        if method=='capabilities':
            body=json.loads(response.stdout);body['result'].update(component_version='0.15.0',power_completion_protocol=1,power_completion_cancel_fence=1,power_completion=True)
            if self.revoke_on_send_capability and hasattr(self,'accepted'):
                with self.service.tasks.connect() as db:
                    row=db.execute('SELECT status FROM maintenance_completion_intents').fetchone()
                    if row and row[0]=='sending':self.server.roles={501:'viewer'}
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
    def test_revocation_after_claim_refuses_before_fixed_node_write(self):
        self.revoke_on_send_capability=True
        with self.assertRaises(UnconfirmedNodeAction):self.send()
        self.assertEqual(self.calls_for('power.complete'),[])
        with self.service.tasks.connect() as db:self.assertEqual(db.execute('SELECT status FROM maintenance_completion_intents').fetchone()[0],'sending')
        self.assertTrue(self.locks())

if __name__=='__main__':unittest.main()
