"""完整原准备计划的服务执行顺序与重开核对；设备动作全部为夹具。"""
import copy
import json
import subprocess
import unittest
from unittest.mock import patch
from controller.errors import UnconfirmedNodeAction
from controller.node_client import load_control
from controller.maintenance_drain import MaintenanceDrainAdapter
import test_legacy as legacy
import test_maintenance_prepared_rpc as rpc
import test_maintenance_transport as wire


class PreparedServicesTests(unittest.TestCase):
    write=rpc.PreparedRPCTests.write
    description=rpc.PreparedRPCTests.description
    call=rpc.PreparedRPCTests.call
    receipt=wire.MaintenanceTransportTests.receipt
    def setUp(self):
        rpc.PreparedRPCTests.setUp(self);self.effects=[];self.cache={};self.lost=None;self.after_effect=lambda kind:None;self.root_actions=['reboot'];self.actor_role='admin'
        result=self.call();self.assertTrue(result['ok'],result);self.plan=result['result'];self.task=self.service.maintenance_store.submit_maintenance('uid:501','services',{k:self.plan[k] for k in ('preview_id','plan_sha256','control_generation')},self.authority)
        from controller.maintenance_preparation import MaintenancePreparations
        self.executor=MaintenancePreparations(self.service,self.authority)
    def authority(self,actor):
        c=load_control(self.root);return dict(role=self.actor_role,read_only=False,power_maintenance=c['power_maintenance'],execution_ready=True,generation=c['generation'])
    def runner(self,command,**kwargs):
        request=json.loads(kwargs['input']);method=request['method'];node='head' if command[0]!='ssh' else 'worker' if command[-2]=='192.0.2.12' else 'business'
        if method in ('action','maintenance.prepare','receipt','maintenance.status'):
            self.calls.append((node,request,kwargs));p=request['params'];action=p['action_id']
            if method in ('receipt','maintenance.status'):
                saved=self.cache.get(action);result=dict(action_id=action,status='succeeded' if saved else 'running',response=copy.deepcopy(saved))
            elif method=='action':
                self.effects.append((node,p['operation'],p['target']));result=legacy.Client(self.reader).call(node,p['operation'],p['target'],expected_boot=p['expected_boot'],require_blocked=p['require_blocked']);self.cache[action]=dict(ok=True,result=copy.deepcopy(result));self.after_effect('action')
            else:
                self.effects.append((node,p['operation'],''));result=self.receipt(p);self.cache[action]=dict(ok=True,result=copy.deepcopy(result));self.after_effect(p['operation'])
                if self.lost==p['operation']:raise subprocess.TimeoutExpired(command,600)
            return subprocess.CompletedProcess(command,0,json.dumps(dict(version=1,id=request['id'],ok=True,result=result)),'')
        value=rpc.PreparedRPCTests.runner(self,command,**kwargs)
        if method=='power.describe':
            body=json.loads(value.stdout);body['result']['actions']=list(self.root_actions);body['result']['root']['actions']=list(self.root_actions);return subprocess.CompletedProcess(command,0,json.dumps(body),'')
        return value
    def execute(self):
        def adapter(*args,**kwargs):return MaintenanceDrainAdapter(*args,sleep=lambda _:None,poll_interval=0,drain_timeout=.05,load_timeout=.05,**kwargs)
        with patch.object(self.service.fleet,'collect',side_effect=lambda nodes,**kwargs:self.reader.collect(nodes)),patch('controller.maintenance_preparation.MaintenanceDrainAdapter',side_effect=adapter):
            return self.executor.prepare_services(self.task['id'])
    def test_vector_closes_before_model_stop_and_aux_only_targets_selected_node(self):
        result=self.execute();self.assertTrue(result['drain']['drain_verified']);self.assertEqual(self.service.tasks.get(self.task['id'])['status'],'running')
        vector=self.effects.index(('head','vector_block',''));stops=[i for i,(_,op,_) in enumerate(self.effects) if op in ('stop','route')];self.assertTrue(stops);self.assertLess(vector,min(stops))
        self.assertEqual([n for n,op,_ in self.effects if op=='auxiliary_stop'],['worker']);self.assertGreater(self.effects.index(('worker','auxiliary_stop','')),max(stops));self.assertEqual(self.reader.values['head']['services']['qwen']['state'],'running')
        self.assertFalse(any(r['method']=='power.schedule' for _,r,_ in self.calls));self.assertFalse(result['power_confirmed'])
    def test_reopened_executor_never_replays_services(self):
        self.execute();before=list(self.effects)
        with self.assertRaises(ValueError):self.execute()
        self.assertEqual(self.effects,before)
    def test_lost_vector_reply_never_stops_models_or_repeats_preparation(self):
        self.lost='vector_block'
        with self.assertRaises(UnconfirmedNodeAction):self.execute()
        self.assertFalse(any(op in ('stop','route','auxiliary_stop') for _,op,_ in self.effects));self.assertEqual(self.service.tasks.get(self.task['id'])['status'],'needs_attention')
        before=list(self.effects)
        with self.assertRaises(ValueError):self.execute()
        self.assertEqual(self.effects,before)
    def test_lost_auxiliary_reply_reconciles_original_without_replaying(self):
        self.lost='auxiliary_stop'
        with self.assertRaises(UnconfirmedNodeAction):self.execute()
        self.assertEqual(self.service.tasks.get(self.task['id'])['status'],'needs_attention');before=list(self.effects);self.control['power_maintenance']=False;self.write('control.json',self.control)
        value=self.executor.reconcile(self.task['id'],'worker','auxiliary_stop');self.assertEqual(value['phase'],'prepared');self.assertEqual(self.effects,before)
        self.service.maintenance_store.request_cancel(self.task['id'],'uid:501',self.authority);self.service.maintenance_store.finish_cancel(self.task['id'],'uid:501',self.authority)
        self.assertTrue(self.service.tasks.checkpoints(self.task['id'])['maintenance-result']['service_recovery_required'])
    def test_changed_root_window_or_preparation_source_refuses_before_lock_or_mutation(self):
        self.bad={'worker-description':dict(manifest_sha256='f'*64)}
        with self.assertRaises(ValueError):self.execute()
        self.assertEqual(self.effects,[])
        with self.service.tasks.connect() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM resource_locks').fetchone()[0],0)
    def test_mode_switch_stays_closed_and_no_entry_is_automatically_reopened(self):
        self.execute();self.assertFalse(load_control(self.root)['enabled']);self.assertFalse(any(op in ('start','open') for _,op,_ in self.effects))
    def test_revoked_original_action_refuses_before_any_service_mutation(self):
        self.root_actions=['poweroff']
        with self.assertRaises(ValueError):self.execute()
        self.assertEqual(self.effects,[])
    def test_root_action_revoked_during_last_preparation_handshake_prevents_prepare(self):
        def revoke(node,method):
            if method=='maintenance.describe' and 'maintenance-preparation-intent:head:vector_block' in self.service.tasks.checkpoints(self.task['id']):self.root_actions=['poweroff']
        self.after=revoke
        with self.assertRaises(UnconfirmedNodeAction):self.execute()
        self.assertFalse(any(operation in ('vector_block','auxiliary_stop') for _,operation,_ in self.effects))
    def test_actor_revoked_during_last_preparation_handshake_cannot_send_prepare(self):
        def revoke(node,method):
            if method=='maintenance.describe' and 'maintenance-preparation-intent:head:vector_block' in self.service.tasks.checkpoints(self.task['id']):self.actor_role='viewer'
        self.after=revoke
        with self.assertRaises(UnconfirmedNodeAction):self.execute()
        self.assertFalse(any(operation in ('vector_block','auxiliary_stop') for _,operation,_ in self.effects))
    def test_cancel_during_last_action_capabilities_prevents_first_node_action(self):
        def cancel(node,method):
            saved=self.service.tasks.checkpoints(self.task['id'])
            if node=='business' and method=='capabilities' and any(k.startswith('node-intent:') for k in saved) and not self.service.tasks.cancel_requested(self.task['id']):self.service.maintenance_store.request_cancel(self.task['id'],'uid:501',self.authority)
        self.after=cancel
        with self.assertRaises(UnconfirmedNodeAction):self.execute()
        self.assertEqual(self.effects,[])
