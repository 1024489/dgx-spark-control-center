"""GPU模型容器仅操作原对象；源漂移和资源压力也必须清理自身。"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agents.model_sandbox import ModelInferenceProbe
from core.model_validation import model_validation_profile
from test_runtime_sandbox import ACTION, BOOT, CONTAINER, IMAGE, DockerFixture, frame

GIB=1024**3
CONFIG='d'*64


def program_result():
    return {'version':1,'origin':'isolated_model_inference','status':'succeeded','reason':None,'error_type':None,
        'torch_version':'2.15.0','vllm_version':'0.31.0','device':{'name':'NVIDIA GB10','capability':[12,1],'total_bytes':120*GIB,'free_before_bytes':114*GIB},
        'engine_device':'cuda','model_config_sha256':CONFIG,'gpu_operation_confirmed':True,'model_loaded':True,
        'inference_confirmed':True,'answer_matches':True,'answer':'2','generated_tokens':1,'deployment_verified':False,'deployable':False}


class ModelDocker(DockerFixture):
    def __init__(self):
        super().__init__();self.on_start=lambda:None
        self.output=frame('SPARK_MODEL_PROBE_V1='+json.dumps(program_result())+'\n')
    def create_record(self):
        super().create_record()
        self.record['Mounts']=[{'Type':'bind','Source':self.body['HostConfig']['Mounts'][0]['Source'],'Destination':'/model','RW':False,'Propagation':'rprivate'}]
    def request(self,method,path,body=None,timeout=30):
        value=super().request(method,path,body,timeout)
        if path.endswith('/start'):self.on_start()
        return value


class ModelSandboxTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.api=ModelDocker();self.memory=114*GIB;self.authorized=True;self.source=True;self.time=0.
        self.context={'profile':model_validation_profile({'protected':False,'parameters':{'worker':{'model':'/models/main','max_model_len':65536,'gpu_memory_utilization':.65,'distributed_executor_backend':'uni'}}}),
            'model_path':'/registered/model','config_sha256':CONFIG,'manifest_sha256':'e'*64,'memory':{'total':120*GIB,'available':114*GIB}}
        self.uid=patch('agents.model_sandbox.os.getuid',return_value=1000);self.uid.start();self.addCleanup(self.uid.stop)
        self.gid=patch('agents.model_sandbox.os.getgid',return_value=1000);self.gid.start();self.addCleanup(self.gid.stop)

    def probe(self,context=True):
        return ModelInferenceProbe(self.root,images=[IMAGE],guard=lambda:self.authorized,api=self.api,boot_reader=lambda:BOOT,
            context=self.context if context else None,source_guard=lambda:self.source,memory_reader=lambda:self.memory,
            clock=lambda:self.time,pause=lambda seconds:setattr(self,'time',self.time+seconds))

    def run_probe(self):return self.probe().run(ACTION,IMAGE,BOOT)

    def test_actual_gpu_configuration_has_only_readonly_model_and_bounded_resources(self):
        result=self.run_probe();body=self.api.body;host=body['HostConfig']
        self.assertEqual(result['status'],'succeeded');self.assertTrue(result['model_loaded']);self.assertTrue(result['inference_confirmed']);self.assertTrue(result['cleanup_confirmed'])
        self.assertFalse(result['deployment_verified']);self.assertFalse(result['deployable']);self.assertIsNone(self.api.record)
        self.assertEqual(body['User'],'1000:1000');self.assertIn('NVIDIA_VISIBLE_DEVICES=0',body['Env']);self.assertIn('HF_HUB_OFFLINE=1',body['Env'])
        self.assertEqual(host['Runtime'],'nvidia');self.assertEqual(host['NetworkMode'],'none');self.assertEqual(host['IpcMode'],'private')
        self.assertEqual(host['DeviceRequests'],[{'Driver':'nvidia','Count':0,'DeviceIDs':['0'],'Capabilities':[['gpu']],'Options':{}}])
        self.assertEqual(host['Mounts'],[{'Type':'bind','Source':'/registered/model','Target':'/model','ReadOnly':True,'BindOptions':{'Propagation':'rprivate'}}])
        self.assertEqual(host['Memory'],86*GIB);self.assertEqual(host['MemorySwap'],86*GIB);self.assertEqual(host['ShmSize'],2*GIB)
        self.assertTrue(host['ReadonlyRootfs']);self.assertFalse(host['Privileged']);self.assertEqual(host['CapDrop'],['ALL'])

    def test_original_result_never_recreates_or_restarts_model(self):
        first=self.run_probe();self.assertEqual(self.run_probe(),first)
        self.assertEqual(self.api.count('/create?'),1);self.assertEqual(self.api.count('/start'),1)

    def test_low_initial_memory_denies_creation(self):
        self.memory=90*GIB
        with self.assertRaises(ValueError):self.run_probe()
        self.assertEqual(self.api.count('/create?'),0)

    def test_pressure_during_model_load_cleans_original_container(self):
        self.api.on_start=lambda:setattr(self,'memory',8*GIB)
        result=self.run_probe()
        self.assertEqual(result['status'],'failed');self.assertEqual(result['reason'],'resource_pressure');self.assertTrue(result['cleanup_confirmed'])
        self.assertFalse(result['model_loaded']);self.assertIsNone(self.api.record)

    def test_changed_source_stops_new_steps_but_does_not_block_own_cleanup(self):
        self.api.on_start=lambda:setattr(self,'source',False)
        result=self.run_probe()
        self.assertEqual(result['status'],'failed');self.assertEqual(result['reason'],'source_changed');self.assertTrue(result['cleanup_confirmed'])
        self.assertIsNone(self.api.record)

    def test_delayed_create_recovers_frozen_original_without_source_or_free_memory(self):
        self.api.delayed_create=True
        first=self.run_probe();self.assertEqual(first['status'],'needs_attention');self.assertFalse(first['cleanup_confirmed'])
        self.api.create_record();self.source=False;self.memory=1
        result=self.probe(context=False).recover(ACTION,IMAGE,BOOT)
        self.assertEqual(result['status'],'failed');self.assertTrue(result['cleanup_confirmed']);self.assertIsNone(self.api.record)
        self.assertEqual(self.api.count('/create?'),1);self.assertEqual(self.api.count('/start'),0)

    def test_unknown_cleanup_remains_unconfirmed_and_can_only_retry_original_cleanup(self):
        self.api.delete_unavailable=True
        first=self.run_probe();self.assertEqual(first['status'],'needs_attention');self.assertFalse(first['cleanup_confirmed'])
        self.assertEqual(self.run_probe()['status'],'needs_attention');self.assertEqual(self.api.count('/start'),1)
        self.api.delete_unavailable=False
        result=self.probe(context=False).recover(ACTION,IMAGE,BOOT)
        self.assertEqual(result['status'],'succeeded');self.assertTrue(result['cleanup_confirmed']);self.assertEqual(self.api.count('/start'),1)

    def test_recovery_without_original_or_modified_profile_never_operates(self):
        with self.assertRaises(ValueError):self.probe(context=False).recover(ACTION,IMAGE,BOOT)
        self.run_probe();self.context['profile']['target_parameters']['max_model_len']=32768
        with self.assertRaises(ValueError):self.run_probe()
        self.assertEqual(self.api.count('/start'),1)

    def test_writable_or_foreign_mount_is_not_deleted(self):
        self.api.on_start=lambda:self.api.record['Mounts'][0].update(RW=True)
        result=self.run_probe()
        self.assertEqual(result['status'],'needs_attention');self.assertFalse(result['cleanup_confirmed']);self.assertIsNotNone(self.api.record)

    def test_failed_exit_cannot_promote_a_successful_stdout(self):
        self.api.exit_code=1
        result=self.run_probe()
        self.assertEqual(result['status'],'failed');self.assertTrue(result['cleanup_confirmed']);self.assertFalse(result['inference_confirmed'])

    def test_model_deadline_forces_own_cleanup_without_inference_claim(self):
        self.api.on_start=lambda:self.api.record['State'].update(Running=True)
        probe=self.probe();probe.pause=lambda seconds:setattr(self,'time',self.time+2000)
        result=probe.run(ACTION,IMAGE,BOOT)
        self.assertEqual(result['status'],'failed');self.assertEqual(result['reason'],'probe_unconfirmed')
        self.assertTrue(result['cleanup_confirmed']);self.assertFalse(result['inference_confirmed']);self.assertIsNone(self.api.record)

    def test_root_or_unknown_memory_never_reaches_gpu_creation(self):
        with patch('agents.model_sandbox.os.getuid',return_value=0),self.assertRaises(ValueError):self.run_probe()
        self.memory=None
        with self.assertRaisesRegex(ValueError,'memory_unconfirmed'):self.run_probe()
        self.assertEqual(self.api.count('/create?'),0)

    def test_other_configuration_digest_cannot_be_promoted_from_valid_program_output(self):
        value=program_result();value['model_config_sha256']='f'*64
        self.api.output=frame('SPARK_MODEL_PROBE_V1='+json.dumps(value)+'\n')
        result=self.run_probe()
        self.assertEqual(result['status'],'failed');self.assertEqual(result['reason'],'source_changed');self.assertTrue(result['cleanup_confirmed'])
        self.assertFalse(result['deployable']);self.assertIsNone(self.api.record)


if __name__=='__main__':unittest.main()
