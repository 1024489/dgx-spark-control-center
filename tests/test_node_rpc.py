"""受限节点入口只读、源码身份核对和状态归一化。"""
import hashlib
import json
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from agents.node_rpc import ReadOnlyNode
from agents.model_inventory import collect
from agents.weight_files import anchor


class NodeRPCTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for name in ['remote_agent.py', 'resources.py', 'production_routes.py', 'power_control.py']:
            (self.root / name).write_text('# 既有固定入口\n')
        self.policy = {'version': 1, 'node_id': 'head', 'kind': 'spark', 'legacy_root': str(self.root),
                       'files': {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in self.root.glob('*.py')}, 'observers': {}}
        self.calls = []
        self.data = {'files_match': True, 'containers': {'model': {'identity_matches': True}},
                     'memory': {'total': 120 * 1024 ** 3},
                     'engines': {'qwen': {'running': True, 'ready': True, 'models': [{'id': 'example-model', 'max_model_len': 65536}]},
                                 'deepseek': {'running': False, 'ready': False}},
                     'gates': {'qwen': 'open'}, 'route': {'verified': True, 'mode': 'head'}}

    def runner(self, args, **kwargs):
        self.calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0, json.dumps(self.data), '')

    def call(self, method='status', params=None):
        return ReadOnlyNode(self.policy, runner=self.runner).handle({'version': 1, 'method': method, 'params': params or {}})

    def test_status_is_fixed_readonly_and_model_metadata_is_filtered(self):
        result = self.call()['result']
        self.assertTrue(result['online'])
        self.assertEqual(result['node_id'], 'head')
        self.assertEqual(result['services']['qwen']['state'], 'running')
        self.assertEqual(result['services']['qwen']['model']['id'], 'example-model')
        self.assertEqual(self.calls[0][0][-1], 'status')
        self.assertFalse(self.calls[0][1].get('shell', False))

    def test_control_and_arbitrary_params_never_invoke_legacy_agent(self):
        for method in ['start', 'block', 'service.apply', 'shell.exec']:
            self.assertFalse(self.call(method)['ok'])
        self.assertFalse(self.call(params={'command': 'touch forbidden'})['ok'])
        self.assertEqual(self.calls, [])

    def test_changed_agent_hash_blocks_execution(self):
        (self.root / 'remote_agent.py').write_text('changed')
        self.assertFalse(self.call()['ok'])
        self.assertEqual(self.calls, [])

    def test_identity_drift_or_loading_never_looks_ready(self):
        self.data['containers']['model']['identity_matches'] = False
        self.assertEqual(self.call()['result']['services']['qwen']['state'], 'unknown')
        self.data['containers']['model']['identity_matches'] = True
        self.data['engines']['qwen']['ready'] = False
        result = self.call()['result']['services']['qwen']
        self.assertEqual(result['state'], 'running')
        self.assertFalse(result['ready'])

    def test_dify_state_only_returns_counts_not_unexpected_private_fields(self):
        path = self.root / 'dify_agent.py'; path.write_text('# 入口保护\n')
        self.policy.update(kind='dify', files={'dify_agent.py': hashlib.sha256(path.read_bytes()).hexdigest()})
        self.data = {'blocked': False, 'boot_id': 'boot', 'active_workflows': 0, 'db_running': 0, 'private': 'must-not-return'}
        result = self.call()['result']
        self.assertEqual(self.calls[0][0][-1], 'state')
        self.assertNotIn('must-not-return', str(result))
        self.assertEqual(result['guard']['db_running'], 0)


    def test_malformed_engine_structure_returns_error_not_exception_or_idle(self):
        for value in [None, [], {}, {'running': None, 'ready': False}]:
            self.data['engines']['qwen'] = value
            self.assertFalse(self.call()['ok'])

    def test_spark_policy_must_pin_imported_legacy_helpers(self):
        self.policy['files'] = {'remote_agent.py': self.policy['files']['remote_agent.py']}
        with self.assertRaises(ValueError): ReadOnlyNode(self.policy, runner=self.runner)

    def test_distributed_worker_container_has_explicit_participant_state(self):
        self.data['containers']['spark-deepseek-v4-flash'] = {'running': False, 'identity_matches': True}
        value = self.call()['result']['services']['container.spark-deepseek-v4-flash']
        self.assertEqual(value['state'], 'stopped'); self.assertFalse(value['ready'])
        self.data['containers']['spark-deepseek-v4-flash']['running'] = True
        value = self.call()['result']['services']['container.spark-deepseek-v4-flash']
        self.assertEqual(value['state'], 'running'); self.assertTrue(value['ready'])

    def test_fixed_inventory_query_uses_only_registered_container_and_filters_private_fields(self):
        item={'Id':'c'*64,'Image':'sha256:'+'a'*64,'Config':{'Image':'engine:fixed','Cmd':['vllm','serve','org/Model'],'Env':['TOKEN=private']},
              'HostConfig':{},'State':{'Running':True},'Mounts':[]}
        expected={'id':item['Id'],'image':item['Image'],'config_sha256':hashlib.sha256(json.dumps([item['Config'],item['HostConfig']],sort_keys=True).encode()).hexdigest()}
        (self.root/'manifest.json').write_text(json.dumps({'containers':{'model-one':expected}}))
        calls=[]
        def run(command,**kwargs):
            calls.append(command); return subprocess.CompletedProcess(command,0,json.dumps([item]),'')
        node=ReadOnlyNode(self.policy,runner=run)
        result=node.handle({'version':1,'method':'inventory','params':{}})
        self.assertTrue(result['ok'],result); self.assertTrue(result['result']['online'])
        self.assertEqual(result['result']['assets']['model-one']['parameters']['model'],'org/Model')
        self.assertNotIn('TOKEN',str(result)); self.assertEqual(calls,[['docker','inspect','model-one']])
        (self.root/'resources.py').write_text('changed'); calls.clear()
        self.assertFalse(node.handle({'version':1,'method':'inventory','params':{}})['ok']); self.assertEqual(calls,[])

    def test_inventory_rejects_arbitrary_paths_and_dify_is_explicitly_unsupported(self):
        self.assertFalse(self.call('inventory',{'path':'/private'})['ok']); self.assertEqual(self.calls,[])
        path=self.root/'dify_agent.py'; path.write_text('# Dify只读入口\n')
        self.policy.update(kind='dify',files={'dify_agent.py':hashlib.sha256(path.read_bytes()).hexdigest()})
        result=self.call('inventory'); self.assertTrue(result['ok'],result)
        self.assertFalse(result['result']['supported']); self.assertEqual(result['result']['assets'],{})

    def weight_node(self):
        model = self.root/'models'; model.mkdir()
        model.joinpath('config.json').write_text('{"model_type":"test"}')
        model.joinpath('model.safetensors').write_bytes(b'local-node-weights')
        item = {'Id':'c'*64,'Image':'sha256:'+'a'*64,'Config':{'Cmd':['vllm','serve','/models']},
                'HostConfig':{},'State':{'Running':False},'Mounts':[{'Type':'bind','Source':str(model),'Destination':'/models','RW':False}]}
        expected = {'id':item['Id'],'image':item['Image'],'config_sha256':hashlib.sha256(json.dumps([item['Config'],item['HostConfig']],sort_keys=True).encode()).hexdigest()}
        self.root.joinpath('manifest.json').write_text(json.dumps({'containers':{'registered-model':expected}}))
        def run(command, **kwargs): return subprocess.CompletedProcess(command,0,json.dumps([item]),'')
        asset = collect(self.policy,runner=run)['assets']['registered-model']
        return ReadOnlyNode(self.policy,runner=run), {'binding':'container.registered-model','expected':anchor(asset)[2]}, item

    def test_fixed_weight_manifest_and_file_hash_return_only_registered_content_digest(self):
        node, params, _ = self.weight_node()
        with patch.object(Path,'home',return_value=self.root):
            manifest = node.handle({'version':1,'method':'weights.manifest','params':params})
            self.assertTrue(manifest['ok'],manifest); value=manifest['result']
            result = node.handle({'version':1,'method':'weights.hash_file','params':dict(params,manifest_sha256=value['manifest']['manifest_sha256'],file_index=0,request_id='a'*64)})
            self.assertTrue(result['ok'],result)
            self.assertEqual(result['result']['hash']['sha256'],hashlib.sha256(b'local-node-weights').hexdigest())
            self.assertNotIn('local-node-weights',str(result))
            self.assertEqual(result['result']['node_id'],'head')
            self.assertFalse(node.handle({'version':1,'method':'weights.busy','params':{}})['result']['busy'])

    def test_runtime_query_uses_only_local_docker_and_exact_registered_source(self):
        node, params, item = self.weight_node(); calls=[]
        def docker(kind, identity, **kwargs):
            calls.append((kind,identity)); return item
        node.runner=lambda *args,**kwargs: self.fail('运行时查询不得使用环境Docker CLI')
        evidence={'source':params['expected'],'complete':False,'deployment_verified':False}
        with patch.object(Path,'home',return_value=self.root), patch('agents.node_rpc.read_docker_json',side_effect=docker,create=True), patch('agents.node_rpc.collect_runtime',return_value=evidence,create=True) as collector:
            result=node.handle({'version':1,'method':'model.runtime','params':params})
        self.assertTrue(result['ok'],result)
        self.assertEqual(result['result']['runtime'],evidence); self.assertEqual(result['result']['node_id'],'head')
        self.assertEqual(calls,[('container','registered-model')]*2); collector.assert_called_once()

    def test_runtime_source_or_policy_changes_reject_evidence(self):
        node,params,item=self.weight_node()
        for changed in (dict(params,path='/private'),dict(params,binding='outside'),dict(params,expected={})):
            self.assertFalse(node.handle({'version':1,'method':'model.runtime','params':changed})['ok'])
        def collect(asset):
            item['Id']='e'*64
            return {'source':params['expected'],'complete':True,'deployment_verified':False}
        with patch.object(Path,'home',return_value=self.root), patch('agents.node_rpc.read_docker_json',side_effect=lambda *args,**kwargs:item,create=True), patch('agents.node_rpc.collect_runtime',side_effect=collect,create=True):
            self.assertFalse(node.handle({'version':1,'method':'model.runtime','params':params})['ok'])
        item['Id']='c'*64
        def policy_change(asset):
            self.root.joinpath('resources.py').write_text('changed')
            return {'source':params['expected'],'complete':True,'deployment_verified':False}
        with patch.object(Path,'home',return_value=self.root), patch('agents.node_rpc.read_docker_json',side_effect=lambda *args,**kwargs:item,create=True), patch('agents.node_rpc.collect_runtime',side_effect=policy_change,create=True):
            self.assertFalse(node.handle({'version':1,'method':'model.runtime','params':params})['ok'])

    def test_weight_query_rejects_arbitrary_paths_and_stale_registered_identity(self):
        node, params, _ = self.weight_node()
        for changed in (dict(params,path='/private'),dict(params,binding='outside'),dict(params,expected={}),
                        dict(params,manifest_sha256='0'*64,file_index=0)):
            method = 'weights.hash_file' if 'file_index' in changed else 'weights.manifest'
            self.assertFalse(node.handle({'version':1,'method':method,'params':changed})['ok'])

    def test_deployment_replacement_during_weight_read_rejects_result(self):
        node, params, item = self.weight_node()
        called = []
        def changed(asset, manifest_sha256, file_index):
            called.append(True)
            item['Id']='e'*64
            return {'sha256':'f'*64}
        with patch.object(Path,'home',return_value=self.root), patch('agents.node_rpc.hash_weight_file',side_effect=changed):
            result=node.handle({'version':1,'method':'weights.hash_file','params':dict(params,manifest_sha256='0'*64,file_index=0,request_id='a'*64)})
        self.assertFalse(result['ok'])
        self.assertEqual(called,[True])

    def test_hash_preparation_is_busy_and_settle_prevents_a_late_hash(self):
        node,params,_=self.weight_node(); original=node.weight_asset; observations=[]
        def asset(p):
            observations.append(node.handle({'version':1,'method':'weights.busy','params':{}})['result']['busy'])
            return original(p)
        with patch.object(Path,'home',return_value=self.root):
            manifest=node.handle({'version':1,'method':'weights.manifest','params':params})['result']['manifest']
            node.weight_asset=asset
            request=dict(params,manifest_sha256=manifest['manifest_sha256'],file_index=0,request_id='a'*64)
            result=node.handle({'version':1,'method':'weights.hash_file','params':request})
            self.assertTrue(result['ok'],result); self.assertTrue(all(observations))
            settled=node.handle({'version':1,'method':'weights.settle','params':{'request_id':'b'*64}})
            self.assertTrue(settled['ok'],settled); self.assertFalse(settled['result']['busy'])
            request['request_id']='b'*64
            self.assertFalse(node.handle({'version':1,'method':'weights.hash_file','params':request})['ok'])
