"""协调原电源保护收尾通道；需要模式授权，原查询允许关闭后进行。"""
import copy
import json
import subprocess
import unittest
from controller.power_transport import fingerprint
from controller.node_client import load_control
import test_power_transport as fixture

NEW_BOOT='aaaaaaaa-1111-4111-8111-111111111111'


class PowerCompletionTransportTests(unittest.TestCase):
    write=fixture.PowerTransportTests.write
    params=fixture.PowerTransportTests.params
    receipt=fixture.PowerTransportTests.receipt
    def setUp(self):
        self.completion_protocol=1;self.completion_enabled=True;self.bad_marker={};self.no_marker=False;self.before_recovery=True
        fixture.PowerTransportTests.setUp(self);self.version='0.12.0';self.original=dict(self.transport.catalog('worker',True),request=self.params())
        self.before_recovery=False;self.control.update(enabled=True,power_maintenance=False,completion_recovery=True);self.write('control.json',self.control);self.original['recovery_control_sha256']=fingerprint(load_control(self.root))
    def request(self,method='power.complete'):
        params={k:self.params()[k] for k in ('node_id','generation','task_id','action_id')}
        if method=='power.complete':params.update(recovery_id='c'*32,recovery_boot=NEW_BOOT)
        return dict(version=1,id='completion-wire',method=method,params=params)
    def marker(self):
        root=self.receipt();root.update(phase='sent',current_boot=NEW_BOOT)
        value=dict(protocol_version=1,scope='power_interlock_release',**self.request()['params'],original_expected_boot=self.params()['expected_boot'],root_receipt=root,interlock_released=True,completed_at=self.now,power_confirmed=False,services_restored=False,business_verified=False);value.update(self.bad_marker);return value
    def runner(self,command,**kwargs):
        request=json.loads(kwargs['input']);method=request['method']
        if method in ('power.complete','power.completion'):
            self.calls.append((command,request,kwargs));value=self.marker()
            if method=='power.completion':value=dict(protocol_version=1,scope='power_interlock_status',**request['params'],completion=None if self.no_marker else value)
            self.after(method);return subprocess.CompletedProcess(command,0,json.dumps(dict(version=1,id=request['id'],ok=True,result=value)),'')
        value=fixture.PowerTransportTests.runner(self,command,**kwargs)
        if method=='capabilities':
            body=json.loads(value.stdout);body['result'].update(power_maintenance=self.before_recovery and self.enabled,power_completion_protocol=self.completion_protocol,power_completion_cancel_fence=1,power_completion=self.completion_enabled);value=subprocess.CompletedProcess(command,0,json.dumps(body),'')
        return value
    def exchange(self,method='power.complete',**kwargs):return self.transport.exchange('worker',self.request(method),self.original,**kwargs)
    def test_completion_requires_independent_coordinator_switch(self):
        self.control['completion_recovery']=False;self.write('control.json',self.control);self.original['recovery_control_sha256']=fingerprint(load_control(self.root));self.calls.clear()
        with self.assertRaises(ValueError):self.exchange()
        self.assertFalse(any(request['method']=='power.complete' for _,request,_ in self.calls))

    def test_completion_switch_type_and_final_revocation_are_enforced(self):
        for value in (0,1,None,'true'):
            self.control['completion_recovery']=value;self.write('control.json',self.control)
            with self.subTest(value=value),self.assertRaises(ValueError):load_control(self.root)
        self.control['completion_recovery']=True;self.write('control.json',self.control)
        def close():
            self.control['completion_recovery']=False;self.write('control.json',self.control)
        with self.assertRaises(ValueError):self.exchange(admit=close)
        self.assertFalse(any(request['method']=='power.complete' for _,request,_ in self.calls))
        self.assertTrue(self.exchange('power.completion')['ok'])

    def test_mode_authorization_can_complete_after_power_window_closed_without_power_commands(self):
        self.calls.clear();value=self.exchange();self.assertTrue(value['ok']);self.assertTrue(value['result']['interlock_released']);self.assertFalse(value['result']['services_restored']);self.assertFalse(value['result']['power_confirmed']);self.assertEqual([r['method'] for _,r,_ in self.calls],['capabilities','power.complete','capabilities'])
    def test_final_admission_and_original_trust_are_checked_before_write(self):
        def refused():raise ValueError('原恢复已撤销')
        with self.assertRaisesRegex(ValueError,'原恢复已撤销'):self.exchange(admit=refused)
        def changed():(self.root/'ssh/known_hosts').write_text('changed original trust')
        with self.assertRaises(ValueError):self.exchange(admit=changed)
        self.assertFalse(any(r['method']=='power.complete' for _,r,_ in self.calls))
    def test_disabled_mode_or_changed_recovery_control_cannot_release_interlock(self):
        self.control['enabled']=False;self.write('control.json',self.control)
        with self.assertRaises(ValueError):self.exchange()
        self.control.update(enabled=True,downloads=True);self.write('control.json',self.control)
        with self.assertRaises(ValueError):self.exchange()
        self.assertFalse(any(r['method']=='power.complete' for _,r,_ in self.calls))
    def test_completion_send_requires_exact_node_cancel_fence_capability(self):
        original=self.runner
        for value in (None,False,True,0,2,'1'):
            def runner(command,**kwargs):
                result=original(command,**kwargs);body=json.loads(result.stdout)
                if json.loads(kwargs['input'])['method']=='capabilities':body['result']['power_completion_cancel_fence']=value
                return subprocess.CompletedProcess(command,0,json.dumps(body),'')
            self.transport.runner=runner;self.calls.clear()
            with self.subTest(value=value),self.assertRaises(ValueError):self.exchange()
            self.assertFalse(any(request['method']=='power.complete' for _,request,_ in self.calls))
            self.assertTrue(self.exchange('power.completion')['ok'])

    def test_legacy_node_without_fence_field_still_allows_original_receipt_query(self):
        original=self.runner
        def legacy(command,**kwargs):
            result=original(command,**kwargs);body=json.loads(result.stdout)
            if json.loads(kwargs['input'])['method']=='capabilities':body['result'].pop('power_completion_cancel_fence',None)
            return subprocess.CompletedProcess(command,0,json.dumps(body),'')
        self.transport.runner=legacy;self.calls.clear()
        with self.assertRaises(ValueError):self.exchange()
        self.assertTrue(self.exchange('power.completion')['ok'])
        self.assertFalse(any(request['method']=='power.complete' for _,request,_ in self.calls))

    def test_old_component_missing_protocol_or_closed_node_cannot_complete(self):
        for version,protocol,enabled in [('0.11.0',1,True),('0.12.0',None,True),('0.12.0',1,False)]:
            self.version,self.completion_protocol,self.completion_enabled=version,protocol,enabled
            with self.subTest(version=version,protocol=protocol,enabled=enabled),self.assertRaises(ValueError):self.exchange()
        self.assertFalse(any(r['method']=='power.complete' for _,r,_ in self.calls))
    def test_original_completion_query_survives_all_gate_closure_and_has_no_new_action(self):
        self.control['enabled']=False;self.write('control.json',self.control);self.enabled=False;self.completion_enabled=False
        value=self.exchange('power.completion');self.assertTrue(value['ok']);self.assertEqual(value['result']['completion'],self.marker());self.no_marker=True;self.assertIsNone(self.exchange('power.completion')['result']['completion'])
        self.assertFalse(any(r['method'] in ('power.complete','power.schedule','power.cancel','action') for _,r,_ in self.calls))
    def test_wrong_original_or_false_service_completion_is_not_accepted(self):
        for field,value in [('power_confirmed',True),('recovery_boot',self.params()['expected_boot']),('task_id','f'*32),('interlock_released',False)]:
            self.bad_marker={field:value}
            with self.subTest(field=field),self.assertRaises(ValueError):self.exchange('power.completion')
    def test_known_wrong_frozen_component_version_is_rejected_before_any_completion_write(self):
        self.original['component_version']='0.11.0'
        with self.assertRaises(ValueError):self.exchange()
        self.assertFalse(any(request['method']=='power.complete' for _,request,_ in self.calls))
