"""隔离导入必须经过既有控制权、共享节点锁和原动作回执。"""
import copy
import hashlib
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from agents import runtime_control
from agents.control_rpc import ControlNode
from core.database import canonical
from test_runtime_sandbox import ACTION, BOOT, CONTAINER, IMAGE, DockerFixture
from writer_fixture import prepare_writer

SOURCE = 'e'*64


class RuntimeControlTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name); legacy = self.root/'legacy'; legacy.mkdir()
        self.original = {'Id': SOURCE, 'Image': IMAGE, 'Config': {'Cmd': ['vllm', 'serve', '/model']}, 'HostConfig': {}}
        self.source = {'container_id': SOURCE, 'image_id': IMAGE,
                       'container_config_sha256': hashlib.sha256(json.dumps([self.original['Config'], self.original['HostConfig']], sort_keys=True).encode()).hexdigest()}
        names = ('remote_agent.py', 'resources.py', 'production_routes.py', 'power_control.py')
        for name in names: (legacy/name).write_text('# 既有固定组件\n')
        self.manifest = {'role': 'head', 'containers': {'original': {'id': SOURCE, 'image': IMAGE, 'config_sha256': self.source['container_config_sha256']}}}
        (legacy/'manifest.json').write_text(json.dumps(self.manifest))
        self.policy = {'version': 1, 'node_id': 'head', 'role': 'head', 'legacy_root': str(legacy),
            'files': {name: hashlib.sha256((legacy/name).read_bytes()).hexdigest() for name in names},
            'manifest_sha256': hashlib.sha256((legacy/'manifest.json').read_bytes()).hexdigest(), 'generation': 'owner-one', 'enabled': False}
        self.state = self.root/'state'; self.state.mkdir(mode=0o700)
        self.docker = DockerFixture(); self.legacy_calls = []
        self.api = self.docker.request
        self.api_patch = patch.object(runtime_control, '_DockerAPI', return_value=self)
        self.api_patch.start(); self.addCleanup(self.api_patch.stop)
        self.boot_patch = patch.object(runtime_control, 'read_boot_id', return_value=BOOT)
        self.boot_patch.start(); self.addCleanup(self.boot_patch.stop)
        self.memory_patch = patch.object(runtime_control, 'available_memory', return_value=16*1024**3)
        self.memory_patch.start(); self.addCleanup(self.memory_patch.stop)
        self.node = self.make_node()

    def request(self, method, path, *args, **kwargs):
        if path == '/containers/'+SOURCE+'/json': return copy.deepcopy(self.original)
        return self.api(method, path, *args, **kwargs)

    def make_node(self):
        path = self.state/'policy.json'; path.write_text(json.dumps(self.policy)); path.chmod(0o600)
        def legacy(command, **kwargs): self.legacy_calls.append(command); raise AssertionError('隔离导入不调用既有服务操作')
        return ControlNode(self.policy, self.state, runner=legacy, state_reader=lambda: {'boot_id': BOOT, 'blocked': True})

    def enable(self):
        self.policy['enabled'] = True; prepare_writer(self.policy, self.state); self.node = self.make_node()

    def params(self):
        return {'node_id': 'head', 'generation': 'owner-one', 'task_id': 'runtime-task', 'action_id': ACTION,
                'expected_boot': BOOT, 'source': dict(self.source)}

    def call(self, method='runtime.probe', params=None):
        return self.node.handle({'version': 1, 'id': 'runtime-request', 'method': method, 'params': params if params is not None else self.params()})

    def receipt(self):
        return self.call('receipt', {key: self.params()[key] for key in ('node_id', 'generation', 'task_id', 'action_id')})

    def test_closed_and_unowned_control_never_creates_action_or_container(self):
        self.assertFalse(self.call()['ok']); self.assertFalse((self.state/'actions.sqlite').exists())
        self.policy['enabled'] = True; self.node = self.make_node()
        self.assertFalse(self.call()['ok']); self.assertEqual(self.docker.count('/create?'), 0)

    def test_success_binds_node_generation_task_and_original_source(self):
        self.enable(); result = self.call()
        self.assertTrue(result['ok'], result); value = result['result']
        self.assertEqual(value['status'], 'succeeded'); self.assertEqual(value['node_id'], 'head')
        self.assertEqual(value['generation'], 'owner-one'); self.assertEqual(value['task_id'], 'runtime-task')
        self.assertEqual(value['source'], self.source); self.assertEqual(value['container_id'], CONTAINER)
        self.assertFalse(value['deployment_verified']); self.assertFalse(value['deployable'])
        self.assertEqual(self.legacy_calls, []); self.assertEqual(self.receipt()['result']['status'], 'succeeded')

    def test_duplicate_original_request_reuses_ack_without_new_probe(self):
        self.enable(); result = self.call(); self.assertEqual(self.call()['result'], result['result'])
        self.assertEqual(self.docker.count('/create?'), 1); self.assertEqual(self.docker.count('/start'), 1)
        self.assertFalse(self.call(params=dict(self.params(), task_id='another-task'))['ok'])

    def test_unknown_image_source_or_boot_never_reaches_create(self):
        self.enable()
        for change in ({'source': dict(self.source, image_id='sha256:'+'f'*64)}, {'source': dict(self.source, container_id='f'*64)}, {'expected_boot': 'old-boot'}, {'command': 'anything'}):
            with self.subTest(change=change): self.assertFalse(self.call(params=dict(self.params(), **change))['ok'])
        self.assertEqual(self.docker.count('/create?'), 0)

    def test_drifted_registered_container_and_low_memory_are_rejected(self):
        self.enable(); self.original['Config']['Cmd'] = ['changed']
        self.assertFalse(self.call()['ok']); self.original['Config']['Cmd'] = ['vllm', 'serve', '/model']
        self.memory_patch.stop()
        with patch.object(runtime_control, 'available_memory', return_value=2*1024**3): self.assertFalse(self.call()['ok'])
        self.assertEqual(self.docker.count('/create?'), 0)

    def test_shared_operation_lock_blocks_legacy_actions_and_allows_receipt_read(self):
        self.enable(); entered = threading.Event(); release = threading.Event(); responses = []
        request = self.api
        def wait(method, path, *args, **kwargs):
            if '/wait?' in path: entered.set(); release.wait(timeout=3)
            return request(method, path, *args, **kwargs)
        self.api = wait
        worker = threading.Thread(target=lambda: responses.append(self.call())); worker.start()
        try:
            self.assertTrue(entered.wait(timeout=2))
            legacy = {'node_id': 'head', 'generation': 'owner-one', 'task_id': 'other-task', 'action_id': 'other-action',
                      'operation': 'stop', 'target': 'qwen', 'expected_boot': BOOT, 'require_blocked': True}
            self.assertFalse(self.call('action', legacy)['ok']); self.assertEqual(self.legacy_calls, [])
            self.assertEqual(self.receipt()['result']['status'], 'running')
        finally: release.set(); worker.join(timeout=3)
        self.assertTrue(responses[0]['ok'])

    def test_delayed_create_recovery_only_cleans_original_and_never_starts(self):
        self.enable(); self.docker.delayed_create = True
        first = self.call(); self.assertFalse(first['ok']); self.assertEqual(self.receipt()['result']['status'], 'unconfirmed')
        self.assertFalse(self.call()['ok']); self.assertFalse(self.call('runtime.recover')['ok'])
        self.assertEqual(self.docker.count('/create?'), 1)
        self.docker.create_record(); recovered = self.call('runtime.recover')
        self.assertTrue(recovered['ok'], recovered); self.assertEqual(recovered['result']['status'], 'failed')
        self.assertTrue(recovered['result']['cleanup_confirmed']); self.assertEqual(self.docker.count('/start'), 0)

    def test_recover_without_original_node_intent_or_driver_record_never_starts(self):
        self.enable(); self.assertFalse(self.call('runtime.recover')['ok'])
        with self.node.journal().connect(write=True) as db:
            db.execute('INSERT INTO node_actions VALUES (?,?,?,NULL)', (ACTION, canonical(dict(self.params(), kind='runtime.probe')), 'running'))
        self.assertFalse(self.call('runtime.recover')['ok']); self.assertEqual(self.docker.count('/create?'), 0)

    def test_import_failure_with_confirmed_cleanup_is_known_response(self):
        self.enable(); self.docker.exit_code = 1
        result = self.call(); self.assertTrue(result['ok'], result)
        self.assertEqual(result['result']['status'], 'failed'); self.assertTrue(result['result']['cleanup_confirmed'])
        self.assertEqual(self.receipt()['result']['status'], 'succeeded')

    def test_unsettled_other_isolation_blocks_new_cpu_probe(self):
        self.enable();self.docker.delete_unavailable=True;self.assertFalse(self.call()['ok'])
        response=self.call(params=dict(self.params(),action_id='b'*32,task_id='other-task'))
        self.assertFalse(response['ok']);self.assertEqual(response['error']['code'],'control_rejected')
        self.assertEqual(self.docker.count('/create?'),1)
        self.docker.delete_unavailable=False;self.assertTrue(self.call('runtime.recover')['ok'])

    def test_policy_change_after_instantiation_denies_runtime_guard(self):
        self.enable(); (self.state/'policy.json').write_text(json.dumps(dict(self.policy, enabled=False)))
        self.assertFalse(self.call()['ok']); self.assertEqual(self.docker.count('/create?'), 0)

    def test_orphaned_driver_record_cannot_recreate_node_intent_or_rebind_task(self):
        self.enable(); self.assertTrue(self.call()['ok'])
        with self.node.journal().connect(write=True) as db: db.execute('DELETE FROM node_actions WHERE action_id=?', (ACTION,))
        result = self.call(params=dict(self.params(), task_id='another-task'))
        self.assertFalse(result['ok'])
        with self.node.journal().connect() as db: self.assertEqual(db.execute('SELECT COUNT(*) FROM node_actions').fetchone()[0], 0)
        self.assertEqual(self.docker.count('/create?'), 1); self.assertEqual(self.docker.count('/start'), 1)
