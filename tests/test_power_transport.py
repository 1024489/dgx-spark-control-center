"""协调固定电源通道绑定原设备、组件、授权窗口和原回执；命令均为夹具。"""
import copy
import hashlib
import json
import subprocess
import time
import unittest
from unittest.mock import patch
from core.database import canonical
from controller.node_client import load_control
from controller.rpc import RPCService, Principal
import test_node_client as fixture
import test_maintenance_impact_rpc as maintenance
import test_provision_controls as provisioning
import test_control_setup as setup_fixture

BOOT='11111111-2222-4333-8444-555555555555'


class PowerTransportTests(unittest.TestCase):
    write=fixture.NodeClientTests.write
    def setUp(self):
        fixture.NodeClientTests.setUp(self)
        self.control.update(enabled=False,power_maintenance=True);self.write('control.json',self.control)
        self.enabled=True;self.version='0.10.3';self.digest='a'*64;self.helper='b'*64;self.bad={};self.after=lambda _:None;self.lost=False
        self.now=time.time();self.expires=self.now+600
        self.description=dict(protocol_version=1,node_id='worker',generation='owner-one',enabled=True,actions=['reboot','poweroff'],reason='ready',root=dict(protocol_version=1,node_id='worker',generation='owner-one',enabled=True,actions=['reboot','poweroff'],reason='ready',allowed_uid=501,expires_at=self.expires,sampled_at=self.now,boot_id=BOOT,helper_sha256=self.helper))
        from controller.power_transport import PowerControlTransport
        self.transport=PowerControlTransport(self.root,home=self.home,runner=self.runner)
    def params(self):return dict(node_id='worker',generation='owner-one',task_id='1'*32,action_id='2'*32,action='reboot',expected_boot=BOOT)
    def request(self,method='power.schedule'):
        params=self.params()
        if method!='power.schedule':params={key:params[key] for key in ('node_id','generation','task_id','action_id')}
        return dict(version=1,id='power',method=method,params=params)
    def receipt(self):
        params=self.params();return dict(params,protocol_version=1,phase='arranged',unit='spark-maint-'+hashlib.sha256(b'worker:'+b'2'*32).hexdigest(),created_at=self.now,not_before=self.now+60,cancel_before=self.now+55,current_boot=BOOT,execution_revoked=False,timer_stop_confirmed=False,power_confirmed=False,business_verified=False)
    def runner(self,command,**kwargs):
        request=json.loads(kwargs['input']);self.calls.append((command,request,kwargs));method=request['method']
        if method=='capabilities':
            result=dict(node_id='worker',role='worker',generation='owner-one',enabled=self.enabled,component_version=self.version,component_digest=self.digest,writer=dict(prepared=True,owner='manager' if self.enabled else 'legacy',generation='owner-one'),power_protocol=1,power_maintenance=self.enabled)
        elif method=='power.describe':result=copy.deepcopy(self.description)
        else:
            if self.lost:raise subprocess.TimeoutExpired(command,kwargs['timeout'])
            result=self.receipt();result.update(self.bad)
        self.after(method)
        return subprocess.CompletedProcess(command,0,canonical(dict(version=1,id=request['id'],ok=True,result=result)),'')
    def spec(self):return dict(self.transport.catalog('worker',write=True),request=self.params())
    def test_independent_switch_is_strict_and_never_enables_modes(self):
        self.assertTrue(self.transport.ready());self.assertFalse(self.control['enabled'])
        for value in (False,True,0,None,'true'):
            self.control['power_maintenance']=value;self.write('control.json',self.control)
            if type(value) is bool:self.assertEqual(load_control(self.root)['power_maintenance'],value)
            else:
                with self.assertRaises(ValueError):load_control(self.root)
    def test_previous_node_release_can_read_original_but_cannot_start_power(self):
        self.version='0.10.1';spec=dict(self.transport.catalog('worker'),request=self.params())
        self.assertTrue(self.transport.exchange('worker',self.request('power.status'),spec)['ok'])
        with self.assertRaises(ValueError):self.transport.exchange('worker',self.request(),spec)
        self.assertFalse(any(item[1]['method']=='power.schedule' for item in self.calls))
    def test_catalog_binds_node_component_helper_uid_boot_and_window(self):
        value=self.transport.catalog('worker',write=True)
        for key,expected in dict(node_id='worker',generation='owner-one',component_digest=self.digest,helper_sha256=self.helper,allowed_uid=501,expected_boot=BOOT,expires_at=self.expires).items():self.assertEqual(value[key],expected)
        self.assertEqual(value['actions'],['reboot','poweroff']);self.assertIn('transport_pin',value);self.assertIn('control_sha256',value)
        self.assertEqual([item[1]['method'] for item in self.calls],['capabilities','power.describe','capabilities'])
    def test_fixed_schedule_uses_dedicated_key_and_keeps_power_unconfirmed(self):
        spec=self.spec();result=self.transport.exchange('worker',self.request(),spec)
        self.assertTrue(result['ok']);self.assertFalse(result['result']['power_confirmed']);self.assertFalse(result['result']['business_verified'])
        command,request,kwargs=next(item for item in reversed(self.calls) if item[1]['method']=='power.schedule');self.assertIn(str(self.root/'ssh/control_ed25519'),command);self.assertIn('StrictHostKeyChecking=yes',command);self.assertNotIn('shell',kwargs);self.assertEqual(request,self.request())
    def test_node_011_keeps_original_power_protocol_and_complete_cancel_wire(self):
        self.version='0.11.0';spec=self.spec();self.assertTrue(self.transport.exchange('worker',self.request(),spec)['ok'])
        self.control['power_maintenance']=False;self.write('control.json',self.control)
        self.assertTrue(self.transport.exchange('worker',self.request('power.cancel'),spec)['ok'])
        sent=[request for _,request,_ in self.calls if request['method']=='power.cancel'];self.assertEqual(sent,[dict(self.request('power.cancel'),params=self.params())])
    def test_closed_node_returns_closed_description_without_root_identity(self):
        self.enabled=False;self.description.update(enabled=False,actions=[],reason='closed',root=None)
        result=self.transport.catalog('worker');self.assertFalse(result['enabled']);self.assertIsNone(result['helper_sha256']);self.assertIsNone(result['expected_boot'])
        with self.assertRaises(ValueError):self.transport.catalog('worker',write=True)
    def test_injected_command_scope_or_different_original_is_rejected_before_network(self):
        spec=self.spec()
        for change in [dict(node_id='head'),dict(task_id='3'*32),dict(action_id='4'*32),dict(action='poweroff'),dict(expected_boot='aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'),dict(command='shutdown')]:
            count=len(self.calls)
            with self.subTest(change=change),self.assertRaises(ValueError):self.transport.exchange('worker',dict(self.request(),params=dict(self.params(),**change)),spec)
            self.assertEqual(len(self.calls),count)
        with self.assertRaises(ValueError):self.transport.catalog('business')
    def test_changed_component_helper_boot_uid_or_window_never_schedules(self):
        spec=self.spec()
        for field,value in [('helper_sha256','f'*64),('boot_id','aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'),('allowed_uid',502),('expires_at',self.expires+1)]:
            old=self.description['root'][field];self.description['root'][field]=value
            with self.subTest(field=field),self.assertRaises(ValueError):self.transport.exchange('worker',self.request(),spec)
            self.description['root'][field]=old
        self.digest='f'*64
        with self.assertRaises(ValueError):self.transport.exchange('worker',self.request(),spec)
        self.assertFalse(any(item[1]['method']=='power.schedule' for item in self.calls))
    def test_stale_invalid_or_incoherent_root_description_is_rejected(self):
        base=copy.deepcopy(self.description)
        for change in [dict(sampled_at=self.now-60),dict(expires_at=self.now+89),dict(allowed_uid=True),dict(helper_sha256='bad'),dict(generation='other'),dict(boot_id='bad'),dict(enabled=False)]:
            self.description=copy.deepcopy(base);self.description['root'].update(change)
            with self.subTest(change=change),self.assertRaises(ValueError):self.transport.catalog('worker',write=True)
    def test_control_closes_while_describe_waits_and_no_schedule_is_sent(self):
        spec=self.spec()
        def close(method):
            if method=='power.describe':self.control['power_maintenance']=False;self.write('control.json',self.control)
        self.after=close
        with self.assertRaises(ValueError):self.transport.exchange('worker',self.request(),spec)
        self.assertFalse(any(item[1]['method']=='power.schedule' for item in self.calls))
    def test_component_changes_during_describe_are_rejected_before_schedule(self):
        spec=self.spec()
        def changed(method):
            if method=='power.describe':self.digest='f'*64
        self.after=changed
        with self.assertRaises(ValueError):self.transport.exchange('worker',self.request(),spec)
        self.assertFalse(any(item[1]['method']=='power.schedule' for item in self.calls))
    def test_component_changes_during_return_keep_original_result_unconfirmed(self):
        spec=self.spec()
        for method in ('power.status','power.schedule'):
            self.digest='a'*64
            def changed(actual):
                if actual==method:self.digest='f'*64
            self.after=changed
            with self.subTest(method=method),self.assertRaises(ValueError):self.transport.exchange('worker',self.request(method),spec)
    def test_original_status_and_cancel_survive_switch_and_root_window_closure(self):
        spec=self.spec();self.control['power_maintenance']=False;self.write('control.json',self.control);self.enabled=False
        self.description.update(enabled=False,actions=[],reason='closed',root=None);self.calls.clear()
        for method in ('power.status','power.cancel'):self.assertTrue(self.transport.exchange('worker',self.request(method),spec)['ok'])
        self.assertEqual([item[1]['method'] for item in self.calls],['capabilities','power.status','capabilities','capabilities','power.cancel','capabilities'])
    def test_cancel_transmits_complete_original_to_fence_late_node_acceptance(self):
        spec=self.spec();self.transport.exchange('worker',self.request('power.cancel'),spec)
        sent=next(item[1] for item in reversed(self.calls) if item[1]['method']=='power.cancel')
        self.assertEqual(sent['params'],self.params())
    def test_receipt_binding_unknown_phase_or_false_success_is_not_accepted(self):
        spec=self.spec()
        for change in [dict(task_id='3'*32),dict(unit='foreign'),dict(phase='completed'),dict(power_confirmed=True),dict(business_verified=True),dict(execution_revoked=True),dict(not_before=self.now+59),dict(extra=True)]:
            self.bad=change
            with self.subTest(change=change),self.assertRaises(ValueError):self.transport.exchange('worker',self.request('power.status'),spec)
    def test_connection_change_during_receipt_is_unconfirmed_and_schedule_is_never_retried(self):
        spec=self.spec();self.lost=True
        with self.assertRaises(subprocess.TimeoutExpired):self.transport.exchange('worker',self.request(),spec)
        self.assertEqual(sum(item[1]['method']=='power.schedule' for item in self.calls),1)
        self.lost=False
        def change(method):
            if method=='power.status':(self.root/'ssh/control_ed25519').write_text('changed')
        self.after=change
        with self.assertRaises(ValueError):self.transport.exchange('worker',self.request('power.status'),spec)
    def test_provision_and_takeover_accept_only_explicitly_closed_power_switch(self):
        fixture=provisioning.ProvisionControlTests();fixture.setUp();provisioning.provision.validate_control(fixture.config,dict(fixture.control,power_maintenance=False))
        base=dict(fixture.control,power_maintenance=False);self.assertEqual(setup_fixture.setup.closed_control(base)['power_maintenance'],False)
        for value in (True,0,None,'false'):
            with self.subTest(value=value),self.assertRaises(ValueError):setup_fixture.setup.closed_control(dict(base,power_maintenance=value))

    def test_final_schedule_admission_can_refuse_after_network_checks(self):
        spec=self.spec();admissions=[]
        def admit():
            admissions.append(len(self.calls));raise ValueError('原维护已取消')
        with self.assertRaisesRegex(ValueError,'原维护已取消'):self.transport.exchange('worker',self.request(),spec,admit=admit)
        self.assertEqual(len(admissions),1);self.assertFalse(any(r['method']=='power.schedule' for _,r,_ in self.calls))

    def test_admission_cannot_replace_trust_and_then_send_to_changed_source(self):
        spec=self.spec()
        def admit():(self.root/'ssh/known_hosts').write_text('changed trust')
        with self.assertRaises(ValueError):self.transport.exchange('worker',self.request(),spec,admit=admit)
        self.assertFalse(any(r['method']=='power.schedule' for _,r,_ in self.calls))

    def test_schedule_admission_is_after_last_network_check_and_before_same_client_send(self):
        spec=self.spec();order=[]
        self.after=lambda method:order.append(method)
        result=self.transport.exchange('worker',self.request(),spec,admit=lambda:order.append('admit'))
        self.assertTrue(result['ok']);self.assertEqual(order.count('admit'),1);self.assertEqual(order[order.index('admit')+1],'power.schedule')


