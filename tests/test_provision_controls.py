"""独立控制身份安装流程必须先检查、默认关闭，且不能改动只读连接。"""
import copy
import importlib.util
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location('control_provision', Path(__file__).resolve().parents[1] / 'scripts/provision-nodes.py')
provision = importlib.util.module_from_spec(spec); spec.loader.exec_module(provision)


class ProvisionControlTests(unittest.TestCase):
    def setUp(self):
        self.config = {'version': 1, 'coordinator': 'head', 'nodes': [
            {'id': 'head', 'host': '192.0.2.11', 'user': 'spark', 'kind': 'spark', 'observers': {}},
            {'id': 'worker', 'host': '192.0.2.12', 'user': 'spark', 'kind': 'spark', 'observers': {}},
            {'id': 'business', 'host': '192.0.2.13', 'user': 'spark', 'kind': 'dify', 'observers': {}}]}
        self.control = {'version': 1, 'enabled': False, 'generation': 'owner-one', 'roles': {'head': 'head', 'worker': 'worker', 'business': 'business'}}
        self.calls = []; self.bad_preflight = None; self.bad_discovery = False; self.bad_install = False

    def invoke(self, node, request):
        self.calls.append((node['id'], copy.deepcopy(request))); action = request['action']
        if action == 'control_preflight':
            result = {'execute_modes': False, 'nonterminal_tasks': 0, 'worker_alive': True, 'fleet': {
                'version': 1, 'local_node': 'head', 'peers': {node['id']: {'host': node['host'], 'user': node['user'], 'port': node.get('ssh_port', 22)} for node in self.config['nodes'] if node['id'] != 'head'}}}
            if self.bad_preflight: result.update(self.bad_preflight)
            return result
        if action == 'discover_control':
            return {'node_id': node['id'], 'policy': {'version': 1, 'node_id': 'wrong' if self.bad_discovery else node['id'],
                    'role': request['role'], 'generation': request['generation'], 'enabled': False}}
        if action=='discover_download_roots':return {'roots':{key:dict(spec,identity=dict(device=1,inode=2)) for key,spec in request['roots'].items()}}
        if action == 'install_control':
            return {'node_id': node['id'], 'control_enabled': self.bad_install, 'digest': request['bundle']['digest'], 'version': request['bundle']['version']}
        if action == 'control_key': return {'public_key': 'ssh-ed25519 public-control-only'}
        if action == 'authorize_control': return {'restricted': True}
        if action == 'configure_control': return {'configured': True, 'enabled': False}
        self.fail('不应调用只读安装或其他操作：' + action)

    def test_default_closed_installs_all_then_authorizes_separate_identity(self):
        result = provision.provision_controls(self.config, self.control, self.invoke)
        self.assertFalse(result['control_enabled']); self.assertEqual(result['nodes'], ['head', 'worker', 'business'])
        self.assertEqual(self.calls[0], ('head', {'action': 'control_preflight'}))
        installs = [request['bundle'] for _, request in self.calls if request['action'] == 'install_control']
        self.assertEqual(len(installs), 3)
        self.assertTrue(all(bundle['policy']['enabled'] is False for bundle in installs))
        self.assertTrue(all(set(bundle['files']) == set(provision.CONTROL_FILES) for bundle in installs))
        authorizations = [(node, request['public_key']) for node, request in self.calls if request['action'] == 'authorize_control']
        self.assertEqual(authorizations, [('worker', 'ssh-ed25519 public-control-only'), ('business', 'ssh-ed25519 public-control-only')])
        self.assertEqual(self.calls[-2], ('head', {'action': 'configure_control', 'control': self.control}))
        self.assertEqual(self.calls[-1], ('head', {'action': 'control_preflight'}))

    def test_invalid_roles_enabled_or_duplicate_target_abort_before_remote_calls(self):
        for change in ('enabled', 'head', 'roles', 'endpoint', 'kind'):
            with self.subTest(change=change):
                config, control = copy.deepcopy(self.config), copy.deepcopy(self.control)
                if change == 'enabled': control['enabled'] = True
                if change == 'head': control['roles']['head'] = 'worker'; control['roles']['worker'] = 'head'
                if change == 'roles': control['roles']['worker'] = 'business'
                if change == 'endpoint': config['nodes'][1]['host'] = config['nodes'][0]['host']
                if change == 'kind': config['nodes'][2]['kind'] = 'spark'
                with self.assertRaises(ValueError): provision.provision_controls(config, control, self.invoke)
        self.assertEqual(self.calls, [])

    def test_completion_recovery_cannot_be_enabled_during_bootstrap(self):
        for value in (True,0,None,'false'):
            with self.subTest(value=value),self.assertRaises(ValueError):provision.provision_controls(self.config,dict(self.control,completion_recovery=value),self.invoke)
        self.assertEqual(self.calls,[])

    def test_active_tasks_or_enabled_controller_abort_before_discovery(self):
        for value in ({'execute_modes': True}, {'nonterminal_tasks': 1}, {'worker_alive': False}, {'nonterminal_tasks': None}):
            self.calls = []; self.bad_preflight = value
            with self.assertRaises(ValueError): provision.provision_controls(self.config, self.control, self.invoke)
            self.assertEqual([request['action'] for _, request in self.calls], ['control_preflight'])
    def test_active_power_transport_blocks_coordinator_bootstrap(self):
        self.bad_preflight=dict(power_maintenance=True)
        with self.assertRaises(ValueError):provision.provision_controls(self.config,self.control,self.invoke)
        self.assertEqual([request['action'] for _,request in self.calls],['control_preflight'])

    def test_same_node_ids_cannot_hide_different_coordinator_endpoints(self):
        for field, value in (('host', '192.0.2.99'), ('user', 'another-user'), ('ssh_port', 2222)):
            with self.subTest(field=field):
                config = copy.deepcopy(self.config); config['nodes'][1][field] = value; self.calls = []
                with self.assertRaises(ValueError): provision.provision_controls(config, self.control, self.invoke)
                self.assertEqual([request['action'] for _, request in self.calls], ['control_preflight'])

    def test_wrong_discovery_and_wrong_install_protection_never_authorize(self):
        for stage in ('discovery', 'install'):
            self.calls = []; self.bad_discovery = stage == 'discovery'; self.bad_install = stage == 'install'
            with self.assertRaises(ValueError): provision.provision_controls(self.config, self.control, self.invoke)
            self.assertFalse(any(request['action'] in ('control_key', 'authorize_control', 'configure_control') for _, request in self.calls))

    def test_discover_only_never_installs_or_authorizes(self):
        result = provision.provision_controls(self.config, self.control, self.invoke, discover_only=True)
        self.assertEqual(result['stage'], 'discovered')
        self.assertTrue(all(request['action'] in ('control_preflight', 'discover_control') for _, request in self.calls))

    def test_runtime_control_release_contains_fixed_driver_dependencies(self):
        provision.provision_controls(self.config, self.control, self.invoke)
        bundles = [request['bundle'] for _, request in self.calls if request['action'] == 'install_control']
        required = {'agents/runtime_control.py', 'agents/runtime_sandbox.py', 'agents/model_runtime.py', 'agents/model_inventory.py'}
        self.assertTrue(all(bundle['version'] == '0.16.0' and required <= set(bundle['files']) for bundle in bundles))
        self.assertTrue(all(bundle['policy']['downloads']['enabled'] is False and bundle['policy']['downloads']['component_digest']==bundle['digest'] for bundle in bundles))

    def test_explicit_download_roots_are_pinned_but_remain_independently_closed(self):
        requested=dict(roots={'weights':dict(path='/registered/downloads')},allowed_hosts=['models.example.org'],reserve_bytes=2*1024**3)
        self.config['nodes'][1]['downloads']=requested;provision.provision_controls(self.config,self.control,self.invoke)
        bundle=next(request['bundle'] for node,request in self.calls if node=='worker' and request['action']=='install_control')
        self.assertEqual(bundle['policy']['downloads']['roots'],{'weights':dict(path='/registered/downloads',identity=dict(device=1,inode=2))})
        self.assertEqual(bundle['policy']['downloads']['allowed_hosts'],requested['allowed_hosts']);self.assertEqual(bundle['policy']['downloads']['reserve_bytes'],requested['reserve_bytes']);self.assertFalse(bundle['policy']['downloads']['enabled'])

    def test_download_discovery_cannot_substitute_a_different_root(self):
        self.config['nodes'][1]['downloads']=dict(roots={'weights':dict(path='/registered/downloads')},allowed_hosts=['models.example.org'])
        def wrong(node,request):
            result=self.invoke(node,request)
            if request['action']=='discover_download_roots':result['roots']['weights']['path']='/another/path'
            return result
        with self.assertRaises(ValueError):provision.provision_controls(self.config,self.control,wrong)
        self.assertFalse(any(request['action']=='install_control' for _,request in self.calls))

    def test_model_profile_bootstrap_requires_explicit_closed_boolean(self):
        provision.validate_control(self.config,dict(self.control,model_probes=False))
        for value in (True,0,None,'false'):
            with self.subTest(value=value),self.assertRaises(ValueError):provision.validate_control(self.config,dict(self.control,model_probes=value))
        self.bad_preflight={'verify_recipe_model':True}
        with self.assertRaises(ValueError):provision.provision_controls(self.config,self.control,self.invoke)
        self.assertEqual([request['action'] for _,request in self.calls],['control_preflight'])
