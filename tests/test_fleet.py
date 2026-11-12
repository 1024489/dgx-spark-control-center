"""受限节点采样、目标身份与未知状态合约。"""
import json
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from controller.fleet import FleetReader


class FleetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.root = self.home / 'state'; self.root.mkdir(mode=0o700)
        (self.root / 'ssh').mkdir(mode=0o700)
        for name in ('readonly_ed25519', 'known_hosts'):
            path = self.root / 'ssh' / name; path.write_text('test-only'); path.chmod(0o600)
        self.config = {'version': 1, 'local_node': 'head', 'peers': {'worker': {'host': '192.0.2.12', 'user': 'spark', 'port': 22}}}
        self.write_config()
        self.calls = []
        self.wrong_id = False

    def write_config(self):
        path = self.root / 'fleet.json'; path.write_text(json.dumps(self.config)); path.chmod(0o600)

    def runner(self, command, **kwargs):
        self.calls.append((command, kwargs))
        node_id = 'worker' if command[0] == 'ssh' else 'head'
        result = {'version': 1, 'ok': True, 'result': {'node_id': 'wrong' if self.wrong_id else node_id, 'online': True, 'observed_at': 123, 'services': {}}}
        return subprocess.CompletedProcess(command, 0, json.dumps(result), '')

    def reader(self, runner=None):
        return FleetReader(self.root, home=self.home, runner=runner or self.runner)

    def test_fixed_readonly_request_and_strict_ssh_identity(self):
        observed = self.reader().collect(['head', 'worker', 'unknown'])
        self.assertTrue(observed['head']['online']); self.assertTrue(observed['worker']['online'])
        self.assertFalse(observed['unknown']['online'])
        remote = next(c for c in self.calls if c[0][0] == 'ssh')
        for option in ('StrictHostKeyChecking=yes', 'IdentitiesOnly=yes', 'ForwardAgent=no', 'ClearAllForwardings=yes'):
            self.assertIn(option, remote[0])
        self.assertIn('/dev/null', remote[0])
        self.assertEqual(json.loads(remote[1]['input']), {'version': 1, 'method': 'status', 'params': {}})
        self.assertEqual(remote[0][-1], 'python3 -B .local/share/sparkmanager-node/current/spark_node.py')
        self.assertNotIn('shell', remote[1])

    def test_response_node_mismatch_is_not_an_online_sample(self):
        self.wrong_id = True
        observed = self.reader().collect(['worker'])
        self.assertFalse(observed['worker']['online']); self.assertNotIn('observed_at', observed['worker'])

    def test_timeout_and_bad_json_never_look_stopped_or_idle(self):
        def timeout(command, **kwargs): raise subprocess.TimeoutExpired(command, kwargs['timeout'])
        def malformed(command, **kwargs): return subprocess.CompletedProcess(command, 0, 'not json', '')
        for runner in (timeout, malformed):
            result = self.reader(runner).collect(['head'])['head']
            self.assertFalse(result['online']); self.assertNotIn('services', result)

    def test_unsafe_connection_or_private_file_never_invokes_process(self):
        self.config['peers']['worker']['host'] = '-oProxyCommand=bad'; self.write_config()
        self.assertFalse(self.reader().collect(['worker'])['worker']['online'])
        self.assertEqual(self.calls, [])
        self.config['peers']['worker']['host'] = '192.0.2.12'; self.write_config()
        key = self.root / 'ssh/readonly_ed25519'; key.chmod(0o644)
        self.assertFalse(self.reader().collect(['worker'])['worker']['online'])
        self.assertEqual(self.calls, [])

    def test_nodes_are_sampled_concurrently(self):
        barrier = threading.Barrier(2)
        def synchronized(command, **kwargs):
            barrier.wait(timeout=3)
            return self.runner(command, **kwargs)
        observed = self.reader(synchronized).collect(['head', 'worker'])
        self.assertTrue(all(v['online'] for v in observed.values()))

    def test_missing_fleet_is_explicitly_unconfigured(self):
        (self.root / 'fleet.json').unlink()
        self.assertFalse(self.reader().collect(['head'])['head']['online'])
        self.assertEqual(self.calls, [])

    def test_more_than_eight_nodes_start_in_one_bounded_sampling_round(self):
        self.config['peers'] = {'worker' + str(i): {'host': '192.0.2.' + str(20 + i), 'user': 'spark', 'port': 22} for i in range(9)}
        self.write_config(); barrier = threading.Barrier(9)
        ids = {peer['host']: node for node, peer in self.config['peers'].items()}
        def synchronized(command, **kwargs):
            barrier.wait(timeout=3)
            response = {'version': 1, 'ok': True, 'result': {'node_id': ids[command[-2]], 'online': True}}
            return subprocess.CompletedProcess(command, 0, json.dumps(response), '')
        self.assertTrue(all(v['online'] for v in self.reader(synchronized).collect(ids.values()).values()))

    def test_fixed_inventory_query_verifies_node_and_inventory_schema(self):
        def run(command,**kwargs):
            self.calls.append((command,kwargs)); request=json.loads(kwargs['input']); self.assertEqual(request,{'version':1,'method':'inventory','params':{}})
            value={'node_id':'worker' if command[0]=='ssh' else 'head','online':True,'observed_at':123,'supported':True,'complete':False,'assets':{}}
            return subprocess.CompletedProcess(command,0,json.dumps({'version':1,'ok':True,'result':value}),'')
        value=self.reader(run).inventory(['head','worker']); self.assertTrue(all(item['online'] for item in value.values()))
        self.assertFalse(value['head']['complete'])
        self.assertFalse(self.reader().inventory(['head'])['head']['online'])

    def test_fixed_weight_queries_use_registered_identity_and_bounded_hash_timeout(self):
        def run(command, **kwargs):
            request=json.loads(kwargs['input']); self.calls.append((command,kwargs))
            method=request['method']; field={'weights.manifest':'manifest','weights.hash_file':'hash','weights.busy':'busy','weights.settle':'busy'}[method]
            value={'node_id':'worker','online':True,'observed_at':123,field:False if field=='busy' else {'example':True}}
            return subprocess.CompletedProcess(command,0,json.dumps({'version':1,'ok':True,'result':value}),'')
        reader=self.reader(run); expected={'container_id':'c'*64}
        self.assertEqual(reader.weight_manifest('worker','qwen',expected),{'example':True})
        self.assertEqual(reader.weight_hash('worker','qwen',expected,'a'*64,1,'b'*64),{'example':True})
        self.assertFalse(reader.weight_busy('worker'))
        self.assertEqual(json.loads(self.calls[1][1]['input']),{'version':1,'method':'weights.hash_file','params':{'binding':'qwen','expected':expected,'manifest_sha256':'a'*64,'file_index':1,'request_id':'b'*64}})
        self.assertFalse(reader.weight_settle('worker','b'*64))
        self.assertEqual(self.calls[1][1]['timeout'],210); self.assertEqual(self.calls[0][1]['timeout'],15)
        self.assertIn('IdentitiesOnly=yes',self.calls[1][0]); self.assertNotIn('shell',self.calls[1][1])

    def test_weight_query_rejects_unknown_target_and_malformed_or_wrong_node_response(self):
        with self.assertRaises(ValueError): self.reader().weight_busy('outside')
        self.assertEqual(self.calls,[])
        for value in ({'node_id':'head','online':True,'observed_at':123,'busy':False},
                      {'node_id':'worker','online':True,'observed_at':123,'busy':None},
                      {'node_id':'worker','online':False,'observed_at':123,'busy':False}):
            def run(command, **kwargs): return subprocess.CompletedProcess(command,0,json.dumps({'version':1,'ok':True,'result':value}),'')
            with self.subTest(value=value), self.assertRaises(ValueError): self.reader(run).weight_busy('worker')

    def test_weight_transport_failure_is_unknown_not_idle(self):
        def timeout(command, **kwargs): raise subprocess.TimeoutExpired(command,kwargs['timeout'])
        with self.assertRaises(ValueError): self.reader(timeout).weight_busy('worker')

    def test_runtime_query_pins_transport_and_keeps_unknown_evidence(self):
        expected={'container_id':'c'*64}
        def run(command,**kwargs):
            self.calls.append((command,kwargs)); request=json.loads(kwargs['input'])
            self.assertEqual(request,{'version':1,'method':'model.runtime','params':{'binding':'qwen','expected':expected}})
            value={'node_id':'worker','online':True,'observed_at':123,'runtime':{'source':expected,'complete':False,'deployment_verified':False}}
            return subprocess.CompletedProcess(command,0,json.dumps({'version':1,'ok':True,'result':value}),'')
        reader=self.reader(run); pin=reader.weight_identity('worker')
        self.assertFalse(reader.model_runtime('worker','qwen',expected,transport_pin=pin)['complete'])
        self.assertEqual(self.calls[0][1]['timeout'],30)
        self.config['peers']['worker']['host']='192.0.2.99'; self.write_config()
        with self.assertRaises(ValueError): reader.model_runtime('worker','qwen',expected,transport_pin=pin)
        self.assertEqual(len(self.calls),1)

    def test_changed_connection_cannot_settle_old_request_on_replacement_node(self):
        reader=self.reader(); pin=reader.weight_identity('worker')
        self.config['peers']['worker']['host']='192.0.2.99'; self.write_config()
        with self.assertRaises(ValueError): reader.weight_settle('worker','a'*64,transport_pin=pin)
        self.assertEqual(self.calls,[])

    def test_changed_host_pins_during_response_is_unknown(self):
        def changed(command,**kwargs):
            self.root.joinpath('ssh/known_hosts').write_text('replacement-host-pin')
            return subprocess.CompletedProcess(command,0,json.dumps({'version':1,'ok':True,'result':{'node_id':'worker','online':True,'observed_at':123,'busy':False}}),'')
        reader=self.reader(changed); pin=reader.weight_identity('worker')
        with self.assertRaises(ValueError): reader.weight_settle('worker','a'*64,transport_pin=pin)
