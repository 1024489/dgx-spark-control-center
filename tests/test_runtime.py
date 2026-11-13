"""实际配置驱动的任务适配器：全部节点交接就绪、代际固定、取消与进度持久化。"""
import importlib
import json
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

from controller.rpc import Principal, RPCService
from controller.daemon import ControllerServer
from test_legacy import Reader, registry


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.runtime = importlib.import_module('controller.runtime')
        self.tmp = tempfile.TemporaryDirectory(prefix='sm-runtime-', dir='/tmp'); self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve(); self.root = self.home / 'state'; self.root.mkdir(mode=0o700)
        (self.root / 'ssh').mkdir(mode=0o700)
        for name in ('control_ed25519', 'known_hosts'): self.write(self.root / 'ssh' / name, 'test-only')
        self.control = {'version': 1, 'enabled': True, 'generation': 'owner-one', 'roles': {'head': 'head', 'worker': 'worker', 'business': 'business'}}
        self.fleet = {'version': 1, 'local_node': 'head', 'peers': {'worker': {'host': '192.0.2.12', 'user': 'spark', 'port': 22}, 'business': {'host': '192.0.2.13', 'user': 'spark', 'port': 22}}}
        self.write(self.root / 'control.json', json.dumps(self.control)); self.write(self.root / 'fleet.json', json.dumps(self.fleet))
        self.reader = Reader(); self.calls = []; self.defects = {}; self.channel_error = None
        self.service = RPCService(self.root); self.service.fleet = self.reader
        document = registry(); document.pop('revision'); self.service.registry.save(document, 0)
        self.mode = self.service.modes.save({'name': '实际执行工厂', 'description': '', 'scope': ['head', 'worker'],
                    'desired': {key: 'running' if key in ('vector', 'chat', 'video') else 'stopped' for key in document['services']}}, catalog_revision=1)

    @staticmethod
    def write(path, content): path.write_text(content); path.chmod(0o600)

    def runner(self, command, **kwargs):
        node = 'head' if command[0] != 'ssh' else {'192.0.2.12': 'worker', '192.0.2.13': 'business'}[command[-2]]
        request = json.loads(kwargs['input']); self.calls.append((node, request['method']))
        self.assertEqual(request['method'], 'capabilities', '工厂就绪检查不应执行动作')
        if self.channel_error == 'timeout': raise subprocess.TimeoutExpired(command, kwargs['timeout'])
        if self.channel_error == 'io': raise OSError('测试能力通道不可用')
        caps = {'node_id': node, 'role': node, 'generation': 'owner-one', 'enabled': True, 'component_version': '0.5.0', 'component_digest': 'a'*64,
                'writer': {'prepared': True, 'owner': 'manager', 'generation': 'owner-one'}}
        caps.update(self.defects.get(node, {}))
        return subprocess.CompletedProcess(command, 0, json.dumps({'version': 1, 'id': request['id'], 'ok': True, 'result': caps}), '')

    def configure(self): self.runtime.configure_execution(self.service, self.root, home=self.home, runner=self.runner)

    def task(self, generation='owner-one', key=None):
        return self.service.tasks.submit('admin', key or generation, 'apply_mode', {'mode_id': self.mode['id'], 'revision': 1, 'control_generation': generation})

    def rpc(self, method, params):
        return self.service.handle({'version': 1, 'id': 'r', 'method': method, 'params': params}, Principal('uid:501', 'admin'))

    def test_disabled_or_absent_configuration_never_queries_control_nodes(self):
        self.control['enabled'] = False; self.write(self.root / 'control.json', json.dumps(self.control)); self.configure()
        self.assertFalse(self.service.execute_modes); self.assertEqual(self.calls, [])
        (self.root / 'control.json').unlink(); self.configure()
        self.assertFalse(self.service.execute_modes); self.assertEqual(self.calls, [])

    def test_every_node_must_be_owned_enabled_and_compatible(self):
        self.configure(); self.assertTrue(self.service.execute_modes)
        for defect in ({'enabled': False}, {'writer': {'prepared': True, 'owner': 'legacy', 'generation': 'owner-one'}},
                       {'component_version': '0.4.0'}, {'generation': 'old-owner'}, {'component_digest': None}):
            with self.subTest(defect=defect):
                self.defects = {'worker': defect}; self.configure()
                self.assertFalse(self.service.execute_modes); self.assertIsNone(self.service.control_generation)

    def test_runtime_control_0_6_keeps_existing_mode_handshake_compatible(self):
        self.defects = {node: {'component_version': '0.6.0'} for node in ('head', 'worker', 'business')}
        self.configure(); self.assertTrue(self.service.execute_modes)

    def test_gpu_control_0_7_keeps_existing_mode_handshake_compatible(self):
        self.defects = {node: {'component_version': '0.7.0'} for node in ('head', 'worker', 'business')}
        self.configure(); self.assertTrue(self.service.execute_modes)
        self.defects['worker']['writer']={'prepared':True,'owner':'legacy','generation':'owner-one'}
        self.configure();self.assertFalse(self.service.execute_modes)

    def test_gpu_runtime_fix_preserves_existing_mode_handshake_and_writer_guard(self):
        self.defects={node:{'component_version':'0.8.0'} for node in ('head','worker','business')}
        self.configure();self.assertTrue(self.service.execute_modes)
        self.defects['worker']['writer']={'prepared':True,'owner':'legacy','generation':'owner-one'}
        self.configure();self.assertFalse(self.service.execute_modes)

    def test_download_release_preserves_mode_handshake_and_writer_guard(self):
        self.defects={node:{'component_version':'0.9.0'} for node in ('head','worker','business')}
        self.configure();self.assertTrue(self.service.execute_modes)
        self.defects['worker']['writer']={'prepared':True,'owner':'legacy','generation':'owner-one'}
        self.configure();self.assertFalse(self.service.execute_modes)

    def test_each_task_has_fresh_adapter_bound_to_generation_cancellation_and_progress(self):
        self.configure(); self.assertTrue(self.service.execute_modes)
        task = self.task(); adapter = self.service.mode_adapter_factory(task['id'])
        self.assertEqual(adapter.client.task_id, task['id']); self.assertEqual(adapter.registry['revision'], 1)
        other = self.task(key='second'); self.assertIsNot(adapter, self.service.mode_adapter_factory(other['id']))
        self.assertFalse(adapter.cancelled())
        self.service.tasks.claim(task['id'], ['entry:managed']); self.service.tasks.transition(task['id'], 'waiting_drain', '等待')
        adapter.report('等待业务工作流结束')
        self.assertEqual(self.service.tasks.events(task['id'])[-1]['message'], '等待业务工作流结束')
        self.service.tasks.request_cancel(task['id']); self.assertTrue(adapter.cancelled())

    def test_old_queued_generation_and_changed_local_configuration_never_query_new_nodes(self):
        self.configure(); task = self.task('old-owner'); count = len(self.calls)
        with self.assertRaises(ValueError): self.service.mode_adapter_factory(task['id'])
        self.assertEqual(len(self.calls), count)
        self.control['enabled'] = False; self.write(self.root / 'control.json', json.dumps(self.control))
        self.assertFalse(self.service.execute_modes)
        with self.assertRaises(ValueError): self.service.mode_adapter_factory(task['id'])
        self.assertEqual(len(self.calls), count)

    def test_rpc_preview_and_submission_pin_generation_and_reject_unconfirmed_payload(self):
        self.configure(); preview = self.rpc('modes.preflight', {'mode_id': self.mode['id'], 'revision': 1})['result']
        self.assertEqual(preview['control_generation'], 'owner-one'); self.assertEqual(preview['mode_id'], self.mode['id']); self.assertEqual(preview['mode_revision'], 1)
        for generation in (None, 'old-owner'):
            payload = {'mode_id': self.mode['id'], 'revision': 1}
            if generation is not None: payload['control_generation'] = generation
            response = self.rpc('tasks.submit', {'key': 'wrong', 'action': 'apply_mode', 'payload': payload})
            self.assertFalse(response['ok'])
        payload = {'mode_id': self.mode['id'], 'revision': 1, 'control_generation': 'owner-one'}
        response = self.rpc('tasks.submit', {'key': 'approved', 'action': 'apply_mode', 'payload': payload})
        self.assertTrue(response['ok'], response); self.assertEqual(response['result']['payload'], payload)

    def test_readonly_service_remains_disabled_even_with_valid_control_configuration(self):
        self.service.read_only = True; self.configure()
        self.assertFalse(self.service.execute_modes); self.assertEqual(self.calls, [])

    def test_same_submission_returns_original_task_after_node_or_control_state_changes(self):
        self.configure(); payload = {'mode_id': self.mode['id'], 'revision': 1, 'control_generation': 'owner-one'}
        request = {'key': 'lost-ack', 'action': 'apply_mode', 'payload': payload}
        first = self.rpc('tasks.submit', request)['result']
        self.reader.values['worker']['online'] = False
        again = self.rpc('tasks.submit', request)
        self.assertTrue(again['ok'], again); self.assertEqual(again['result']['id'], first['id'])
        self.control['enabled'] = False; self.write(self.root / 'control.json', json.dumps(self.control))
        self.assertEqual(self.rpc('tasks.submit', request)['result']['id'], first['id'])
        self.assertFalse(self.rpc('tasks.submit', dict(request, key='new-request'))['ok'])
        self.assertFalse(self.rpc('tasks.submit', dict(request, payload=dict(payload, control_generation='different')))['ok'])
        self.assertEqual(len(self.service.tasks.list()), 1)

    def test_capability_channel_failure_ends_queued_task_without_repeated_attempts(self):
        self.configure(); server = ControllerServer(self.root, self.service)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        try:
            for failure in ('timeout', 'io'):
                self.channel_error = failure; self.calls = []
                task = self.task(key=failure); deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    current = self.service.tasks.get(task['id'])
                    if current['status'] == 'failed': break
                    time.sleep(.02)
                self.assertEqual(current['status'], 'failed', self.service.tasks.events(task['id']))
                self.assertIn('配置', self.service.tasks.events(task['id'])[-1]['message'])
                self.assertLessEqual(len(self.calls), 3)
        finally:
            server.shutdown(); thread.join(timeout=3)
