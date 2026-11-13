"""完整准备来源、固定原请求及关闭后的原状态；传输与设备是夹具。"""
import hashlib
import copy
import json
import subprocess
import unittest
import threading
from unittest.mock import patch
from core.database import canonical
from controller.node_client import NodeController
from controller.errors import UnconfirmedNodeAction
import test_node_client as base

BOOTS={n:f'{i:08x}-1111-4111-8111-111111111111' for i,n in enumerate(('head','worker','business'),1)}
AUX=dict(head=('spark-production-router','spark-vllm-dify-proxy','spark-deepseek-dify-proxy'),worker=('spark-production-relay',))


class MaintenanceTransportTests(unittest.TestCase):
    write=base.NodeClientTests.write
    def setUp(self):
        base.NodeClientTests.setUp(self);self.control.update(enabled=False,power_maintenance=True);self.write('control.json',self.control)
        self.bad={};self.after=lambda node,method:None;self.calls=[];self.reply=None
        from controller.maintenance_transport import MaintenanceControlTransport
        self.transport=MaintenanceControlTransport(self.root,home=self.home,runner=self.runner)
    def description(self,node):
        return dict(protocol_version=1,node_id=node,generation='owner-one',manifest_sha256=hashlib.sha256(node.encode()).hexdigest(),supported=True,enabled=True,operations=['vector_block','auxiliary_stop'] if node=='head' else ['auxiliary_stop'],auxiliary={name:dict(id=hashlib.sha256(name.encode()).hexdigest(),image='sha256:'+'a'*64,config_sha256='b'*64) for name in AUX[node]},reason='ready')
    def runner(self,command,**kwargs):
        request=json.loads(kwargs['input']);node='head' if command[0]!='ssh' else 'worker' if command[-2]=='192.0.2.12' else 'business';method=request['method'];self.calls.append((node,request,kwargs))
        if method=='capabilities':result=dict(node_id=node,role=node,generation='owner-one',component_version='0.11.0',component_digest=hashlib.sha256(('component-'+node).encode()).hexdigest(),enabled=True,writer=dict(prepared=True,owner='manager',generation='owner-one'),maintenance_protocol=1 if node!='business' else None,maintenance_preparation=node!='business');result.update(self.bad.get(node,{}))
        elif method=='maintenance.describe':result=self.description(node);result.update(self.bad.get(node+'-description',{}))
        elif method=='maintenance.prepare':result=self.receipt(request['params']);result.update(self.reply or {})
        else:result=dict(action_id=request['params']['action_id'],status='succeeded',response=dict(ok=True,result=self.receipt(self.original)))
        self.after(node,method);return subprocess.CompletedProcess(command,0,canonical(dict(version=1,id=request['id'],ok=True,result=result)),'')
    def context(self,power_nodes=None,write=False):return self.transport.context(BOOTS,['worker'] if power_nodes is None else power_nodes,write=write)
    def params(self,node='head',operation='vector_block'):
        return dict(node_id=node,generation='owner-one',task_id='1'*32,action_id='2'*32,expected_boot=BOOTS[node],manifest_sha256=self.description(node)['manifest_sha256'],operation=operation)
    def request(self,node='head',operation='vector_block',method='maintenance.prepare'):
        p=self.params(node,operation);return dict(version=1,id='fixed-preparation',method=method,params=p if method=='maintenance.prepare' else {k:p[k] for k in ('node_id','generation','task_id','action_id')})
    def receipt(self,p):
        return dict(protocol_version=1,**p,phase='prepared',steps=['vector-marker','vector-route-drain'] if p['operation']=='vector_block' else [],vector_ingress_closed=p['node_id']=='head',auxiliary_stopped=p['operation']=='auxiliary_stop',services_restored=False,power_confirmed=False,business_verified=False)
    def test_context_freezes_all_roles_and_visible_operations_without_writes(self):
        c=self.context();self.assertEqual(c['roles'],self.control['roles']);self.assertEqual(c['boot_ids'],BOOTS);self.assertEqual(c['power_nodes'],['worker'])
        self.assertEqual(c['operations'],[dict(node_id='head',operation='vector_block'),dict(node_id='worker',operation='auxiliary_stop')]);self.assertEqual(set(c['nodes']),set(BOOTS));self.assertFalse(self.control['enabled'])
        self.assertTrue(all(r['method'] in ('capabilities','maintenance.describe') for _,r,_ in self.calls))
    def test_unsupported_component_protocol_writer_or_manifest_never_becomes_ready(self):
        for change in [dict(component_version='0.10.3'),dict(maintenance_protocol=2),dict(writer={}),dict(component_digest='bad')]:
            self.bad={'head':change}
            with self.subTest(change=change),self.assertRaises(ValueError):self.context(write=True)
        for change in [dict(auxiliary={}),dict(operations=['shell']),dict(supported=False),dict(manifest_sha256='bad')]:
            self.bad={'head-description':change}
            with self.subTest(change=change),self.assertRaises(ValueError):self.context(write=True)
    def test_nonboolean_gate_or_wrong_identity_is_not_accepted(self):
        for change in [dict(maintenance_preparation=1),dict(enabled=1),dict(node_id='worker'),dict(generation='other')]:
            self.bad={'head':change}
            with self.subTest(change=change),self.assertRaises(ValueError):self.context()
    def test_source_or_control_change_during_description_rejects_whole_context(self):
        def change(node,method):
            if method=='maintenance.describe':self.fleet['peers']['worker']['host']='192.0.2.99';self.write('fleet.json',self.fleet)
        self.after=change
        with self.assertRaises(ValueError):self.context()
    def test_component_change_during_last_description_recheck_is_rejected(self):
        self.after=lambda node,method:self.bad.update({node:dict(component_digest='f'*64)}) if method=='maintenance.describe' else None
        with self.assertRaises(ValueError):self.context()
    def test_prepare_is_fixed_original_and_never_uses_mode_gate(self):
        c=self.context();r=self.request();v=self.transport.exchange('head',r,c);self.assertTrue(v['ok']);self.assertTrue(v['result']['vector_ingress_closed']);self.assertFalse(self.control['enabled'])
        self.assertEqual([req for _,req,_ in self.calls if req['method']=='maintenance.prepare'],[r])
    def test_auxiliary_scope_cannot_expand_to_unselected_head(self):
        c=self.context()
        for r in [self.request('head','auxiliary_stop'),dict(self.request(),params=dict(self.params(),command='shutdown')),dict(self.request(),params=dict(self.params(),expected_boot=BOOTS['worker']))]:
            with self.subTest(request=r),self.assertRaises(ValueError):self.transport.exchange(r['params']['node_id'],r,c)
        self.assertFalse(any(r['method']=='maintenance.prepare' for _,r,_ in self.calls))
    def test_changed_node_key_manifest_or_control_blocks_prepare(self):
        c=self.context();self.bad['head-description']=dict(manifest_sha256='f'*64)
        with self.assertRaises(ValueError):self.transport.exchange('head',self.request(),c)
        self.assertFalse(any(r['method']=='maintenance.prepare' for _,r,_ in self.calls))
    def test_reply_drift_does_not_publish_confirmed_preparation(self):
        c=self.context();self.reply=dict(power_confirmed=True)
        with self.assertRaises(ValueError):self.transport.exchange('head',self.request(),c)
    def test_return_source_change_makes_even_positive_reply_unconfirmed(self):
        c=self.context()
        self.after=lambda node,method:self.bad.update({node:dict(component_digest='f'*64)}) if method=='maintenance.prepare' else None
        with self.assertRaises(ValueError):self.transport.exchange('head',self.request(),c)
    def test_closed_switch_still_queries_only_original_status(self):
        c=self.context();self.original=self.params();self.control['power_maintenance']=False;self.write('control.json',self.control)
        r=self.request(method='maintenance.status');v=self.transport.exchange('head',r,c,original=self.original);self.assertEqual(v['result']['status'],'succeeded')
        with self.assertRaises(ValueError):self.transport.exchange('head',self.request(),c)
    def test_missing_boot_duplicate_scope_or_guard_power_target_is_rejected(self):
        from controller.maintenance_transport import validate_context
        c=self.context()
        for change in [dict(boot_ids={}),dict(power_nodes=['business']),dict(power_nodes=['worker','worker']),dict(operations=c['operations']+[dict(node_id='head',operation='auxiliary_stop')])]:
            with self.subTest(change=change),self.assertRaises(ValueError):validate_context(dict(c,**change))
    def test_last_capability_wait_cannot_send_prepare_after_control_closes(self):
        c=self.context();armed=[False];original=self.transport.context
        def context(*args,**kwargs):
            value=original(*args,**kwargs);armed[0]=True;return value
        def close(node,method):
            if armed[0] and node=='business' and method=='capabilities':self.control['power_maintenance']=False;self.write('control.json',self.control)
        self.after=close
        with patch.object(self.transport,'context',side_effect=context),self.assertRaises(ValueError):self.transport.exchange('head',self.request(),c)
        self.assertFalse(any(r['method']=='maintenance.prepare' for _,r,_ in self.calls))
    def action_spy(self):
        sent=[];original=self.runner
        def runner(command,**kwargs):
            request=json.loads(kwargs['input'])
            if request['method']=='action':
                sent.append(command[-2]);return subprocess.CompletedProcess(command,0,canonical(dict(version=1,id=request['id'],ok=True,result=dict(ok=True))),'')
            return original(command,**kwargs)
        self.transport.runner=runner;return sent
    def test_temporary_constructor_fleet_cannot_send_to_unchecked_target(self):
        context=self.context();sent=self.action_spy();changed=copy.deepcopy(self.fleet);changed['peers']['worker']['host']='192.0.2.99';self.write('fleet.json',changed)
        client=self.transport.action_client(self.tasks,self.task['id'],context,lambda:None);self.write('fleet.json',self.fleet)
        NodeController._recorded_call(client,'worker','stop','qwen',expected_boot=BOOTS['worker'],require_blocked=True);self.assertEqual(sent,['192.0.2.12'])
    def test_key_replacement_during_last_admission_prevents_prepare(self):
        context=self.context()
        def replace():
            path=self.root/'ssh/control_ed25519';path.write_text('new-private-identity')
        with self.assertRaises(ValueError):self.transport.exchange('worker',self.request('worker','auxiliary_stop'),context,admit=replace)
        self.assertFalse(any(r['method']=='maintenance.prepare' for _,r,_ in self.calls))
    def test_hosts_replacement_during_last_admission_prevents_action(self):
        context=self.context();sent=self.action_spy()
        client=self.transport.action_client(self.tasks,self.task['id'],context,lambda:(self.root/'ssh/known_hosts').write_text('new-trust-source'))
        with self.assertRaises(UnconfirmedNodeAction):NodeController._recorded_call(client,'worker','stop','qwen',expected_boot=BOOTS['worker'],require_blocked=True)
        self.assertEqual(sent,[])
    def sql_admission_swap(self,action=False):
        context=self.context();entered=threading.Event();proceed=threading.Event();waiting=threading.Event();result=[];sent=self.action_spy() if action else []
        def admission():
            entered.set()
            if not proceed.wait(3):raise ValueError('未解除SQL准入夹具')
            waiting.set()
            with self.tasks.connect(write=True,exclusive=True):pass
        def execute():
            try:
                if action:
                    client=self.transport.action_client(self.tasks,self.task['id'],context,admission);NodeController._recorded_call(client,'worker','stop','qwen',expected_boot=BOOTS['worker'],require_blocked=True)
                else:self.transport.exchange('worker',self.request('worker','auxiliary_stop'),context,admit=admission)
            except (ValueError,UnconfirmedNodeAction):result.append('rejected')
            else:result.append('sent')
        thread=threading.Thread(target=execute);thread.start()
        try:
            self.assertTrue(entered.wait(3))
            with self.tasks.connect() as db:
                db.execute('SELECT * FROM tasks').fetchall();proceed.set();self.assertTrue(waiting.wait(3));thread.join(.06);self.assertTrue(thread.is_alive());(self.root/'ssh/known_hosts').write_text('changed-during-SQL-admission')
        finally:proceed.set();thread.join(6)
        self.assertFalse(thread.is_alive());self.assertEqual(result,['rejected']);self.assertEqual(sent,[]);self.assertFalse(any(r['method']=='maintenance.prepare' for _,r,_ in self.calls))
    def test_actual_sql_admission_wait_cannot_send_prepare_with_replaced_trust(self):self.sql_admission_swap()
    def test_actual_sql_admission_wait_cannot_send_action_with_replaced_trust(self):self.sql_admission_swap(action=True)