class PowerPreflightRPCTests(unittest.TestCase):
    write=PowerTransportTests.write
    runner=PowerTransportTests.runner
    params=PowerTransportTests.params
    receipt=PowerTransportTests.receipt
    def setUp(self):
        PowerTransportTests.setUp(self);self.tasks.transition(self.task['id'],'failed','结束隔离模式夹具');self.service=RPCService(self.root);self.doc=maintenance.document();self.service.registry.save(self.doc,0);self.observed=maintenance.samples(self.doc)
        from controller.power_transport import configure_power_transport
        configure_power_transport(self.service,self.root,home=self.home,runner=self.runner)
    def call_rpc(self,params=None,method='maintenance.power.preflight'):
        return self.service.handle(dict(version=1,id='power-preflight',method=method,params=params or dict(action='reboot',nodes=['worker'],registry_revision=1)),Principal('uid:501','viewer'))
    def test_rpc_preflight_combines_impact_and_authority_without_tasks_or_power(self):
        with self.service.tasks.connect() as db:before={table:db.execute('SELECT COUNT(*) FROM '+table).fetchone()[0] for table in ('tasks','task_events','resource_locks')}
        with patch.object(self.service.fleet,'collect',return_value=self.observed):result=self.call_rpc()
        self.assertTrue(result['ok'],result);value=result['result'];self.assertEqual(value['impact']['power_nodes'],['worker']);self.assertTrue(value['nodes']['worker']['enabled']);self.assertFalse(value['execution_available'])
        self.assertFalse(value['drain_verified']);self.assertFalse(value['power_confirmed']);self.assertFalse(any(item[1]['method'] not in ('capabilities','power.describe') for item in self.calls))
        with self.service.tasks.connect() as db:after={table:db.execute('SELECT COUNT(*) FROM '+table).fetchone()[0] for table in before}
        self.assertEqual(before,after)
    def test_rpc_registry_change_during_handshake_invalidates_whole_preflight(self):
        def change(method):
            if method=='power.describe':self.service.registry.save(self.doc,1)
        self.after=change
        with patch.object(self.service.fleet,'collect',return_value=self.observed):self.assertFalse(self.call_rpc()['ok'])
    def test_rpc_closed_transport_and_unsupported_targets_do_not_offer_execution(self):
        self.service.power_transport=None
        with patch.object(self.service.fleet,'collect',return_value=self.observed):result=self.call_rpc()
        self.assertTrue(result['ok'],result);self.assertEqual(result['result']['nodes']['worker']['status'],'unavailable');self.assertFalse(result['result']['execution_available'])
        self.assertFalse(self.call_rpc(dict(action='reboot',nodes=['business'],registry_revision=1))['ok'])
    def test_rpc_capability_reports_preflight_but_never_execution(self):
        caps=self.service.handle(dict(version=1,id='caps',method='system.capabilities',params={}),Principal('uid:501','viewer'))['result']
        self.assertIs(caps.get('maintenance_power_preflight'),True);self.assertEqual(caps['maintenance_actions'],[])
