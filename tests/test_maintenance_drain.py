"""原计划内排空及依赖停止；状态与设备动作均为明确夹具。"""
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from core.maintenance import maintenance_impact
from core.registry import RegistryStore
from controller.maintenance_tasks import MaintenanceStore
from controller.node_client import NodeController
from controller.errors import UnconfirmedNodeAction
import test_legacy as legacy

BOOTS={name:f'{index:08x}-1111-4111-8111-111111111111' for index,name in enumerate(('head','worker','business'),1)}


class Client(legacy.Client):
    call=NodeController.call
    request=NodeController.request
    def __init__(self,reader,store,task_id):
        super().__init__(reader);self.tasks=store;self.task_id=task_id;self.control=dict(enabled=False,power_maintenance=True,generation='drain-owner');self.before=lambda:None
    def command(self,node):return ['fixture',node]
    def exchange(self,node,request,timeout):
        self.before();p=request['params'];value=legacy.Client.call(self,node,p['operation'],p['target'],expected_boot=p['expected_boot'],require_blocked=p['require_blocked'])
        return dict(version=1,id=request['id'],ok=True,result=value)
    def receipt(self,node,params):raise ValueError('注入未找到原回执')


class MaintenanceDrainTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='maintenance-drain-');self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name)
        self.store=MaintenanceStore(self.root/'control.sqlite');self.reader=legacy.Reader();self.doc=legacy.registry();self.doc.pop('revision');self.doc['services'].pop('vector');self.doc['services']['embedding']['protected']=True
        self.permissions=dict(role='admin',read_only=False,power_maintenance=True,execution_ready=True,generation='drain-owner');self.roles=dict(head='head',worker='worker',business='business')
        for node,value in self.reader.values.items():
            if node=='business':value['guard']['boot_id']=BOOTS[node]
            else:value['resources']['boot_id']=BOOTS[node]
        self.reader.values['worker']['services']['embedding'].update(state='running',ready=True)
    def authority(self,actor):return dict(self.permissions)
    def prepare(self):
        RegistryStore(self.store.path).save(self.doc,0);registry=RegistryStore(self.store.path).get();now=time.time();request=dict(action='reboot',nodes=['worker'],registry_revision=1)
        impact=maintenance_impact(registry,request,self.reader.collect(registry['nodes']),'head',now);impact.update(connection_sha256='a'*64,observed_lock_conflicts=[])
        node=dict(node_id='worker',generation='drain-owner',component_version='0.10.3',component_digest='b'*64,transport_pin='c'*64,control_sha256='d'*64,helper_sha256='e'*64,allowed_uid=501,expected_boot=BOOTS['worker'],expires_at=now+600,sampled_at=now,enabled=True,actions=['reboot','poweroff'],reason='ready',status='available')
        plan=self.store.create_preview('admin',request,dict(impact=impact,nodes={'worker':node},execution_available=False,drain_verified=False,power_confirmed=False,business_verified=False),'head',self.authority)
        task=self.store.submit_maintenance('admin','drain-original',{k:plan[k] for k in ('preview_id','plan_sha256','control_generation')},self.authority);self.store.claim_maintenance(task['id'],self.authority)
        self.plan=plan;self.task=task;self.client=Client(self.reader,self.store,task['id'])
        from controller.maintenance_drain import MaintenanceDrainAdapter
        self.adapter=MaintenanceDrainAdapter(self.store,task['id'],self.reader,self.client,self.roles,self.authority,sleep=lambda _:None,poll_interval=0,drain_timeout=.04,load_timeout=.04)
    def test_drain_records_original_intents_and_stops_only_affected_services(self):
        self.prepare();report=self.adapter.run();self.assertTrue(report['drain_verified']);self.assertEqual(report['boot_ids'],BOOTS)
        self.assertEqual(self.store.get(self.task['id'])['status'],'running');self.assertEqual(self.reader.values['head']['services']['qwen']['state'],'running')
        self.assertFalse(any(operation in ('start','open') for _,operation,_ in self.client.calls));self.assertIn(('worker','stop','embedding'),self.client.calls)
        saved=self.store.checkpoints(self.task['id']);intents=[v for k,v in saved.items() if k.startswith('node-intent:')];self.assertEqual(len(intents),len(self.client.calls))
        self.assertTrue(all(v['params']['expected_boot']==BOOTS[v['params']['node_id']] for v in intents))
        self.assertEqual(saved['maintenance-drain-result'],report)
    def test_dependency_stop_precedes_protected_dependency(self):
        self.reader.values['worker']['services']['qwen'].update(state='running',ready=True);self.prepare();self.adapter.run()
        calls=self.client.calls;self.assertLess(calls.index(('worker','stop','qwen')),calls.index(('worker','stop','embedding')))
    def test_maintenance_is_independent_of_mode_gate_and_still_requires_power_gate(self):
        self.prepare();self.adapter.run();self.assertFalse(self.client.control['enabled'])
        with self.assertRaises(ValueError):NodeController.call(self.client,'worker','stop','qwen',expected_boot=BOOTS['worker'],require_blocked=True)
    def test_closed_power_gate_rejects_before_node_intent_or_mutation(self):
        self.prepare();self.client.control['enabled']=True;self.client.control['power_maintenance']=False
        with self.assertRaises(RuntimeError):self.adapter.run()
        self.assertEqual(self.client.calls,[]);self.assertFalse(any(k.startswith('node-intent:') for k in self.store.checkpoints(self.task['id'])))
    def test_drain_cannot_run_twice_or_after_restart(self):
        self.prepare();self.adapter.run();before=list(self.client.calls)
        with self.assertRaises(ValueError):self.adapter.run()
        self.assertEqual(self.client.calls,before)
    def test_unavailable_stop_driver_rejects_before_entry_mutation(self):
        self.doc['services']['embedding'].update(driver='observe',actions=[]);self.prepare()
        with self.assertRaises(ValueError):self.adapter.run()
        self.assertEqual(self.client.calls,[])
    def test_missing_entry_node_in_original_locks_rejects_before_mutation(self):
        self.doc['services']={k:v for k,v in self.doc['services'].items() if k=='embedding'};self.prepare()
        with self.assertRaises(ValueError):self.adapter.run()
        self.assertEqual(self.client.calls,[])
    def test_original_target_boot_change_rejects_before_mutation(self):
        self.prepare();self.reader.values['worker']['resources']['boot_id']='99999999-1111-4111-8111-111111111111'
        with self.assertRaises(ValueError):self.adapter.run()
        self.assertEqual(self.client.calls,[])
    def test_revocation_during_state_read_prevents_next_mutation(self):
        self.prepare();self.reader.hook=lambda:self.permissions.update(role='viewer')
        with self.assertRaises(ValueError):self.adapter.run()
        self.assertEqual(self.client.calls,[])
    def late_change(self,change):
        self.prepare();original=self.adapter._before_write
        def changed():
            original();change()
        self.adapter._before_write=changed
        with self.assertRaises((ValueError,UnconfirmedNodeAction)):self.adapter.run()
        self.assertFalse(any(operation in ('stop','route') for _,operation,_ in self.client.calls))
        self.assertEqual(self.store.get(self.task['id'])['status'],'needs_attention')
    def test_last_stop_sample_with_new_video_request_prevents_stop(self):
        self.late_change(lambda:self.reader.values['worker']['services']['video'].update(running=1))
    def test_last_stop_sample_with_business_entry_reopened_prevents_stop(self):
        self.late_change(lambda:self.reader.values['business']['guard'].update(blocked=False))
    def test_cancel_during_drain_retains_original_locks_and_does_not_stop_services(self):
        self.prepare();self.client.before=lambda:self.store.request_cancel(self.task['id'],'admin',self.authority)
        with self.assertRaises(RuntimeError):self.adapter.run()
        self.assertFalse(any(operation=='stop' for _,operation,_ in self.client.calls));self.assertEqual(self.store.get(self.task['id'])['status'],'needs_attention')
        with self.store.connect() as db:self.assertGreater(db.execute('SELECT COUNT(*) FROM resource_locks').fetchone()[0],0)
    def test_unknown_workflow_queue_does_not_stop_models(self):
        self.prepare();self.reader.values['business']['guard']['active_workflows']=None
        with self.assertRaises(ValueError):self.adapter.run()
        self.assertFalse(any(operation=='stop' for _,operation,_ in self.client.calls));self.assertEqual(self.store.get(self.task['id'])['status'],'needs_attention')
    def test_unconfirmed_node_action_keeps_intent_and_stops_progress(self):
        self.prepare();self.client.before=lambda:(_ for _ in ()).throw(TimeoutError('注入动作及回执通道不可达'))
        with self.assertRaises(UnconfirmedNodeAction):self.adapter.run()
        saved=self.store.checkpoints(self.task['id']);self.assertEqual(len([k for k in saved if k.startswith('node-intent:')]),1)
        self.assertFalse(saved['maintenance-drain-result']['changes_confirmed']);self.assertEqual(self.store.get(self.task['id'])['status'],'needs_attention')
    def test_drain_journal_rejects_injection_duplicate_step_and_revoked_authority(self):
        self.prepare();baseline=dict(registry_revision=1,entries={n:dict(boot_id=BOOTS[n],**({'gates':dict(qwen='open',deepseek='blocked')} if n=='head' else {'blocked':False})) for n in self.roles})
        self.store.begin_drain(self.task['id'],baseline,self.authority)
        def request(**changes):
            params=dict(node_id='worker',generation='drain-owner',task_id=self.task['id'],action_id=uuid.uuid4().hex,operation='block',target='all',expected_boot=BOOTS['worker'],require_blocked=False);params.update(changes)
            return dict(version=1,id=uuid.uuid4().hex,method='action',params=params)
        for change in [dict(operation='start',target='qwen',require_blocked=True),dict(node_id='head',operation='stop',target='qwen',require_blocked=True),dict(expected_boot=BOOTS['head']),dict(command='shutdown')]:
            value=request(**change)
            with self.subTest(change=change),self.assertRaises(ValueError):self.store.record_drain_node_intent(self.task['id'],value['params']['action_id'],value,self.authority)
        value=request();self.store.record_drain_node_intent(self.task['id'],value['params']['action_id'],value,self.authority)
        for same in (value,request()):
            with self.assertRaises(ValueError):self.store.record_drain_node_intent(self.task['id'],same['params']['action_id'],same,self.authority)
        self.permissions['role']='viewer';value=request(node_id='business',target='',expected_boot=BOOTS['business'])
        with self.assertRaises(ValueError):self.store.record_drain_node_intent(self.task['id'],value['params']['action_id'],value,self.authority)
