"""协调器只读核对节点联锁：来源、原范围和回执均不可漂移。"""
import copy
import json
import subprocess
import unittest
from core.database import canonical
import test_maintenance_transport as fixture

class RecoveryInterlockTransportTests(unittest.TestCase):
    def setUp(self):
        self.f=fixture.MaintenanceTransportTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.node='worker';self.boot=fixture.BOOTS[self.node];self.task='a'*32;self.action='b'*32
        self.actions=[dict(kind='action',params=dict(node_id=self.node,generation='owner-one',task_id=self.task,action_id=self.action,operation='stop',target='qwen',expected_boot=self.boot,require_blocked=True))]
        self.response=dict(node_id=self.node,generation='owner-one',task_id=self.task,current_boot=self.boot,power_state='no_intent',action_states={self.action:'confirmed'},runtime_driver_verified=False,current_services_verified=False,execution_available=False,services_restored=False,business_verified=False,scope='maintenance_recovery_interlocks',checked_at=1000.0,runtime_ledger_checked=True)
        self.caps=dict(component_version='0.16.0',maintenance_recovery_interlock_protocol=1,maintenance_recovery_interlocks=True)
        self.f.bad[self.node]=self.caps
        original=self.f.runner
        def runner(command,**kwargs):
            req=json.loads(kwargs['input'])
            if req['method']!='maintenance.recovery.interlocks':return original(command,**kwargs)
            self.f.calls.append((self.node,req,kwargs));self.f.after(self.node,req['method'])
            return subprocess.CompletedProcess(command,0,canonical(dict(version=1,id=req['id'],ok=True,result=self.response)),'')
        self.f.transport.runner=runner
        self.transport=self.f.transport
    def read(self):
        return self.transport.recovery_interlocks(self.node,self.task,self.boot,self.actions,clock=lambda:1000.0)
    def test_fixed_read_binds_current_source_and_never_claims_restoration(self):
        result=self.read();self.assertEqual(result['evidence'],self.response)
        self.assertEqual(result['source']['component_version'],'0.16.0')
        self.assertEqual([r['method'] for _,r,_ in self.f.calls],['capabilities','maintenance.recovery.interlocks','capabilities'])
        self.assertFalse(result['evidence']['execution_available'])
    def test_rejects_stale_forged_or_expanded_receipts(self):
        for change in [dict(task_id='c'*32),dict(current_boot=fixture.BOOTS['head']),dict(action_states={}),dict(power_state='released'),dict(checked_at=900),dict(execution_available=True),dict(runtime_ledger_checked=1),dict(extra='bad')]:
            before=self.response;self.response=dict(before,**change)
            with self.subTest(change=change),self.assertRaises(ValueError):self.read()
            self.response=before
    def test_rejects_wrong_protocol_source_or_writer(self):
        for change in [dict(component_version='0.15.0'),dict(maintenance_recovery_interlock_protocol=True),dict(maintenance_recovery_interlocks=False),dict(writer={}),dict(component_digest='bad')]:
            self.f.bad[self.node]=dict(self.caps,**change)
            with self.subTest(change=change),self.assertRaises(ValueError):self.read()
        self.f.bad[self.node]=self.caps
        self.f.after=lambda node,method:self.f.bad[node].update(component_digest='f'*64) if method=='maintenance.recovery.interlocks' else None
        with self.assertRaises(ValueError):self.read()
    def test_rejects_other_task_duplicate_and_unrecognized_intent(self):
        for actions in [self.actions+self.actions, [dict(kind='action',params=dict(self.actions[0]['params'],task_id='c'*32))], [dict(kind='shell',params=self.actions[0]['params'])]]:
            self.actions=actions
            with self.subTest(actions=actions),self.assertRaises(ValueError):self.read()
