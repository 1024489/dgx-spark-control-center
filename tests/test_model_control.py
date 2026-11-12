"""GPU验证绑定原节点意图、固定来源及空闲入口；恢复只清理原对象。"""
import copy
import hashlib
import json
import socket
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from agents import model_control
from agents.control_rpc import ControlNode
from agents.model_inventory import asset, model_files
from agents.weight_files import build_manifest
from core.model_validation import model_validation_profile
from test_model_sandbox import ModelDocker, program_result
from test_runtime_sandbox import ACTION, BOOT, IMAGE
from writer_fixture import prepare_writer

GIB=1024**3
SOURCE='e'*64


class ModelControlTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.folder=Path(self.temp.name);self.legacy=self.folder/'legacy';self.legacy.mkdir()
        self.model_root=self.folder/'models';model=self.model_root/'main';model.mkdir(parents=True)
        (model/'config.json').write_text('{"model_type":"qwen3_5"}')
        (model/'model.safetensors').write_bytes(b'local-test-weights')
        self.original={'Id':SOURCE,'Image':IMAGE,'Config':{'Entrypoint':['vllm'],'Cmd':['serve','/models/main','--max-model-len','65536','--gpu-memory-utilization','0.65','--tensor-parallel-size','1'],'Env':['API_KEY=never-return']},
            'HostConfig':{},'State':{'Running':False},'Mounts':[{'Type':'bind','Source':str(self.model_root),'Destination':'/models','RW':False}]}
        expected={'id':SOURCE,'image':IMAGE,'config_sha256':hashlib.sha256(json.dumps([self.original['Config'],self.original['HostConfig']],sort_keys=True).encode()).hexdigest()}
        self.manifest={'role':'worker','containers':{'registered-chat':expected}}
        (self.legacy/'manifest.json').write_text(json.dumps(self.manifest))
        for name in ('remote_agent.py','resources.py','production_routes.py','power_control.py'):
            (self.legacy/name).write_text("QWEN='registered-chat'\n" if name=='remote_agent.py' else '# 固定组件\n')
        self.policy={'version':1,'node_id':'worker','role':'worker','legacy_root':str(self.legacy),
            'files':{path.name:hashlib.sha256(path.read_bytes()).hexdigest() for path in self.legacy.glob('*.py')},
            'manifest_sha256':hashlib.sha256((self.legacy/'manifest.json').read_bytes()).hexdigest(),'generation':'owner-one','enabled':False}
        self.state=self.folder/'state';self.state.mkdir(mode=0o700)
        observed=asset(self.original,expected,'legacy_manifest');observed['model_files']=model_files(observed)
        self.weights=build_manifest(observed);self.source=self.weights['source']
        self.profile=model_validation_profile({'protected':False,'parameters':{'worker':dict(observed['parameters'],distributed_executor_backend='uni')}})
        self.status={'files_match':True,'containers':{'registered-chat':{'running':False,'identity_matches':True}},
            'engines':{'qwen':{'running':False,'ready':False,'num_requests_running':0,'num_requests_waiting':0}},
            'resources':{'boot_id':BOOT},'memory':{'total':120*GIB,'available':114*GIB},
            'video':{'blocked':True,'service_state':'active','active':True,'gate_loaded':True,'running':0,'waiting':0}}
        self.docker=ModelDocker();value=program_result();value['model_config_sha256']=self.source['model_config_sha256']
        from test_runtime_sandbox import frame
        self.docker.output=frame('SPARK_MODEL_PROBE_V1='+json.dumps(value)+'\n')
        self.calls=[];self.helpers={}
        self.patches=[patch.object(model_control,'_DockerAPI',return_value=self),patch.object(model_control,'read_boot_id',return_value=BOOT),
            patch.object(model_control,'system_memory',return_value={'total':120*GIB,'available':114*GIB}),
            patch.object(model_control,'available_memory',return_value=114*GIB),patch.object(model_control,'hash_busy',return_value=False),
            patch('agents.model_sandbox.os.getuid',return_value=1000),patch('agents.model_sandbox.os.getgid',return_value=1000)]
        for item in self.patches:item.start();self.addCleanup(item.stop)
        self.node=self.make_node()

    def request(self,method,path,*args,**kwargs):
        if path=='/containers/'+SOURCE+'/json':return copy.deepcopy(self.original)
        for value in self.helpers.values():
            if path=='/containers/'+value['Id']+'/json':return copy.deepcopy(value)
        return self.docker.request(method,path,*args,**kwargs)

    def add_cpu_helper(self,host_change=None,env=None,mount_change=None):
        config_dir=self.folder/'relay-config';config_dir.mkdir(exist_ok=True)
        host={'Runtime':'runc','Privileged':False,'Devices':None,'DeviceRequests':None,'DeviceCgroupRules':None,'CapAdd':None,'PidMode':'','IpcMode':'private'}
        host.update(host_change or {})
        value={'Id':'f'*64,'Image':IMAGE,'Config':{'Entrypoint':['nginx'],'Cmd':[],'Env':env or []},'HostConfig':host,
            'State':{'Running':True},'Mounts':[dict({'Type':'bind','Source':str(config_dir),'Destination':'/config','RW':False},**(mount_change or {}))]}
        self.helpers['registered-relay']=value
        self.manifest['containers']['registered-relay']={'id':value['Id'],'image':value['Image'],
            'config_sha256':hashlib.sha256(json.dumps([value['Config'],value['HostConfig']],sort_keys=True).encode()).hexdigest()}
        manifest=self.legacy/'manifest.json';manifest.write_text(json.dumps(self.manifest))
        self.policy['manifest_sha256']=hashlib.sha256(manifest.read_bytes()).hexdigest()
        self.status['containers']['registered-relay']={'running':True,'identity_matches':True};self.node=self.make_node()

    def make_node(self):
        path=self.state/'policy.json';path.write_text(json.dumps(self.policy));path.chmod(0o600)
        def runner(command,**kwargs):
            self.calls.append(command)
            if command[-1]!='status':raise AssertionError('GPU节点驱动不得自行启停服务或开关入口')
            return subprocess.CompletedProcess(command,0,json.dumps(self.status),'')
        return ControlNode(self.policy,self.state,runner=runner,state_reader=lambda:{'boot_id':BOOT,'blocked':True})

    def enable(self):
        self.policy['enabled']=True;prepare_writer(self.policy,self.state);self.node=self.make_node()

    def params(self):
        return {'node_id':'worker','generation':'owner-one','task_id':'model-task','action_id':ACTION,'expected_boot':BOOT,
            'source':copy.deepcopy(self.source),'manifest_sha256':self.weights['manifest_sha256'],'profile':copy.deepcopy(self.profile)}

    def call(self,method='model.probe',params=None):
        return self.node.handle({'version':1,'id':'model-node','method':method,'params':self.params() if params is None else params})

    def receipt(self):
        return self.call('receipt',{key:self.params()[key] for key in ('node_id','generation','task_id','action_id')})

    def test_closed_or_unowned_control_never_creates_gpu_object(self):
        self.assertFalse(self.call()['ok']);self.assertFalse((self.state/'actions.sqlite').exists())
        self.policy['enabled']=True;self.node=self.make_node();self.assertFalse(self.call()['ok'])
        self.assertEqual(self.docker.count('/create?'),0)

    def test_capabilities_declare_worker_model_protocol_but_remain_closed(self):
        caps=self.call('capabilities',{})['result']
        self.assertEqual(caps['model_probe_protocol'],1);self.assertEqual(caps['model_validation_bindings'],['qwen']);self.assertFalse(caps['model_probes'])

    def test_success_is_bound_to_original_source_profile_manifest_and_node_intent(self):
        self.enable();response=self.call();self.assertTrue(response['ok'],response);value=response['result']
        self.assertEqual(value['status'],'succeeded');self.assertEqual(value['node_id'],'worker');self.assertEqual(value['task_id'],'model-task')
        self.assertEqual(value['source'],self.source);self.assertEqual(value['manifest_sha256'],self.weights['manifest_sha256'])
        self.assertTrue(value['model_loaded']);self.assertTrue(value['inference_confirmed']);self.assertTrue(value['cleanup_confirmed']);self.assertFalse(value['deployable'])
        self.assertEqual(self.receipt()['result']['status'],'succeeded');self.assertNotIn('never-return',json.dumps(response))
        self.assertTrue(all(command[-1]=='status' for command in self.calls))

    def test_duplicate_or_changed_task_never_starts_again(self):
        self.enable();first=self.call();self.assertEqual(self.call()['result'],first['result'])
        self.assertFalse(self.call(params=dict(self.params(),task_id='different-task'))['ok'])
        self.assertEqual(self.docker.count('/create?'),1);self.assertEqual(self.docker.count('/start'),1)

    def test_open_busy_unknown_or_active_model_refuses_gpu_creation(self):
        self.enable()
        for change in ({'blocked':False},{'running':1},{'waiting':None},{'gate_loaded':False}):
            before=copy.deepcopy(self.status);self.status['video'].update(change)
            with self.subTest(change=change):self.assertFalse(self.call()['ok'])
            self.status=before
        self.original['State']['Running']=True
        self.assertFalse(self.call()['ok']);self.assertEqual(self.docker.count('/create?'),0)

    def test_registered_cpu_only_relay_is_preserved_during_gpu_validation(self):
        self.add_cpu_helper();(self.folder/'relay-config/relay.conf').write_text('worker_processes 1;')
        self.enable();before=copy.deepcopy(self.helpers)
        response=self.call();self.assertTrue(response['ok'],response);self.assertEqual(response['result']['status'],'succeeded')
        self.assertEqual(self.helpers,before);self.assertEqual(self.docker.count('/create?'),1)
        self.assertTrue(all(command[-1]=='status' for command in self.calls))

    def test_cpu_helper_config_directory_cannot_expose_socket_or_symlink(self):
        self.add_cpu_helper();self.enable();config=self.folder/'relay-config';endpoint=config/'daemon.sock'
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as server:
            server.bind(str(endpoint));self.assertFalse(self.call()['ok'])
        endpoint.unlink();(config/'outside').symlink_to(self.folder/'models',target_is_directory=True)
        self.assertFalse(self.call(params=dict(self.params(),action_id='a'*32))['ok'])
        self.assertEqual(self.docker.count('/create?'),0)

    def test_registered_gpu_privileged_or_writable_helpers_are_rejected(self):
        self.enable()
        for change in ({'Runtime':'nvidia'},{'Privileged':True},{'DeviceRequests':[{'Capabilities':[['gpu']]}]},
                       {'Devices':[{'PathOnHost':'/dev/nvidia0'}]},{'DeviceCgroupRules':['c 195:* rwm']},{'CapAdd':['SYS_ADMIN']},{'PidMode':'host'},{'IpcMode':'host'}):
            self.add_cpu_helper(host_change=change)
            with self.subTest(change=change):self.assertFalse(self.call()['ok'])
        self.add_cpu_helper(env=['NVIDIA_VISIBLE_DEVICES=all']);self.assertFalse(self.call()['ok'])
        self.add_cpu_helper(mount_change={'RW':True});self.assertFalse(self.call()['ok'])
        self.add_cpu_helper(mount_change={'Source':'/dev'});self.assertFalse(self.call()['ok'])
        self.assertEqual(self.docker.count('/create?'),0)

    def test_helper_identity_drift_during_gpu_execution_cleans_only_own_container(self):
        self.add_cpu_helper();self.enable()
        self.docker.on_start=lambda:self.helpers['registered-relay']['Config'].update(Cmd=['changed'])
        response=self.call();self.assertTrue(response['ok'],response)
        self.assertEqual(response['result']['status'],'failed');self.assertTrue(response['result']['cleanup_confirmed'])
        self.assertIsNone(self.docker.record);self.assertTrue(self.helpers['registered-relay']['State']['Running'])

    def test_extra_path_source_drift_or_profile_rebinding_refuses_creation(self):
        self.enable();params=self.params()
        for changed in (dict(params,model_path='/private'),dict(params,manifest_sha256='f'*64),dict(params,source=dict(self.source,model_config_sha256='f'*64))):
            with self.subTest(changed=list(changed)):self.assertFalse(self.call(params=changed)['ok'])
        changed=self.params();changed['profile']=model_validation_profile({'protected':False,'parameters':{'worker':dict(self.profile['target_parameters'],model='/models/other')}})
        self.assertFalse(self.call(params=changed)['ok']);self.assertEqual(self.docker.count('/create?'),0)

    def test_weight_hash_or_unknown_memory_blocks_initial_gpu_admission(self):
        self.enable()
        with patch.object(model_control,'hash_busy',return_value=True):self.assertFalse(self.call()['ok'])
        with patch.object(model_control,'system_memory',return_value={'total':120*GIB,'available':90*GIB}):self.assertFalse(self.call()['ok'])
        self.assertEqual(self.docker.count('/create?'),0)

    def test_unknown_resource_structure_is_known_rejection_before_node_intent(self):
        self.enable()
        for resource in (None,[],'unavailable'):
            with self.subTest(resource=resource):
                self.status['resources']=resource
                response=self.call();self.assertEqual(response['error']['code'],'control_rejected')
        with self.node.journal().connect() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM node_actions').fetchone()[0],0)
        self.assertEqual(self.docker.count('/create?'),0)

    def test_recovery_after_driver_precheck_failure_confirms_no_gpu_was_started(self):
        self.enable()
        with patch.object(model_control.ModelInferenceProbe,'_execution_guard',side_effect=ValueError('预检变化')):
            self.assertFalse(self.call()['ok'])
        (self.model_root/'main/config.json').unlink();self.status['video']['waiting']=1
        with patch.object(model_control,'available_memory',return_value=1):response=self.call('model.recover')
        self.assertTrue(response['ok'],response);value=response['result']
        self.assertEqual(value['status'],'failed');self.assertEqual(value['reason'],'driver_not_started')
        self.assertTrue(value['cleanup_confirmed']);self.assertIsNone(value['container_id']);self.assertFalse(value['model_loaded'])
        self.assertEqual(self.call()['result'],value)
        self.assertEqual(self.docker.count('/create?'),0);self.assertEqual(self.docker.count('/start'),0)

    def test_unstarted_recovery_never_adopts_or_deletes_existing_object(self):
        self.enable()
        with patch.object(model_control.ModelInferenceProbe,'_execution_guard',side_effect=ValueError('预检变化')):
            self.assertFalse(self.call()['ok'])
        self.docker.record={'Id':'f'*64}
        self.assertFalse(self.call('model.recover')['ok'])
        self.assertFalse(any(method=='DELETE' for method,_,_ in self.docker.calls));self.assertEqual(self.docker.count('/create?'),0)

    def test_unknown_original_gpu_blocks_new_action_until_original_cleanup(self):
        self.enable();self.docker.delete_unavailable=True;self.assertFalse(self.call()['ok'])
        second=dict(self.params(),action_id='b'*32,task_id='other-gpu-task')
        response=self.call(params=second);self.assertFalse(response['ok']);self.assertEqual(response['error']['code'],'control_rejected')
        self.assertEqual(self.docker.count('/create?'),1)
        self.docker.delete_unavailable=False;self.assertTrue(self.call('model.recover')['ok'])
        with patch.object(model_control.ModelInferenceProbe,'run',side_effect=ValueError('允许通过门禁后模拟预检中断')) as run:
            self.call(params=second);run.assert_called_once()

    def test_unsettled_or_corrupt_runtime_records_deny_new_gpu_intent(self):
        self.enable();probe=model_control.ModelInferenceProbe(self.state/'runtime',images=[IMAGE],guard=lambda:True,
            source_guard=lambda:True,memory_reader=lambda:114*GIB)
        for index,result in enumerate((None,'{}','not-json',json.dumps({'status':'succeeded','cleanup_confirmed':False}))):
            with self.subTest(result=result):
                with probe._locked() as store,store.connect(write=True) as db:
                    db.execute('INSERT OR REPLACE INTO runtime_probes VALUES (?,?,NULL,NULL,?)',('b'*32,'{}',result))
                response=self.call(params=dict(self.params(),action_id=format(index+100,'032x')))
                self.assertFalse(response['ok']);self.assertEqual(response['error']['code'],'control_rejected')
        self.assertEqual(self.docker.count('/create?'),0)
        with self.node.journal().connect() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM node_actions').fetchone()[0],0)

    def test_source_or_manifest_change_after_start_still_cleans_own_object(self):
        self.enable();self.docker.on_start=lambda:(self.model_root/'main/config.json').write_text('{}')
        value=self.call();self.assertTrue(value['ok'],value);self.assertEqual(value['result']['status'],'failed');self.assertTrue(value['result']['cleanup_confirmed']);self.assertIsNone(self.docker.record)

    def test_late_creation_recovers_without_current_model_files_and_never_starts(self):
        self.enable();self.docker.delayed_create=True;self.assertFalse(self.call()['ok'])
        self.docker.create_record();(self.model_root/'main/config.json').unlink();self.status['video']['waiting']=1
        response=self.call('model.recover');self.assertTrue(response['ok'],response);self.assertTrue(response['result']['cleanup_confirmed'])
        self.assertEqual(self.docker.count('/create?'),1);self.assertEqual(self.docker.count('/start'),0)

    def test_orphan_driver_cannot_rebind_missing_node_intent(self):
        self.enable();self.assertTrue(self.call()['ok'])
        with self.node.journal().connect(write=True) as db:db.execute('DELETE FROM node_actions WHERE action_id=?',(ACTION,))
        self.assertFalse(self.call(params=dict(self.params(),task_id='different'))['ok'])
        self.assertEqual(self.docker.count('/start'),1)

    def test_shared_node_lock_blocks_service_actions_but_receipt_remains_readable(self):
        self.enable();entered=threading.Event();release=threading.Event();responses=[]
        self.docker.on_start=lambda:(entered.set(),release.wait(timeout=3))
        thread=threading.Thread(target=lambda:responses.append(self.call()));thread.start()
        try:
            self.assertTrue(entered.wait(timeout=2));self.assertEqual(self.receipt()['result']['status'],'running')
            action={'node_id':'worker','generation':'owner-one','task_id':'other-task','action_id':'other-action','operation':'start','target':'qwen','expected_boot':BOOT,'require_blocked':True}
            self.assertFalse(self.call('action',action)['ok'])
        finally:release.set();thread.join(timeout=3)
        self.assertTrue(responses[0]['ok'],responses)


if __name__=='__main__':unittest.main()
