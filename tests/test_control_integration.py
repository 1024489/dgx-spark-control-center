"""通过真实客户端、节点协议和动作记录验证动态模式编排，设备动作使用隔离模拟。"""
import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from agents.control_rpc import ControlNode
from controller.executor import ModeExecutor
from controller.legacy import LegacyModeAdapter
from controller.node_client import NodeController
from controller.store import TaskStore
from core.modes import ModeStore
from controller.rpc import Principal, RPCService
from controller.runtime import configure_execution
from test_legacy import Client, Reader, registry
from writer_fixture import prepare_writer


class ControlIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name); self.root = self.home / 'coordinator'; self.root.mkdir(mode=0o700)
        (self.root / 'ssh').mkdir(mode=0o700)
        for name in ('control_ed25519', 'known_hosts'):
            self.write(self.root / 'ssh' / name, 'test-only')
        self.write(self.root / 'fleet.json', json.dumps({'version': 1, 'local_node': 'head', 'peers': {
            'worker': {'host': '192.0.2.12', 'port': 22, 'user': 'spark'},
            'business': {'host': '192.0.2.13', 'port': 22, 'user': 'spark'}}}))
        self.roles = {role: role for role in ('head', 'worker', 'business')}
        self.write(self.root / 'control.json', json.dumps({'version': 1, 'enabled': True, 'generation': 'test-owner', 'roles': self.roles}))
        self.tasks = TaskStore(self.root / 'control.sqlite'); self.modes = ModeStore(self.root / 'control.sqlite')
        self.reg = registry(); self.reader = Reader(); self.effects = Client(self.reader)
        self.nodes = {}; self.requests = []; self.lose_ack = False; self.lost = False; self.now = 0
        for role in self.roles:
            legacy = self.home / role / 'legacy'; legacy.mkdir(parents=True)
            names = ('dify_agent.py',) if role == 'business' else ('remote_agent.py', 'resources.py', 'production_routes.py', 'power_control.py')
            for name in (*names, 'manifest.json'): (legacy / name).write_text('{}')
            policy = {'version': 1, 'node_id': role, 'role': role, 'legacy_root': str(legacy), 'enabled': True, 'generation': 'test-owner',
                      'files': {name: hashlib.sha256((legacy / name).read_bytes()).hexdigest() for name in names},
                      'manifest_sha256': hashlib.sha256((legacy / 'manifest.json').read_bytes()).hexdigest()}
            prepare_writer(policy, self.home / role / 'state')
            self.nodes[role] = ControlNode(policy, self.home / role / 'state', runner=self.legacy_runner(role), state_reader=lambda node=role: self.state(node))

    @staticmethod
    def write(path, content):
        path.write_text(content); path.chmod(0o600)

    def state(self, node):
        sample = self.reader.values[node]; guard = sample['guard']
        blocked = all(v == 'blocked' for v in guard['gates'].values()) if node == 'head' else (guard['video']['blocked'] if node == 'worker' else guard['blocked'])
        return {'boot_id': sample.get('resources', {}).get('boot_id') or guard['boot_id'], 'blocked': blocked, 'route': guard.get('route')}

    def legacy_runner(self, node):
        def run(command, **kwargs):
            operation = command[3]; target = command[4] if len(command) > 4 else ''
            value = self.effects.call(node, operation, target)
            if operation == 'route': value['old_connections_drained'] = True
            if node == 'business' and operation in ('block', 'open'): value = {'blocked': operation == 'block'}
            return subprocess.CompletedProcess(command, 0, json.dumps(value), '')
        return run

    def transport(self, command, **kwargs):
        node = 'head' if command[0] != 'ssh' else {'192.0.2.12': 'worker', '192.0.2.13': 'business'}[command[-2]]
        request = json.loads(kwargs['input']); self.requests.append((node, request))
        response = self.nodes[node].handle(request)
        if request['method'] == 'capabilities' and response.get('ok') is True:
            # 本夹具直接加载源码类；补齐真实安装后才有的发布元数据，动作仍经过实际节点协议。
            response['result'].update(component_version='0.5.0', component_digest='a'*64)
        if self.lose_ack and not self.lost and request['method'] == 'action':
            self.lost = True
            raise subprocess.TimeoutExpired(command, kwargs['timeout'])
        return subprocess.CompletedProcess(command, 0, json.dumps(response), '')

    def execute(self, running):
        mode = self.modes.save({'name': '可随时更名的自定义模式', 'description': '', 'scope': ['head', 'worker'],
                                'desired': {key: 'running' if key in running else 'stopped' for key in self.reg['services']}}, catalog_revision=1)
        task = self.tasks.submit('admin', mode['id'], 'apply_mode', {'mode_id': mode['id'], 'revision': mode['revision']})
        client = NodeController(self.root, self.tasks, task['id'], home=self.home, runner=self.transport)
        def sleep(seconds): self.now += seconds
        adapter = LegacyModeAdapter(self.reg, self.reader, client, self.roles, sleep=sleep, clock=lambda: self.now, poll_interval=.01, drain_timeout=1, load_timeout=1)
        result = ModeExecutor(self.tasks, self.modes, adapter).run(task['id'])
        return result, adapter, mode

    def test_four_combinations_use_identical_protocol_and_both_durable_journals(self):
        for running in (['vector', 'chat', 'video'], ['vector', 'chat', 'embedding', 'replica', 'route'], ['vector', 'pair'], ['vector', 'chat']):
            with self.subTest(running=running):
                result, adapter, mode = self.execute(running)
                self.assertEqual(result['status'], 'succeeded', self.tasks.events(result['id']))
                self.assertTrue(adapter.verify(mode['desired']))
                intents = [value for key, value in self.tasks.checkpoints(result['id']).items() if key.startswith('node-intent:')]
                self.assertTrue(intents)
                for request in intents:
                    params = request['params']; node = self.nodes[params['node_id']]
                    receipt = node.receipt({key: params[key] for key in ('node_id', 'generation', 'task_id', 'action_id')})
                    self.assertEqual(receipt['status'], 'succeeded')
                    self.assertEqual(params['task_id'], result['id'])
                self.assertNotIn(('head', 'stop', 'protected.embedding'), self.effects.calls)

    def test_lost_ack_recovers_real_node_receipt_without_repeating_effect(self):
        self.lose_ack = True
        result, _, _ = self.execute(['vector', 'chat'])
        self.assertEqual(result['status'], 'succeeded', self.tasks.events(result['id']))
        actions = [request['params']['action_id'] for _, request in self.requests if request['method'] == 'action']
        receipts = [request['params']['action_id'] for _, request in self.requests if request['method'] == 'receipt']
        self.assertEqual(receipts, [actions[0]]); self.assertEqual(len(actions), len(set(actions)))
        self.assertEqual(len(self.effects.calls), len(actions))

    def test_disabled_node_refuses_without_changing_models(self):
        self.nodes['worker'].policy['enabled'] = False
        result, _, _ = self.execute(['vector', 'pair'])
        self.assertNotEqual(result['status'], 'succeeded')
        self.assertFalse(any(operation in ('start', 'stop', 'route') for _, operation, _ in self.effects.calls))

    def test_configured_factory_rpc_and_node_protocol_execute_four_combinations(self):
        service = RPCService(self.root); service.fleet = self.reader
        service.registry.save({key: value for key, value in self.reg.items() if key != 'revision'}, 0)
        configure_execution(service, self.root, home=self.home, runner=self.transport)
        self.assertTrue(service.execute_modes)
        for index, running in enumerate((['vector', 'chat', 'video'], ['vector', 'chat', 'embedding', 'replica', 'route'], ['vector', 'pair'], ['vector', 'chat'])):
            mode = service.modes.save({'name': '工厂通用组合', 'description': '', 'scope': ['head', 'worker'],
                'desired': {key: 'running' if key in running else 'stopped' for key in self.reg['services']}}, catalog_revision=1)
            response = service.handle({'version': 1, 'id': str(index), 'method': 'tasks.submit', 'params': {'key': str(index), 'action': 'apply_mode',
                'payload': {'mode_id': mode['id'], 'revision': 1, 'control_generation': 'test-owner'}}}, Principal('uid:501', 'admin'))
            self.assertTrue(response['ok'], response); task = response['result']
            adapter = service.mode_adapter_factory(task['id'])
            adapter.sleep = lambda seconds: setattr(self, 'now', self.now + seconds)
            adapter.clock = lambda: self.now; adapter.drain_timeout = 30; adapter.load_timeout = 30
            result = ModeExecutor(service.tasks, service.modes, adapter).run(task['id'])
            self.assertEqual(result['status'], 'succeeded', service.tasks.events(task['id']))
            self.assertTrue(adapter.verify(mode['desired']))
            self.assertTrue(any('暂停新增业务' in event['message'] for event in service.tasks.events(task['id'])))
        self.assertNotIn(('head', 'stop', 'protected.embedding'), self.effects.calls)
