"""Node固定电源协议与root回执联调；全部系统命令为合成驱动。"""
import copy,hashlib,json,os,sqlite3,subprocess,tempfile,time,unittest
from pathlib import Path
from unittest.mock import patch
from agents.control_rpc import ControlNode
from agents import power_worker
from core.database import canonical
from writer_fixture import prepare_writer
from test_power_worker import SystemFixture, BOOT, NEXT_BOOT


class NodePowerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='node-power-');self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name).resolve();self.legacy=self.root/'legacy';self.legacy.mkdir()
        names=('remote_agent.py','resources.py','production_routes.py','power_control.py')
        for name in names:(self.legacy/name).write_text('# 仅隔离控制源\n')
        (self.legacy/'manifest.json').write_text('{"role":"worker","containers":{}}')
        self.policy=dict(version=1,node_id='worker',role='worker',legacy_root=str(self.legacy),files={name:hashlib.sha256((self.legacy/name).read_bytes()).hexdigest() for name in names},manifest_sha256=hashlib.sha256((self.legacy/'manifest.json').read_bytes()).hexdigest(),generation='owner-one',enabled=True)
        self.state_dir=self.root/'node';prepare_writer(self.policy,self.state_dir)
        self.now=time.time();self.mono=200.;self.os=SystemFixture();self.calls=[];self.tamper=lambda _method,value:value;self.after=lambda _method:None;self.lost=False
        self.sha=hashlib.sha256(Path(power_worker.__file__).read_bytes()).hexdigest();self.power=dict(enabled=True,helper_sha256=self.sha)
        self.root_policy=dict(version=1,node_id='worker',generation='owner-one',allowed_uid=os.getuid(),enabled=True,actions=['reboot','poweroff'],expires_at=self.now+300)
        self.root_queue=power_worker.PowerQueue(self.root/'privileged-fixture',lambda:copy.deepcopy(self.root_policy),runner=self.os,boot_id=lambda:BOOT,wall_clock=lambda:self.now,monotonic=lambda:self.mono)
        self.node_state=dict(boot_id=BOOT,blocked=True,idle=True)
        self.node=ControlNode(self.policy,self.state_dir,runner=self.runner,state_reader=lambda:dict(self.node_state))
        self.node.policy['power']=self.power;self.node.power_identity=lambda expected:dict(sha256=self.sha,device=1,inode=2)
        self.node.power_state=lambda:dict(self.node_state);self.save_policy()
        self.params=dict(node_id='worker',generation='owner-one',task_id='task-one',action_id='action-one',action='reboot',expected_boot=BOOT)
    def save_policy(self):
        path=self.state_dir/'policy.json';path.write_text(canonical(self.node.policy));path.chmod(0o600)
    def ref(self):return {key:self.params[key] for key in ('node_id','generation','task_id','action_id')}
    def call(self,method='power.schedule',params=None):return self.node.handle(dict(version=1,id='node-power',method=method,params=self.params if params is None else params))
    def runner(self,args,**kwargs):
        self.calls.append((list(args),copy.deepcopy(kwargs)))
        if args[0] != '/usr/bin/sudo':
            self.assertIn(args[-2],('stop','block'),'未完成维护时不允许打开入口或新增负载')
            return subprocess.CompletedProcess(args,0,'{"ok":true}','')
        self.assertEqual(args,['/usr/bin/sudo','-n','--','/usr/local/libexec/sparkmanager-power.py'])
        request=json.loads(kwargs['input']);method=request['method'];value=getattr(self.root_queue,method)(request['params'],caller_uid=os.getuid())
        value=self.tamper(method,value);self.after(method)
        if method=='schedule' and self.lost:raise subprocess.TimeoutExpired(args,20)
        return subprocess.CompletedProcess(args,0,json.dumps(dict(version=1,id=request['id'],ok=True,result=value)),'')
    def test_default_capability_is_closed_and_does_not_invoke_root_helper(self):
        self.power['enabled']=False;self.save_policy();caps=self.call('capabilities',{})['result']
        self.assertEqual(caps.get('power_protocol'),1);self.assertFalse(caps.get('power_maintenance'))
        result=self.call('power.describe',{});self.assertTrue(result['ok'],result);self.assertFalse(result['result']['enabled']);self.assertEqual(result['result']['actions'],[]);self.assertEqual(self.calls,[])
    def test_live_describe_and_schedule_bind_root_boot_scope_and_keep_node_pending(self):
        info=self.call('power.describe',{});self.assertTrue(info['ok'],info);self.assertTrue(info['result']['enabled'])
        value=self.call();self.assertTrue(value['ok'],value);self.assertEqual(value['result']['phase'],'arranged');self.assertFalse(value['result']['power_confirmed'])
        with self.node.journal().connect() as db:self.assertEqual(db.execute('SELECT status FROM node_actions').fetchone()[0],'running')
        self.assertEqual(self.os.calls[-1][0],'/usr/bin/systemctl')
    def test_exact_schedule_retry_is_cached_even_after_gate_closed_without_resending(self):
        first=self.call();self.assertTrue(first['ok'],first);count=len(self.calls)
        self.power['enabled']=False;self.node.policy['enabled']=False;self.save_policy()
        self.assertEqual(self.call(),first);self.assertEqual(len(self.calls),count)
        self.assertFalse(self.call(params=dict(self.params,action='poweroff'))['ok']);self.assertEqual(len(self.calls),count)
    def test_invalid_scope_uid_paths_and_commands_never_query_root(self):
        for change in [dict(node_id='head'),dict(generation='wrong'),dict(expected_boot='bad'),dict(action='halt'),dict(action_id='../escape'),dict(path='/'),dict(caller_uid=0),dict(command='shutdown')]:
            with self.subTest(change=change):self.assertFalse(self.call(params=dict(self.params,**change))['ok'])
        self.assertEqual(self.calls,[])
    def test_node_control_writer_busy_or_nonempty_state_blocks_schedule(self):
        for field,value in [('blocked',False),('idle',False),('boot_id',NEXT_BOOT)]:
            self.node_state[field]=value
            with self.subTest(field=field):self.assertFalse(self.call()['ok'])
            self.node_state.update(boot_id=BOOT,blocked=True,idle=True)
        owner=self.state_dir/'writer.json';data=json.loads(owner.read_text());owner.write_text(json.dumps(dict(data,owner='legacy')))
        self.assertFalse(self.call()['ok']);self.assertEqual(self.calls,[])
    def test_power_policy_schema_accepts_exact_closed_pin_and_rejects_unknown_fields(self):
        policy=copy.deepcopy(self.node.policy);policy['power']['enabled']=False
        ControlNode(policy,self.state_dir,runner=self.runner,state_reader=lambda:dict(self.node_state))
        for power in [True,dict(enabled='yes',helper_sha256=self.sha),dict(enabled=True,helper_sha256='bad'),dict(self.power,path='/tmp/helper')]:
            with self.subTest(power=power),self.assertRaises(ValueError):ControlNode(dict(policy,power=power),self.state_dir)
    def test_wrong_root_source_uid_generation_window_or_extra_fields_are_rejected(self):
        changes=[dict(helper_sha256='b'*64),dict(allowed_uid=os.getuid()+1),dict(boot_id=NEXT_BOOT),dict(generation='other'),dict(sampled_at=self.now-60),dict(secret='never-return')]
        for change in changes:
            self.tamper=lambda method,value,c=change:dict(value,**c) if method=='describe' else value
            with self.subTest(change=change):self.assertFalse(self.call()['ok'])
        self.assertTrue(all(json.loads(item[1]['input'])['method']=='describe' for item in self.calls))
    def test_policy_or_legacy_source_change_during_root_handshake_never_schedules(self):
        def change(method):
            if method=='describe':self.power['enabled']=False;self.save_policy()
        self.after=change;self.assertFalse(self.call()['ok']);self.assertTrue(all(json.loads(k['input'])['method']=='describe' for _,k in self.calls))
    def assert_final_handshake_rechecks(self,field,value):
        def change(method):
            if method=='describe' and len(self.calls)==2:self.node_state[field]=value
        self.after=change;result=self.call()
        self.assertFalse(result['ok'],result)
        self.assertEqual([json.loads(k['input'])['method'] for _,k in self.calls],['describe','describe'])
    def test_final_root_handshake_rechecks_local_gate_before_schedule(self):self.assert_final_handshake_rechecks('blocked',False)
    def test_final_root_handshake_rechecks_local_idle_before_schedule(self):self.assert_final_handshake_rechecks('idle',False)
    def test_final_root_handshake_rechecks_local_boot_before_schedule(self):self.assert_final_handshake_rechecks('boot_id',NEXT_BOOT)
    def assert_final_state_rechecks_authority(self,change):
        calls=[]
        def observed():
            calls.append(1)
            if len(calls)==3:change()
            return dict(self.node_state)
        self.node.power_state=observed;result=self.call();self.assertFalse(result['ok'],result)
        self.assertFalse(any(json.loads(kwargs['input'])['method']=='schedule' for _,kwargs in self.calls))
    def test_final_state_wait_cannot_outlive_closed_node_policy(self):
        def close():self.power['enabled']=False;self.save_policy()
        self.assert_final_state_rechecks_authority(close)
    def test_final_state_wait_cannot_outlive_writer_handoff(self):
        def close():
            path=self.state_dir/'writer.json';value=json.loads(path.read_text());value['owner']='legacy';path.write_text(canonical(value))
        self.assert_final_state_rechecks_authority(close)
    def test_final_state_wait_cannot_outlive_root_helper_identity(self):
        def changed():self.node.power_identity=lambda expected:dict(sha256=self.sha,device=1,inode=3)
        self.assert_final_state_rechecks_authority(changed)
    def test_real_head_status_stopped_ingress_is_closed_without_live_exec_marker(self):
        from agents.power_control import state
        names=('spark-qwen38-daily','spark-deepseek-v4-flash','spark-vllm-dify-proxy','spark-deepseek-dify-proxy','spark-production-router')
        self.node.policy['role']='head';manifest=dict(role='head',containers={name:{} for name in names});(self.legacy/'manifest.json').write_text(json.dumps(manifest))
        raw=dict(role='head',files_match=True,containers={name:dict(identity_matches=True,running=False) for name in names},engines=dict(qwen=dict(running=False),deepseek=dict(running=False)),gates=dict(qwen='unknown',deepseek='unknown'),resources=dict(boot_id=BOOT))
        self.node.invoke=lambda _:copy.deepcopy(raw)
        self.assertEqual(state(self.node),dict(boot_id=BOOT,blocked=True,idle=True))
        raw['gates']=dict(qwen='blocked',deepseek='blocked')
        raw['containers']['spark-vllm-dify-proxy']['running']=True
        self.assertFalse(state(self.node)['idle'])
        raw['containers']['spark-vllm-dify-proxy']['running']=False
        raw['containers']['spark-vllm-dify-proxy']['identity_matches']=False
        self.assertFalse(state(self.node)['idle'])
        raw['containers']['spark-vllm-dify-proxy']['identity_matches']=True
        del raw['containers']['spark-production-router']
        self.assertFalse(state(self.node)['idle'])
    def test_root_closed_or_short_window_never_creates_node_intent(self):
        for change in [dict(enabled=False),dict(expires_at=self.now+89),dict(generation='other')]:
            original=copy.deepcopy(self.root_policy);self.root_policy.update(change)
            with self.subTest(change=change):self.assertFalse(self.call()['ok'])
            self.root_policy=original
        with self.node.journal().connect() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM node_actions').fetchone()[0],0)
    def test_lost_schedule_reply_is_resolved_by_status_without_rescheduling(self):
        self.lost=True;self.assertFalse(self.call()['ok']);self.lost=False
        self.assertFalse(self.call()['ok']);self.assertEqual(sum(json.loads(k['input'])['method']=='schedule' for _,k in self.calls),1)
        self.power['enabled']=False;self.node.policy['enabled']=False;self.save_policy()
        result=self.call('power.status',self.ref());self.assertTrue(result['ok'],result);self.assertEqual(result['result']['phase'],'arranged')
        self.assertEqual(sum(json.loads(k['input'])['method']=='schedule' for _,k in self.calls),1)
    def test_cancel_still_closes_original_when_node_and_root_write_gates_are_disabled(self):
        self.assertTrue(self.call()['ok']);self.power['enabled']=False;self.node.policy['enabled']=False;self.root_policy['enabled']=False;self.save_policy()
        result=self.call('power.cancel',self.ref());self.assertTrue(result['ok'],result);self.assertEqual(result['result']['phase'],'cancelled');self.assertTrue(result['result']['timer_stop_confirmed'])
        with self.node.journal().connect() as db:
            self.assertEqual(db.execute('SELECT status FROM node_actions').fetchone()[0],'succeeded');self.assertEqual(db.execute('SELECT COUNT(*) FROM power_cancellations').fetchone()[0],1)
        self.assertEqual(len([args for args in self.os.calls if args[0]=='/usr/bin/systemd-run']),1)
    def test_unfinished_power_blocks_new_load_and_runtime_entry_but_allows_closing(self):
        self.assertTrue(self.call()['ok']);count=len(self.calls)
        params=dict(node_id='worker',generation='owner-one',task_id='other-task',action_id='other-action',operation='start',target='qwen',expected_boot=BOOT,require_blocked=True)
        self.assertFalse(self.call('action',params)['ok']);self.assertEqual(len(self.calls),count)
        params.update(operation='stop',action_id='closing');self.assertTrue(self.call('action',params)['ok'])
        from agents.runtime_control import operation_lock
        with self.assertRaises(ValueError):
            with operation_lock(self.node):pass
    def test_business_role_never_calls_root_and_unknown_reference_is_not_rebound(self):
        self.node.policy['role']='business';self.save_policy();self.assertFalse(self.call()['ok']);self.assertEqual(self.calls,[])
        self.node.policy['role']='worker';self.save_policy();self.assertFalse(self.call('power.cancel',self.ref())['ok']);self.assertEqual(self.calls,[])
    def test_wrong_receipt_binding_does_not_release_pending_intent(self):
        self.assertTrue(self.call()['ok']);self.tamper=lambda method,value:dict(value,task_id='another') if method=='status' else value
        self.assertFalse(self.call('power.status',self.ref())['ok'])
        with self.node.journal().connect() as db:self.assertEqual(db.execute('SELECT status FROM node_actions').fetchone()[0],'running')
