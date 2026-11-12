"""独立固定控制入口：默认关闭、前置身份、幂等记录和回执不明保护。"""
import hashlib
import json
import subprocess
import sqlite3
import tempfile
import threading
import unittest
from contextlib import contextmanager
from unittest.mock import patch
from pathlib import Path
from agents.control_rpc import ControlNode
from core.database import canonical
from core.database import Database
from writer_fixture import prepare_writer


class ControlNodeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name); legacy = self.root / 'legacy'; legacy.mkdir()
        names = ('remote_agent.py', 'resources.py', 'production_routes.py', 'power_control.py')
        for name in names: (legacy / name).write_text('# 固定既有组件\n')
        (legacy / 'manifest.json').write_text('{}')
        self.policy = {'version': 1, 'node_id': 'head', 'role': 'head', 'legacy_root': str(legacy),
                       'files': {name: hashlib.sha256((legacy / name).read_bytes()).hexdigest() for name in names},
                       'manifest_sha256': hashlib.sha256((legacy / 'manifest.json').read_bytes()).hexdigest(),
                       'generation': 'owner-one', 'enabled': False}
        self.state = {'boot_id': 'boot-one', 'blocked': True}; self.calls = []; self.bad_output = False
        self.node = ControlNode(self.policy, self.root / 'state', runner=self.runner, state_reader=lambda: dict(self.state))

    def runner(self, command, **kwargs):
        self.calls.append((command, kwargs))
        value = 'bad json' if self.bad_output else json.dumps({'ok': True, 'unexpected_secret': 'must-not-return'})
        return subprocess.CompletedProcess(command, 0, value, '')

    def params(self):
        return {'node_id': 'head', 'generation': 'owner-one', 'task_id': 'task-one', 'action_id': 'action-one',
                'operation': 'stop', 'target': 'qwen', 'expected_boot': 'boot-one', 'require_blocked': True}

    def call(self, method='action', params=None):
        return self.node.handle({'version': 1, 'id': 'request-one', 'method': method, 'params': self.params() if params is None else params})

    def enable(self):
        self.policy['enabled'] = True
        prepare_writer(self.policy, self.root / 'state')
        self.node = ControlNode(self.policy, self.root / 'state', runner=self.runner, state_reader=lambda: dict(self.state))

    def test_enabled_policy_without_writer_handoff_does_not_run_a_command(self):
        self.policy['enabled'] = True
        self.node = ControlNode(self.policy, self.root / 'state', runner=self.runner, state_reader=lambda: dict(self.state))
        self.assertFalse(self.call()['ok'])
        self.assertEqual(self.calls, [])

    def test_current_writer_and_prepared_wrapper_are_required_even_when_enabled(self):
        self.enable(); path = self.root / 'state/writer.json'; owner = json.loads(path.read_text())
        for change in ({'owner': 'legacy'}, {'owner': 'handoff'}, {'generation': 'old-owner'}):
            path.write_text(json.dumps(dict(owner, **change)))
            self.assertFalse(self.call()['ok'])
        self.assertEqual(self.calls, [])
        path.write_text(json.dumps(owner)); self.assertTrue(self.call()['ok'])
        self.assertEqual(self.calls[0][1]['env']['SPARK_MANAGER_GENERATION'], 'owner-one')

    def test_default_closed_capabilities_and_action_rejection(self):
        caps = self.call('capabilities', {})['result']
        self.assertFalse(caps['enabled']); self.assertEqual(caps['node_id'], 'head')
        self.assertFalse(self.call()['ok']); self.assertEqual(self.calls, [])

    def test_role_generation_arbitrary_commands_and_protected_target_are_rejected(self):
        self.enable()
        for changed in ({'generation': 'old-owner'}, {'node_id': 'worker'}, {'operation': 'shell', 'target': 'touch forbidden'}, {'target': 'embedding'}):
            self.assertFalse(self.call(params=dict(self.params(), **changed))['ok'])
        self.assertEqual(self.calls, [])

    def test_boot_and_closed_entry_are_checked_before_command(self):
        self.enable()
        self.state['boot_id'] = 'new-boot'
        self.assertFalse(self.call()['ok']); self.assertEqual(self.calls, [])
        self.state.update(boot_id='boot-one', blocked=False)
        self.assertFalse(self.call()['ok']); self.assertEqual(self.calls, [])

    def test_exact_retry_replays_receipt_but_changed_action_id_payload_conflicts(self):
        self.enable(); first = self.call(); self.assertTrue(first['ok'], first)
        self.assertTrue(self.call()['ok']); self.assertEqual(len(self.calls), 1)
        self.assertFalse(self.call(params=dict(self.params(), target='deepseek'))['ok'])
        self.assertEqual(len(self.calls), 1)
        self.assertNotIn('must-not-return', str(first))
        command, kwargs = self.calls[0]
        self.assertEqual(command[-2:], ['stop', 'qwen']); self.assertNotIn('shell', kwargs)

    def test_unsettled_isolation_blocks_new_load_but_allows_closing_and_old_receipts(self):
        from agents.runtime_sandbox import SCHEMA as RUNTIME_SCHEMA
        self.enable();original=self.call();self.assertTrue(original['ok'])
        folder=self.root/'state/runtime';folder.mkdir(mode=0o700)
        store=Database(folder/'runtime.sqlite',RUNTIME_SCHEMA)
        with store.connect(write=True) as db:db.execute('INSERT INTO runtime_probes VALUES (?,?,NULL,NULL,NULL)',('b'*32,'{}'))
        count=len(self.calls);self.assertEqual(self.call(),original);self.assertEqual(len(self.calls),count)
        for operation,target in (('start','qwen'),('open','all'),('route','head'),('probe','qwen')):
            with self.subTest(operation=operation):
                response=self.call(params=dict(self.params(),action_id='new-'+operation,operation=operation,target=target))
                self.assertFalse(response['ok']);self.assertEqual(response['error']['code'],'control_rejected')
        self.assertEqual(len(self.calls),count)
        for operation,target in (('block','all'),('stop','qwen')):
            self.assertTrue(self.call(params=dict(self.params(),action_id='safe-'+operation,operation=operation,target=target))['ok'])

    def test_unconfirmed_response_is_persisted_and_never_retried_as_new_action(self):
        self.enable(); self.bad_output = True
        self.assertFalse(self.call()['ok']); self.bad_output = False
        self.assertFalse(self.call()['ok']); self.assertEqual(len(self.calls), 1)
        result = self.call('receipt', {key: self.params()[key] for key in ('node_id', 'generation', 'task_id', 'action_id')})['result']
        self.assertEqual(result['status'], 'unconfirmed')

    def test_incomplete_persisted_action_requires_attention_without_reexecution(self):
        self.enable(); store = self.node.journal()
        with store.connect(write=True) as db:
            db.execute('INSERT INTO node_actions VALUES (?,?,?,?)', ('action-one', canonical(self.params()), 'running', None))
        result = self.call()
        self.assertFalse(result['ok']); self.assertEqual(result['error']['code'], 'needs_attention'); self.assertEqual(self.calls, [])

    def test_source_or_manifest_drift_blocks_action(self):
        self.enable()
        (Path(self.policy['legacy_root']) / 'manifest.json').write_text('{"changed":true}')
        self.assertFalse(self.call()['ok']); self.assertEqual(self.calls, [])

    def test_open_always_requires_boot_even_without_closed_entry_requirement(self):
        self.enable(); self.state['blocked'] = False
        self.assertFalse(self.call(params=dict(self.params(), operation='open', expected_boot=None, require_blocked=False))['ok'])
        self.assertTrue(self.call(params=dict(self.params(), operation='open', expected_boot='boot-one', require_blocked=False))['ok'])

    def test_source_drift_during_precondition_check_never_runs_changed_code(self):
        self.enable()
        def drift():
            (Path(self.policy['legacy_root']) / 'manifest.json').write_text('{"changed":true}')
            return dict(self.state)
        self.node.state_reader = drift
        self.assertFalse(self.call()['ok']); self.assertEqual(self.calls, [])

    def test_receipt_cannot_cross_control_generation(self):
        self.enable(); self.assertTrue(self.call()['ok'])
        self.policy['generation'] = 'owner-two'
        self.node = ControlNode(self.policy, self.root / 'state', runner=self.runner, state_reader=lambda: dict(self.state))
        params = {key: self.params()[key] for key in ('node_id', 'generation', 'task_id', 'action_id')}; params['generation'] = 'owner-two'
        self.assertFalse(self.call('receipt', params)['ok'])

    def test_concurrent_action_is_rejected_and_running_receipt_remains_readable(self):
        self.enable(); entered = threading.Event(); release = threading.Event(); responses = []
        def blocking(command, **kwargs):
            entered.set(); release.wait(timeout=3)
            return self.runner(command, **kwargs)
        self.node.runner = blocking
        thread = threading.Thread(target=lambda: responses.append(self.call())); thread.start()
        try:
            self.assertTrue(entered.wait(timeout=2))
            self.assertFalse(self.call(params=dict(self.params(), action_id='second-action'))['ok'])
            receipt = self.call('receipt', {key: self.params()[key] for key in ('node_id', 'generation', 'task_id', 'action_id')})
            self.assertEqual(receipt['result']['status'], 'running')
        finally:
            release.set(); thread.join(timeout=3)
        self.assertTrue(responses[0]['ok']); self.assertEqual(len(self.calls), 1)

    def test_post_open_boot_change_attempts_to_close_entry_and_preserves_uncertainty(self):
        self.enable(); reads = [0]
        def changed_boot():
            reads[0] += 1
            return {'boot_id': 'boot-one' if reads[0] == 1 else 'new-boot', 'blocked': self.state['blocked']}
        def gate_action(command, **kwargs):
            operation = command[-2] if command[-1] in ('qwen', 'all') else command[-1]
            self.state['blocked'] = operation == 'block'
            return self.runner(command, **kwargs)
        self.node.state_reader = changed_boot; self.node.runner = gate_action
        result = self.call(params=dict(self.params(), operation='open', require_blocked=False))
        self.assertFalse(result['ok']); self.assertTrue(result['entry_close_confirmed']); self.assertTrue(self.state['blocked'])

    def test_real_legacy_route_ack_is_confirmed_by_status_readback(self):
        self.enable(); self.state['route'] = {'mode': 'head', 'verified': True}
        def route_action(command, **kwargs):
            self.calls.append((command, kwargs)); target = command[-1]
            self.state['route'] = {'mode': target, 'verified': True}
            return subprocess.CompletedProcess(command, 0, json.dumps({'ok': True, 'mode': target, 'old_connections_drained': True}), '')
        self.node.runner = route_action
        result = self.call(params=dict(self.params(), operation='route', target='production'))
        self.assertTrue(result['ok'], result)
        self.assertTrue(result['result']['verified']); self.assertEqual(len(self.calls), 1)

    def test_malformed_state_after_open_is_closed_with_default_legacy_reader(self):
        self.enable(); gates = {'qwen': 'blocked', 'deepseek': 'blocked'}; reads = [0]
        def legacy(command, **kwargs):
            self.calls.append((command, kwargs)); operation = command[-2] if command[-1] in ('qwen', 'all') else command[-1]
            if operation == 'status':
                reads[0] += 1
                value = {'resources': None if reads[0] == 2 else {'boot_id': 'boot-one'}, 'gates': dict(gates)}
            else:
                for key in gates if command[-1] == 'all' else [command[-1]]: gates[key] = 'open' if operation == 'open' else 'blocked'
                value = {'ok': True}
            return subprocess.CompletedProcess(command, 0, json.dumps(value), '')
        self.node = ControlNode(self.policy, self.root / 'state', runner=legacy)
        result = self.call(params=dict(self.params(), operation='open', require_blocked=False))
        self.assertFalse(result['ok']); self.assertEqual(gates['qwen'], 'blocked')
        self.assertTrue(result['entry_close_confirmed'])

    def test_open_receipt_save_failure_closes_entry_and_keeps_unknown_journal(self):
        self.enable(); original = Database.connect; writes = [0]
        @contextmanager
        def failing_store(store, write=False):
            if write:
                writes[0] += 1
                if writes[0] == 2: raise sqlite3.OperationalError('注入回执落盘失败')
            with original(store, write=write) as db: yield db
        def gate_action(command, **kwargs):
            self.state['blocked'] = command[-2] == 'block'
            return self.runner(command, **kwargs)
        self.node.runner = gate_action
        with patch.object(Database, 'connect', failing_store):
            result = self.call(params=dict(self.params(), operation='open', require_blocked=False))
        self.assertFalse(result['ok']); self.assertTrue(self.state['blocked']); self.assertTrue(result['entry_close_confirmed'])
        retry = self.call(params=dict(self.params(), operation='open', require_blocked=False))
        self.assertEqual(retry['error']['code'], 'needs_attention')
        self.assertEqual(len(self.calls), 2)

    def test_business_legacy_state_and_provider_shapes_are_normalised_without_private_fields(self):
        legacy = Path(self.policy['legacy_root']); path = legacy / 'dify_agent.py'; path.write_text('# 固定业务入口\n')
        self.policy.update(node_id='business', role='business', enabled=True, files={'dify_agent.py': hashlib.sha256(path.read_bytes()).hexdigest()})
        prepare_writer(self.policy, self.root / 'state')
        def business(command, **kwargs):
            self.calls.append((command, kwargs)); operation = command[-1]
            if operation == 'open': self.state['blocked'] = False
            elif operation == 'block': self.state['blocked'] = True
            value = {'passed': True, 'private_token': 'must-not-return'} if operation.startswith('probe-') else dict(self.state, db_running=0, active_workflows=0)
            return subprocess.CompletedProcess(command, 0, json.dumps(value), '')
        self.node = ControlNode(self.policy, self.root / 'state', runner=business)
        params = dict(self.params(), node_id='business', operation='probe-qwen', target='')
        result = self.call(params=params)
        self.assertTrue(result['ok'], result); self.assertEqual(result['result'], {'passed': True})
        result = self.call(params=dict(params, action_id='open-business', operation='open', require_blocked=False))
        self.assertTrue(result['ok'], result); self.assertFalse(self.state['blocked']); self.assertNotIn('must-not-return', str(result))

    def test_worker_uses_video_protection_and_cannot_probe_distributed_rank(self):
        self.policy.update(node_id='worker', role='worker', enabled=True)
        prepare_writer(self.policy, self.root / 'state')
        def worker(command, **kwargs):
            self.calls.append((command, kwargs))
            value = {'resources': {'boot_id': 'boot-one'}, 'video': {'blocked': self.state['blocked']}} if command[-1] == 'status' else {'ok': True}
            return subprocess.CompletedProcess(command, 0, json.dumps(value), '')
        self.node = ControlNode(self.policy, self.root / 'state', runner=worker)
        params = dict(self.params(), node_id='worker', target='embedding')
        result = self.call(params=params); self.assertTrue(result['ok'], result)
        before = len(self.calls)
        self.assertFalse(self.call(params=dict(params, action_id='bad-probe', operation='probe', target='deepseek'))['ok'])
        self.assertEqual(len(self.calls), before)
