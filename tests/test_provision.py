"""通过 Mac 现有连接引导独立只读节点，主机公钥来自已认证连接。"""
import copy
import importlib.util
import tempfile
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location('provision', Path(__file__).resolve().parents[1] / 'scripts/provision-nodes.py')
provision = importlib.util.module_from_spec(spec); spec.loader.exec_module(provision)


class ProvisionTests(unittest.TestCase):
    def setUp(self):
        self.config = {'version': 1, 'coordinator': 'head', 'nodes': [
            {'id': 'head', 'host': '192.0.2.11', 'user': 'spark', 'kind': 'spark', 'observers': {}},
            {'id': 'worker', 'host': '192.0.2.12', 'user': 'spark', 'kind': 'spark', 'observers': {}},
            {'id': 'business', 'host': '192.0.2.13', 'user': 'spark', 'kind': 'dify', 'observers': {}}]}
        self.calls = []

    def invoke(self, node, request):
        self.calls.append((node['id'], copy.deepcopy(request)))
        action = request['action']
        if action == 'discover':
            return {'policy': {'node_id': node['id']}, 'host_key': 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMTEzQ40H4YTQxKE4sMEXV8RV2RSxowpcGZ1tqrLhGQz', 'parameters': {}}
        if action == 'install': return {'node_id': node['id'], 'readonly': True, 'digest': request['bundle']['digest']}
        if action == 'reader_key': return {'public_key': 'ssh-ed25519 public-material-only'}
        if action == 'authorize': return {'restricted': True}
        return {'configured': True}

    def test_bootstrap_uses_verified_host_keys_and_only_distributes_public_key(self):
        receipt = provision.provision(self.config, self.invoke)
        self.assertEqual(receipt['nodes'], ['head', 'worker', 'business'])
        installs = [c for c in self.calls if c[1]['action'] == 'install']
        self.assertEqual(len(installs), 3)
        self.assertTrue(all(set(c[1]['bundle']['files']) == {'agents/node_rpc.py', 'agents/readonly_probe.py', 'agents/model_inventory.py', 'agents/weight_files.py', 'agents/model_runtime.py', 'agents/storage_inventory.py', 'agents/system_inventory.py', 'core/__init__.py', 'core/system_versions.py'} for c in installs))
        self.assertTrue(all(c[1]['bundle']['version'] == '0.11.0' for c in installs))
        authorizations = [c for c in self.calls if c[1]['action'] == 'authorize']
        self.assertEqual([c[0] for c in authorizations], ['worker', 'business'])
        self.assertTrue(all(c[1]['public_key'] == 'ssh-ed25519 public-material-only' for c in authorizations))
        configured = self.calls[-1]
        self.assertEqual(configured[0], 'head')
        self.assertEqual(configured[1]['fleet']['peers']['business']['host'], '192.0.2.13')
        self.assertTrue(configured[1]['host_lines'][0].startswith('192.0.2.12 ssh-ed25519 '))
        self.assertNotIn('private', str(receipt))

    def test_invalid_or_duplicate_node_never_runs_remote_program(self):
        for change in ('duplicate', 'host', 'coordinator'):
            config = copy.deepcopy(self.config)
            if change == 'duplicate': config['nodes'][1]['id'] = 'head'
            elif change == 'host': config['nodes'][1]['host'] = '-oProxyCommand=bad'
            else: config['coordinator'] = 'missing'
            with self.assertRaises(ValueError): provision.provision(config, self.invoke)
        self.assertEqual(self.calls, [])

    def test_wrong_discovery_identity_aborts_before_installation(self):
        def wrong(node, request):
            result = self.invoke(node, request)
            if request['action'] == 'discover': result['policy']['node_id'] = 'wrong'
            return result
        with self.assertRaises(ValueError): provision.provision(self.config, wrong)
        self.assertFalse(any(c[1]['action'] != 'discover' for c in self.calls))

    def test_explicit_roots_are_pinned_during_discovery_before_installation(self):
        requested={'models':dict(category='model_weights',path='/registered-models')};self.config['nodes'][0]['storage_roots']=requested
        pinned={'models':dict(requested['models'],identity=dict(device=1,inode=2))}
        def invoke(node,request):
            if request['action']=='discover_storage_roots':
                self.calls.append((node['id'],copy.deepcopy(request)));self.assertEqual(request['roots'],requested);return dict(roots=pinned)
            return self.invoke(node,request)
        result=provision.provision(self.config,invoke,discover_only=True)
        self.assertEqual(result['discoveries']['head']['policy']['storage_roots'],pinned)
        self.assertFalse(any(c[1]['action']=='install' for c in self.calls))

    def test_ssh_uses_existing_identity_and_strict_host_verification(self):
        node = dict(self.config['nodes'][0], ssh_alias='Spark1', identity_file='/tmp/key reference', python='python3')
        args = provision.ssh_arguments(node)
        self.assertIn('StrictHostKeyChecking=yes', args)
        self.assertIn('Hostname=192.0.2.11', args)
        self.assertIn('/tmp/key reference', args)
        self.assertEqual(args[-1], 'Spark1')
