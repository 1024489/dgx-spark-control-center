"""固定向量入口封闭与辅助停止；设备、Docker、网络均为夹具。"""
import copy
import hashlib
import json
import subprocess
import sqlite3
import threading
import unittest
from contextlib import contextmanager
from unittest.mock import patch
from core.database import canonical,Database
import test_node_power as power

BOOT=power.BOOT
NAMES=dict(head=('spark-deepseek-v4-flash','spark-vllm-dify-proxy','spark-deepseek-dify-proxy','spark-qwen38-daily','spark-production-router'),worker=('spark-deepseek-v4-flash','spark-production-relay','spark-qwen38-daily','spark-production-adapter','spark-production-embedding'))


class MaintenanceControlTests(unittest.TestCase):
    setUp_power=power.NodePowerTests.setUp
    runner=power.NodePowerTests.runner
    save_policy=power.NodePowerTests.save_policy
    def setUp(self):
        self.setUp_power();self.effects=[];self.marker=False;self.blocked_probe=True;self.hook=lambda kind:None;self.set_role('head')
    def set_role(self,role):
        self.node.policy['role']=role;self.items={};expected={}
        for index,name in enumerate(NAMES[role],1):
            item=dict(Id=str(index)*64,Name='/'+name,Image='sha256:'+'a'*64,Config=dict(Image='fixture'),HostConfig={},State=dict(Running=name in ('spark-production-router','spark-vllm-dify-proxy','spark-deepseek-dify-proxy','spark-production-relay'),Paused=False,Restarting=False,Status='running' if name in ('spark-production-router','spark-vllm-dify-proxy','spark-deepseek-dify-proxy','spark-production-relay') else 'exited'))
            self.items[item['Id']]=item;expected[name]=dict(id=item['Id'],image=item['Image'],config_sha256=hashlib.sha256(json.dumps([item['Config'],item['HostConfig']],sort_keys=True).encode()).hexdigest())
        self.manifest=dict(role=role,containers=expected);(self.legacy/'manifest.json').write_text(canonical(self.manifest));self.node.policy['manifest_sha256']=hashlib.sha256((self.legacy/'manifest.json').read_bytes()).hexdigest();self.save_policy()
        self.raw=dict(role=role,files_match=True,resources=dict(boot_id=BOOT),containers={n:dict(running=self.items[v['id']]['State']['Running'],identity_matches=True) for n,v in expected.items()},engines=dict(qwen=dict(running=False),deepseek=dict(running=False)),gates=dict(qwen='blocked',deepseek='blocked'),route=dict(mode='head',verified=True),video=dict(active=False,service_state='inactive',blocked=True))
        self.params=dict(node_id='worker',generation='owner-one',task_id='task-one',action_id='prep-'+role,expected_boot=BOOT,manifest_sha256=self.node.policy['manifest_sha256'],operation='vector_block' if role=='head' else 'auxiliary_stop')
        self.node.invoke=self.invoke;self.node.runner=self.run_command;self.node.require_writer=lambda:None;self.node.writer_state=lambda:dict(prepared=True,owner='manager',generation='owner-one');self.reloaded=False
    def invoke(self,operation,target=''):
        if operation=='status':self.hook('status');return copy.deepcopy(self.raw)
        raise AssertionError('维护不通过名称调用旧路由变更')
    def read(self,kind,identity,**kwargs):self.assertEqual(kind,'container');self.hook('inspect');return copy.deepcopy(self.items[identity])
    def run_command(self,args,**kwargs):
        self.assertEqual(args[:2],['/usr/bin/docker','--host=unix:///var/run/docker.sock']);self.assertNotIn('shell',kwargs)
        if args[2]=='top':
            self.assertEqual(args[4:],['-eo','pid,args']);return subprocess.CompletedProcess(args,0,'PID COMMAND\n'+('222' if self.reloaded else '111')+' nginx: worker process\n','')
        if args[2]=='exec':
            if args[4]=='touch':
                self.assertEqual(args[4:],['touch','/tmp/spark-usage-embedding-maintenance']);self.marker=True;self.effects.append(('marker',args[3]))
            elif args[4:]==['nginx','-t','-c','/config/nginx.conf']:pass
            else:
                self.assertEqual(args[4:],['nginx','-s','reload','-c','/config/nginx.conf']);self.reloaded=True;self.effects.append(('reload',args[3]));self.hook('reload')
        else:
            self.assertEqual(args[2:7],['stop','--signal','SIGQUIT' if args[-1]==self.manifest['containers'].get('spark-production-router',self.manifest['containers'].get('spark-production-relay'))['id'] else 'SIGTERM','--timeout','-1'])
            identity=args[-1];item=self.items[identity];self.effects.append(('stop',identity));item['State'].update(Running=False,Status='exited');self.raw['containers'][item['Name'][1:]]['running']=False
        self.hook('command');return subprocess.CompletedProcess(args,0,'','')
    def call(self,method='maintenance.prepare',params=None):
        import agents.maintenance_control as control
        def probe():self.hook('probe');return self.blocked_probe
        with patch.object(control,'read_docker_json',side_effect=self.read),patch.object(control,'probe_blocked',side_effect=probe):
            return self.node.handle(dict(version=1,id='maintenance-control',method=method,params=self.params if params is None else params))
    def test_closed_description_is_readonly_and_has_exact_manifest_scope(self):
        self.power['enabled']=False;self.save_policy();v=self.call('maintenance.describe',{});self.assertTrue(v['ok'],v);v=v['result']
        self.assertFalse(v['enabled']);self.assertEqual(v['operations'],['vector_block','auxiliary_stop']);self.assertEqual(v['manifest_sha256'],self.params['manifest_sha256']);self.assertEqual(self.effects,[])
        self.assertFalse((self.state_dir/'actions.sqlite').exists())
    def test_vector_gate_is_recorded_before_reload_and_cached_after_closure(self):
        v=self.call();self.assertTrue(v['ok'],v);self.assertTrue(v['result']['vector_ingress_closed']);self.assertFalse(v['result']['auxiliary_stopped'])
        self.assertEqual([x[0] for x in self.effects],['marker','reload']);self.power['enabled']=False;self.save_policy();self.assertEqual(self.call(),v)
        self.assertEqual([x[0] for x in self.effects],['marker','reload'])
    def test_head_auxiliary_stop_requires_original_vector_gate_then_only_aux_ids(self):
        self.assertTrue(self.call()['ok']);self.params.update(action_id='aux-head',operation='auxiliary_stop');v=self.call();self.assertTrue(v['ok'],v);self.assertTrue(v['result']['auxiliary_stopped'])
        self.assertEqual({identity for op,identity in self.effects if op=='stop'},{self.manifest['containers'][n]['id'] for n in ('spark-production-router','spark-vllm-dify-proxy','spark-deepseek-dify-proxy')})
        self.assertFalse(v['result']['power_confirmed']);self.assertFalse(v['result']['business_verified'])
    def test_worker_only_stops_registered_relay_after_models_and_video_stop(self):
        self.set_role('worker');v=self.call();self.assertTrue(v['ok'],v);self.assertEqual(self.effects,[('stop',self.manifest['containers']['spark-production-relay']['id'])])
    def test_head_auxiliary_without_original_vector_gate_never_stops(self):
        self.params.update(operation='auxiliary_stop');self.assertFalse(self.call()['ok']);self.assertEqual(self.effects,[])
    def test_busy_models_video_unknown_or_identity_drift_prevents_aux_stop(self):
        self.set_role('worker')
        for kind in ('model','video','identity'):
            self.params['action_id']='busy-'+kind
            old=copy.deepcopy(self.raw)
            if kind=='model':self.raw['engines']['qwen']['running']=True
            elif kind=='video':self.raw['video']['active']=True
            else:self.raw['containers']['spark-production-relay']['identity_matches']=False
            with self.subTest(kind=kind):self.assertFalse(self.call()['ok']);self.assertEqual(self.effects,[])
            self.raw=old
    def test_injected_fields_or_wrong_original_boot_manifest_or_role_never_write(self):
        for change in [dict(command='shutdown'),dict(node_id='other'),dict(manifest_sha256='f'*64),dict(expected_boot='aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'),dict(operation='start'),dict(operation='vector_block',target='other')]:
            with self.subTest(change=change):self.assertFalse(self.call(params=dict(self.params,**change))['ok']);self.assertEqual(self.effects,[])
        self.node.policy['role']='business';self.save_policy();self.assertFalse(self.call()['ok']);self.assertEqual(self.effects,[])
    def test_unknown_or_duplicate_manifest_id_is_unsupported(self):
        self.manifest['containers']['unregistered']=copy.deepcopy(next(iter(self.manifest['containers'].values())))
        (self.legacy/'manifest.json').write_text(canonical(self.manifest));self.node.policy['manifest_sha256']=hashlib.sha256((self.legacy/'manifest.json').read_bytes()).hexdigest();self.save_policy()
        value=self.call('maintenance.describe',{});self.assertTrue(value['ok'],value);self.assertFalse(value['result']['supported']);self.assertFalse(self.call()['ok']);self.assertEqual(self.effects,[])
    def test_non503_gate_probe_never_claims_vector_closed_or_allows_replay(self):
        self.blocked_probe=False;v=self.call();self.assertFalse(v['ok']);count=len(self.effects);self.blocked_probe=True;self.assertFalse(self.call()['ok']);self.assertEqual(len(self.effects),count)
    def test_lost_stop_response_retains_unconfirmed_intent_and_does_not_repeat(self):
        self.set_role('worker');self.hook=lambda kind:(_ for _ in ()).throw(subprocess.TimeoutExpired('fixed-stop',120)) if kind=='command' else None
        v=self.call();self.assertFalse(v['ok']);count=len(self.effects);self.hook=lambda _:None;self.assertFalse(self.call()['ok']);self.assertEqual(len(self.effects),count)
        refs={k:self.params[k] for k in ('node_id','generation','task_id','action_id')};status=self.call('maintenance.status',refs);self.assertTrue(status['ok']);self.assertEqual(status['result']['status'],'unconfirmed')
    def test_revoke_during_last_state_or_docker_read_prevents_effect(self):
        for target in ('status','inspect'):
            self.power['enabled']=True;self.save_policy();self.hook=lambda kind:self.power.update(enabled=False) or self.save_policy() if kind==target else None
            with self.subTest(target=target):self.assertFalse(self.call()['ok']);self.assertEqual(self.effects,[])
            self.hook=lambda _:None
    def test_changed_inspected_identity_or_running_model_cannot_be_adopted(self):
        self.set_role('worker');self.items[self.manifest['containers']['spark-production-relay']['id']]['Image']='sha256:'+'b'*64
        self.assertFalse(self.call()['ok']);self.assertEqual(self.effects,[])
    def test_another_pending_node_intent_blocks_new_preparation(self):
        with self.node.journal().connect(write=True) as db:db.execute('INSERT INTO node_actions VALUES (?,?,?,NULL)',('pending',canonical(dict(kind='power.schedule')),'running'))
        self.assertFalse(self.call()['ok']);self.assertEqual(self.effects,[])
    def test_original_id_cannot_be_rebound_to_other_phase_or_task(self):
        self.assertTrue(self.call()['ok']);count=len(self.effects)
        for change in (dict(operation='auxiliary_stop'),dict(task_id='another')):
            with self.subTest(change=change):self.assertFalse(self.call(params=dict(self.params,**change))['ok']);self.assertEqual(len(self.effects),count)
    def test_pending_preparation_blocks_new_open_and_runtime_but_allows_original_status(self):
        self.set_role('worker');self.hook=lambda kind:(_ for _ in ()).throw(TimeoutError('停止回执丢失')) if kind=='command' else None
        self.assertFalse(self.call()['ok']);self.hook=lambda _:None;before=list(self.effects)
        self.node.invoke=lambda operation,target='':self.effects.append(('unexpected',operation)) or dict(ok=True)
        params=dict(node_id='worker',generation='owner-one',task_id='new-task',action_id='new-open',operation='open',target='all',expected_boot=BOOT,require_blocked=False)
        self.assertFalse(self.call('action',params)['ok']);self.assertEqual(self.effects,before)
        from agents.runtime_control import operation_lock
        with self.assertRaises(ValueError):
            with operation_lock(self.node):pass
    def test_identity_change_after_step_intent_prevents_stop(self):
        self.set_role('worker');saved=[False];connect=Database.connect
        @contextmanager
        def traced(database,*args,**kwargs):
            with connect(database,*args,**kwargs) as db:
                db.set_trace_callback(lambda sql:saved.__setitem__(0,True) if sql.startswith('INSERT INTO maintenance_steps') else None);yield db
        def change(kind):
            if kind=='inspect' and saved[0]:self.items[self.manifest['containers']['spark-production-relay']['id']]['Image']='sha256:'+'b'*64
        self.hook=change
        with patch.object(Database,'connect',traced):self.assertFalse(self.call()['ok']);self.assertEqual(self.effects,[])
    def test_reopened_vector_gate_prevents_head_auxiliary_stop(self):
        self.assertTrue(self.call()['ok']);self.params.update(action_id='aux-reopened',operation='auxiliary_stop');self.blocked_probe=False;before=list(self.effects)
        self.assertFalse(self.call()['ok']);self.assertEqual(self.effects,before)
    def test_description_does_not_advertise_enabled_without_manager_writer(self):
        self.node.writer_state=lambda:dict(prepared=True,owner='legacy',generation='owner-one')
        self.assertFalse(self.call('maintenance.describe',{})['result']['enabled'])
    def test_manifest_read_cannot_bind_replaced_bytes_to_original_hash(self):
        original=self.node.check_pins
        def replace():
            original();changed=copy.deepcopy(self.manifest);changed['containers']['spark-production-router']['id']='f'*64;(self.legacy/'manifest.json').write_text(canonical(changed))
        with patch.object(self.node,'check_pins',side_effect=replace):self.assertFalse(self.call('maintenance.describe',{})['result']['supported'])
    def test_actual_route_mode_change_during_reload_is_not_confirmed(self):
        self.hook=lambda kind:self.raw['route'].update(mode='production') if kind=='reload' else None
        value=self.call();self.assertFalse(value['ok']);self.assertFalse(value['result']['vector_ingress_closed'])
    def test_route_change_while_last_http_probe_waits_is_not_confirmed(self):
        probes=[]
        def change(kind):
            if kind=='probe':
                probes.append(1)
                if len(probes)==2:self.raw['route'].update(mode='production')
        self.hook=change;value=self.call();self.assertFalse(value['ok']);self.assertFalse(value['result']['vector_ingress_closed'])
    def test_policy_closes_during_last_source_pin_check_before_stop(self):
        self.set_role('worker');armed=[False];saved=[False];pins=[];original=self.node.check_pins;connect=Database.connect
        @contextmanager
        def traced(database,*args,**kwargs):
            with connect(database,*args,**kwargs) as db:
                db.set_trace_callback(lambda sql:saved.__setitem__(0,True) if sql.startswith('INSERT INTO maintenance_steps') else None);yield db
        def hook(kind):
            if kind=='inspect' and saved[0]:armed[0]=True
        def check():
            original()
            if armed[0]:
                pins.append(1)
                if len(pins)==2:
                    current=json.loads((self.state_dir/'policy.json').read_text());current['power']['enabled']=False;(self.state_dir/'policy.json').write_text(canonical(current))
        self.hook=hook
        with patch.object(Database,'connect',traced),patch.object(self.node,'check_pins',side_effect=check):self.assertFalse(self.call()['ok']);self.assertEqual(self.effects,[])
    def test_auxiliary_restart_during_later_stop_never_confirms_all_stopped(self):
        self.assertTrue(self.call()['ok']);self.params.update(action_id='aux-restart',operation='auxiliary_stop')
        def restart(kind):
            if kind=='command' and sum(op=='stop' for op,_ in self.effects)>=2:
                identity=self.manifest['containers']['spark-production-router']['id'];self.items[identity]['State'].update(Running=True,Status='running');self.raw['containers']['spark-production-router']['running']=True
        self.hook=restart;value=self.call();self.assertFalse(value['ok']);self.assertFalse(value['result']['auxiliary_stopped'])
    def sqlite_publish_wait(self,change,final=False):
        self.node.journal();reader=sqlite3.connect(self.state_dir/'actions.sqlite',check_same_thread=False,isolation_level=None,timeout=1);locked=threading.Event();waiting=threading.Event();probes=[];result=[];connect=Database.connect
        def hold(kind):
            if kind=='probe':
                probes.append(1)
                if len(probes)==2 and not final:reader.execute('BEGIN');reader.execute('SELECT * FROM node_actions').fetchall();locked.set()
        @contextmanager
        def traced(database,*args,**kwargs):
            if (args and args[0] or kwargs.get('write')) and locked.is_set():waiting.set()
            finished=[]
            with connect(database,*args,**kwargs) as db:
                db.set_trace_callback(lambda sql:finished.append(True) if sql.startswith('UPDATE maintenance_steps') and 'vector-route-drain' in sql else None);yield db
            if final and finished and not locked.is_set():reader.execute('BEGIN');reader.execute('SELECT * FROM node_actions').fetchall();locked.set()
        self.hook=hold
        with patch.object(Database,'connect',traced):
            thread=threading.Thread(target=lambda:result.append(self.call()));thread.start()
            try:
                self.assertTrue(waiting.wait(3));thread.join(.06);self.assertTrue(thread.is_alive());change()
            finally:reader.rollback();locked.clear();thread.join(6);reader.close()
        self.assertFalse(thread.is_alive());self.assertEqual(len(result),1);self.assertFalse(result[0]['ok'],result[0])
    def test_actual_shared_reader_commit_wait_cannot_publish_changed_route(self):
        self.sqlite_publish_wait(lambda:self.raw['route'].update(mode='production'))
    def test_actual_shared_reader_commit_wait_cannot_publish_changed_boot(self):
        self.sqlite_publish_wait(lambda:self.raw['resources'].update(boot_id='99999999-1111-4111-8111-111111111111'))
    def test_final_action_publish_wait_rechecks_route_after_all_steps_confirmed(self):
        self.sqlite_publish_wait(lambda:self.raw['route'].update(mode='production'),final=True)
