"""模型资产清单不能泄露环境变量、命令凭据，也不能将未知当成已停止。"""
import hashlib
import json
import os
import subprocess
import tempfile
import unittest
import copy
from unittest.mock import patch
from pathlib import Path
from agents import model_inventory as inventory


class ModelInventoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.model_root=self.root/'models'; self.model_path=self.model_root/'Qwen'; self.model_path.mkdir(parents=True)
        self.model_path.joinpath('config.json').write_text('{"model_type":"example","torch_dtype":"bfloat16"}')
        self.item = {'Id': 'c'*64, 'Image': 'sha256:'+'a'*64, 'Name': '/model-one', 'RestartCount': 2,
            'Config': {'Image': 'example/vllm:fixed', 'Env': ['HF_TOKEN=must-not-return'],
                'Entrypoint': ['vllm'], 'Cmd': ['serve','/models/Qwen','--max-model-len','65536','--gpu-memory-utilization','0.7','--hf-token','must-not-return','--trust-remote-code']},
            'HostConfig': {'Dns': []}, 'State': {'Running': True},
            'Mounts': [{'Type':'bind','Source':str(self.model_root),'Destination':'/models','RW':False},
                       {'Type':'bind','Source':'/private/business','Destination':'/data','RW':True}]}
        self.expected = {'id':self.item['Id'], 'image':self.item['Image'], 'config_sha256':self.config_digest(self.item)}
        (self.root / 'manifest.json').write_text(json.dumps({'containers': {'model-one':self.expected}}))
        self.policy = {'node_id':'head','kind':'spark','legacy_root':str(self.root),'observers':{}}
        self.commands=[]

    def config_digest(self,item):
        return hashlib.sha256(json.dumps([item['Config'],item['HostConfig']],sort_keys=True).encode()).hexdigest()

    def runner(self,command,**kwargs):
        self.commands.append(command)
        return subprocess.CompletedProcess(command,0,json.dumps([self.item]),'')

    def test_fixed_registered_inventory_filters_secrets_and_unrelated_mounts(self):
        result=inventory.collect(self.policy,runner=self.runner); item=result['assets']['model-one']
        self.assertTrue(result['complete']); self.assertTrue(item['identity_matches']); self.assertEqual(item['state'],'running')
        self.assertEqual(item['parameters'],{'model':'/models/Qwen','max_model_len':65536,'gpu_memory_utilization':0.7})
        self.assertEqual(item['source_model_path'],str(self.model_path))
        self.assertNotIn('must-not-return',json.dumps(result)); self.assertNotIn('/private/business',json.dumps(result))
        self.assertEqual(self.commands,[['docker','inspect','model-one']])
        self.assertNotIn('managed',item)

    def test_missing_or_failed_inspect_is_unknown_and_partial(self):
        def failed(command,**kwargs): return subprocess.CompletedProcess(command,1,'','private-error-detail')
        value=inventory.collect(self.policy,runner=failed)
        self.assertFalse(value['complete']); self.assertEqual(value['assets']['model-one']['state'],'unknown')
        self.assertNotIn('private-error-detail',str(value))

    def test_identity_drift_preserves_observation_but_does_not_claim_matching_deployment(self):
        self.item['Config']['Cmd'] += ['--dtype','float16']
        value=inventory.collect(self.policy,runner=self.runner)['assets']['model-one']
        self.assertFalse(value['identity_matches']); self.assertEqual(value['parameters']['dtype'],'float16')
        self.item['HostConfig']['Dns']=None
        self.item['Config']['Cmd']=self.item['Config']['Cmd'][:-2]
        self.assertTrue(inventory.collect(self.policy,runner=self.runner)['assets']['model-one']['identity_matches'])

    def test_shell_wrapped_command_keeps_only_bounded_vllm_parameters(self):
        self.item['Config']['Entrypoint']=['/bin/bash','-lc']
        self.item['Config']['Cmd']=['exec vllm serve org/Model --max-model-len=32768 --tensor-parallel-size 2 --revision abcdef0123 --api-key must-not-return']
        value=inventory.collect(self.policy,runner=self.runner)['assets']['model-one']
        self.assertEqual(value['parameters'],{'model':'org/Model','max_model_len':32768,'tensor_parallel_size':2,'revision':'abcdef0123'})
        self.assertIsNone(value['source_model_path']); self.assertNotIn('must-not-return',str(value))

    def test_observed_only_container_is_listed_without_implicitly_granting_management(self):
        self.policy['observers']={'protected.embedding':{'container':'vector-one','identity':self.expected,'probe':{'port':8005,'path':'/metrics'}}}
        value=inventory.collect(self.policy,runner=self.runner)
        self.assertEqual(value['assets']['vector-one']['registration'],'observer')
        self.assertEqual(value['assets']['model-one']['registration'],'legacy_manifest')

    def test_unsafe_binding_and_nonfinite_or_out_of_range_arguments_are_not_exported(self):
        (self.root/'manifest.json').write_text(json.dumps({'containers':{'--all':self.expected}}))
        with self.assertRaises(ValueError): inventory.collect(self.policy,runner=self.runner)
        self.assertEqual(self.commands,[])
        self.item['Config']['Cmd']=['serve','/models/../private','--gpu-memory-utilization','nan','--max-model-len','-1','--dtype','must-not-return']
        (self.root/'manifest.json').write_text(json.dumps({'containers':{'model-one':self.expected}}))
        value=inventory.collect(self.policy,runner=self.runner)['assets']['model-one']
        self.assertIsNone(value['source_model_path']); self.assertEqual(value['parameters'],{})

    def test_node_inventory_deadline_keeps_remaining_assets_unknown_without_long_serial_timeouts(self):
        (self.root/'manifest.json').write_text(json.dumps({'containers':{'model-one':self.expected,'model-two':self.expected}}))
        now=[0]; calls=[]
        def timeout(command,**kwargs):
            calls.append(command); self.assertLessEqual(kwargs['timeout'],8)
            now[0]+=8; raise subprocess.TimeoutExpired(command,kwargs['timeout'])
        value=inventory.collect(self.policy,runner=timeout,clock=lambda:now[0])
        self.assertEqual(len(calls),1); self.assertFalse(value['complete'])
        self.assertEqual(value['assets']['model-two']['state'],'unknown')
        self.assertEqual(value['assets']['model-two']['error'],'deadline_exceeded')

    def test_model_uri_credentials_are_not_projected_from_any_supported_model_argument(self):
        secret='https://example-user:example-secret@models.example.invalid/repo'
        self.item['Config']['Cmd']=['serve',secret,'--served-model-name',secret,'--revision',secret]
        value=inventory.collect(self.policy,runner=self.runner)
        self.assertNotIn('example-secret',str(value)); self.assertEqual(value['assets']['model-one']['parameters'],{})

    def test_malformed_nested_container_is_unknown_while_other_assets_are_preserved(self):
        (self.root/'manifest.json').write_text(json.dumps({'containers':{'model-one':self.expected,'model-two':self.expected}}))
        for changed in ({'State':None},{'HostConfig':None},{'Mounts':[None]},{'Config':{'Cmd':'not-a-list'}}, {'Id':'invalid-id'}):
            def partial(command,**kwargs):
                value=dict(copy.deepcopy(self.item),**changed) if command[-1]=='model-one' else self.item
                return subprocess.CompletedProcess(command,0,json.dumps([value]),'')
            with self.subTest(changed=changed):
                value=inventory.collect(self.policy,runner=partial)
                self.assertFalse(value['complete']); self.assertEqual(value['assets']['model-one']['state'],'unknown')
                self.assertEqual(value['assets']['model-two']['state'],'running')

    def test_malformed_manifest_rejects_with_explicit_validation(self):
        (self.root/'manifest.json').write_text('[]')
        with self.assertRaises(ValueError): inventory.collect(self.policy,runner=self.runner)
        self.assertEqual(self.commands,[])

    def test_single_registered_binding_query_never_inspects_other_containers(self):
        (self.root/'manifest.json').write_text(json.dumps({'containers': {'model-one': self.expected, 'model-two': self.expected}}))
        value = inventory.collect(self.policy, runner=self.runner, binding='container.model-one')
        self.assertEqual(list(value['assets']), ['model-one']); self.assertEqual(self.commands, [['docker', 'inspect', 'model-one']])
        self.commands.clear()
        with self.assertRaises(ValueError): inventory.collect(self.policy, runner=self.runner, binding='outside')
        self.assertEqual(self.commands, [])

    def test_inventory_includes_filtered_host_config_and_keeps_container_when_file_is_unavailable(self):
        value=inventory.collect(self.policy,runner=self.runner)
        self.assertEqual(value['assets']['model-one']['model_files']['status'],'read'); self.assertTrue(value['complete'])
        self.model_path.joinpath('config.json').unlink()
        value=inventory.collect(self.policy,runner=self.runner); item=value['assets']['model-one']
        self.assertFalse(value['complete']); self.assertEqual(item['state'],'running'); self.assertTrue(item['identity_matches'])
        self.assertEqual(item['model_files']['reason'],'config_not_found')

    def test_file_scan_does_not_open_unverified_deployment_or_start_after_node_deadline(self):
        self.item['Config']['Cmd'] += ['--dtype','float16']
        with patch.object(os,'open',side_effect=AssertionError('不应读取模型文件')):
            value=inventory.collect(self.policy,runner=self.runner)
        self.assertEqual(value['assets']['model-one']['model_files']['reason'],'deployment_identity_unverified')
        self.item['Config']['Cmd']=self.item['Config']['Cmd'][:-2]; now=[0]
        def delayed(command,**kwargs):
            now[0]=8; return self.runner(command,**kwargs)
        with patch.object(os,'open',side_effect=AssertionError('超时后不应读取模型文件')):
            value=inventory.collect(self.policy,runner=delayed,clock=lambda:now[0])
        self.assertEqual(value['assets']['model-one']['model_files']['reason'],'deadline_exceeded')
        self.assertFalse(value['complete'])
