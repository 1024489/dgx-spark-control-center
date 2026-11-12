"""固定节点客户端先记意图、独立身份、回执丢失不重发的合约。"""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from controller.node_client import NodeController, UnconfirmedNodeAction
from controller.store import TaskStore
from core.modes import ModeStore
from test_modes import mode


class NodeClientTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name); self.root = self.home / 'state'; self.root.mkdir(mode=0o700)
        (self.root / 'ssh').mkdir(mode=0o700)
        for name in ('control_ed25519', 'known_hosts'):
            path = self.root / 'ssh' / name; path.write_text('test-only'); path.chmod(0o600)
        self.fleet = {'version': 1, 'local_node': 'head', 'peers': {'worker': {'host': '192.0.2.12', 'user': 'spark', 'port': 22}, 'business': {'host': '192.0.2.13', 'user': 'spark', 'port': 22}}}
        self.control = {'version': 1, 'enabled': True, 'generation': 'owner-one', 'roles': {'head': 'head', 'worker': 'worker', 'business': 'business'}}
        self.write('fleet.json', self.fleet); self.write('control.json', self.control)
        self.tasks = TaskStore(self.root / 'control.sqlite'); modes = ModeStore(self.root / 'control.sqlite'); item = modes.save(mode())
        self.task = self.tasks.submit('admin', 'mode', 'apply_mode', {'mode_id': item['id'], 'revision': 1})
        self.tasks.claim(self.task['id'], ['entry:managed']); self.tasks.transition(self.task['id'], 'waiting_drain', '测试排空')
        self.calls = []; self.effects = 0; self.lost = False; self.receipt_status = 'succeeded'; self.bad_id = False

    def write(self, name, value):
        path = self.root / name; path.write_text(json.dumps(value)); path.chmod(0o600)

    def runner(self, command, **kwargs):
        request = json.loads(kwargs['input']); self.calls.append((command, request, kwargs))
        if request['method'] == 'capabilities':
            node = 'head' if command[0] != 'ssh' else ('worker' if command[-2] == '192.0.2.12' else 'business')
            result = {'node_id': node, 'role': node, 'enabled': True, 'generation': 'owner-one'}
        elif request['method'] == 'action':
            action = request['params']['action_id']
            self.assertIn('node-intent:' + action, self.tasks.checkpoints(self.task['id']))
            self.effects += 1
            if self.lost: raise subprocess.TimeoutExpired(command, kwargs['timeout'])
            result = {'ok': True}
        else:
            result = {'action_id': request['params']['action_id'], 'status': self.receipt_status,
                      'response': {'ok': True, 'result': {'ok': True}} if self.receipt_status == 'succeeded' else None}
        response = {'version': 1, 'id': 'wrong-id' if self.bad_id else request['id'], 'ok': True, 'result': result}
        return subprocess.CompletedProcess(command, 0, json.dumps(response), '')

    def client(self): return NodeController(self.root, self.tasks, self.task['id'], home=self.home, runner=self.runner)

    def test_dedicated_identity_strict_ssh_and_intent_before_action(self):
        result = self.client().call('worker', 'stop', 'qwen', expected_boot='worker-boot', require_blocked=True)
        self.assertTrue(result['ok']); self.assertEqual(self.effects, 1)
        command, request, kwargs = self.calls[0]
        self.assertIn(str(self.root / 'ssh/control_ed25519'), command)
        for option in ('StrictHostKeyChecking=yes', 'IdentitiesOnly=yes', 'ForwardAgent=no', 'ClearAllForwardings=yes'):
            self.assertIn(option, command)
        self.assertEqual(command[-1], 'python3 -B .local/share/sparkmanager-control/current/spark_control.py')
        self.assertEqual(request['params']['expected_boot'], 'worker-boot'); self.assertTrue(request['params']['require_blocked'])
        self.assertNotIn('shell', kwargs)
        self.assertTrue(any(key.startswith('node-result:') for key in self.tasks.checkpoints(self.task['id'])))

    def test_lost_ack_queries_same_action_receipt_without_second_write(self):
        self.lost = True
        self.assertTrue(self.client().call('head', 'stop', 'qwen', expected_boot='head-boot', require_blocked=True)['ok'])
        self.assertEqual(self.effects, 1)
        self.assertEqual([value[1]['method'] for value in self.calls], ['action', 'receipt'])
        self.assertEqual(self.calls[0][1]['params']['action_id'], self.calls[1][1]['params']['action_id'])

    def test_pending_or_unreadable_receipt_never_becomes_success(self):
        self.lost = True; self.receipt_status = 'running'
        with self.assertRaises(UnconfirmedNodeAction): self.client().call('head', 'stop', 'qwen', expected_boot='head-boot', require_blocked=True)
        self.assertEqual(self.effects, 1)

    def test_no_network_action_when_intent_cannot_be_saved(self):
        with patch.object(self.tasks, 'record_node_intent', side_effect=OSError('存储不可用')):
            with self.assertRaises(OSError): self.client().call('worker', 'stop', 'qwen', expected_boot='worker-boot', require_blocked=True)
        self.assertEqual(self.calls, [])

    def test_action_requires_owned_mode_task_and_global_entry_lock(self):
        self.tasks.transition(self.task['id'], 'failed', '终结并解锁')
        with self.assertRaises(ValueError): self.client().call('head', 'block', 'all')
        self.assertEqual(self.calls, [])

    def test_disabled_configuration_still_allows_capability_query(self):
        self.control['enabled'] = False; self.write('control.json', self.control)
        client = self.client()
        self.assertEqual(client.capabilities('worker')['node_id'], 'worker')
        with self.assertRaises(ValueError): client.call('worker', 'block', 'all')
        self.assertEqual([value[1]['method'] for value in self.calls], ['capabilities'])

    def test_response_correlation_and_unknown_nodes_are_rejected(self):
        self.bad_id = True
        with self.assertRaises(UnconfirmedNodeAction): self.client().call('head', 'stop', 'qwen', expected_boot='head-boot', require_blocked=True)
        before = len(self.calls)
        with self.assertRaises(ValueError): self.client().call('unregistered', 'block', 'all')
        self.assertEqual(len(self.calls), before)

    def test_remote_generation_and_role_must_match_capability_query(self):
        self.control['generation'] = 'new-owner'; self.write('control.json', self.control)
        with self.assertRaises(ValueError): self.client().capabilities('worker')
