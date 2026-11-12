"""既有三节点环境的通用模式适配，不按模式名称分支。"""
import copy
import tempfile
import threading
import time
import unittest
from pathlib import Path
from controller.legacy import LegacyModeAdapter
from controller.executor import ModeExecutor
from controller.store import TaskStore
from controller.errors import UnconfirmedNodeAction
from core.modes import ModeStore, plan_mode


def registry():
    def service(node, driver, members, memory, dependencies=None, protected=False):
        return {'label': driver, 'node': node, 'driver': driver, 'members': members, 'allocations': memory,
                'depends_on': dependencies or [], 'protected': protected, 'claims': {}, 'actions': [] if protected else ['start', 'stop']}
    return {'version': 1, 'revision': 1,
            'nodes': {n: {'label': n, 'role': 'guard' if n == 'business' else 'spark', 'reserved_memory_gib': 4} for n in ('head', 'worker', 'business')},
            'services': {
                'vector': service('head', 'observe', {'head': 'protected.embedding'}, {'head': {'gib': 12}}, protected=True),
                'chat': service('head', 'legacy_engine', {'head': 'qwen'}, {'head': {'gib': 65}}),
                'embedding': service('worker', 'legacy_engine', {'worker': 'embedding'}, {'worker': {'gib': 12}}),
                'replica': service('worker', 'legacy_engine', {'worker': 'qwen'}, {'worker': {'gib': 65}}, ['embedding']),
                'pair': service('head', 'legacy_engine', {'head': 'deepseek', 'worker': 'container.spark-deepseek-v4-flash'}, {'head': {'gib': 90}, 'worker': {'gib': 90}}),
                'video': service('worker', 'legacy_video', {'worker': 'video'}, {'worker': {'exclusive': True}}),
                'route': service('head', 'legacy_route', {'head': 'route'}, {'head': {'gib': 0}}, ['chat', 'replica'])}}


class Reader:
    def __init__(self):
        def engine(running): return {'state': 'running' if running else 'stopped', 'ready': running, 'num_requests_running': 0, 'num_requests_waiting': 0}
        self.values = {
            'head': {'online': True, 'resources': {'boot_id': 'head-boot'}, 'memory': {'total': 120 * 1024 ** 3},
                     'services': {'qwen': engine(True), 'deepseek': engine(False), 'protected.embedding': engine(True), 'route': {'state': 'stopped', 'ready': True}},
                     'guard': {'gates': {'qwen': 'open', 'deepseek': 'blocked'}, 'route': {'mode': 'head', 'verified': True}}},
            'worker': {'online': True, 'resources': {'boot_id': 'worker-boot'}, 'memory': {'total': 120 * 1024 ** 3},
                       'services': {'qwen': engine(False), 'embedding': engine(False), 'container.spark-deepseek-v4-flash': engine(False), 'video': dict(engine(True), running=0, waiting=0)},
                       'guard': {'video': {'blocked': False}}},
            'business': {'online': True, 'services': {}, 'guard': {'boot_id': 'business-boot', 'blocked': False, 'active_workflows': 0, 'db_running': 0}}}
        self.hook = lambda: None
    def collect(self, nodes):
        self.hook()
        return {n: dict(copy.deepcopy(self.values[n]), observed_at=time.time()) for n in nodes}


class Client:
    def __init__(self, reader): self.reader = reader; self.calls = []; self.preconditions = []; self.fail = None; self.start_barrier = None
    def call(self, node, operation, target='', **preconditions):
        self.calls.append((node, operation, target))
        self.preconditions.append((node, operation, target, preconditions))
        if self.fail == (node, operation, target): self.fail = None; raise RuntimeError('注入固定操作失败')
        sample = self.reader.values[node]
        if preconditions:
            boot = sample.get('resources', {}).get('boot_id') or sample['guard'].get('boot_id')
            if boot != preconditions.get('expected_boot'): raise ValueError('远端启动身份变化')
            if preconditions.get('require_blocked'):
                blocked = all(v == 'blocked' for v in sample['guard']['gates'].values()) if node == 'head' else (sample['guard']['video']['blocked'] if node == 'worker' else sample['guard']['blocked'])
                if blocked is not True: raise ValueError('远端入口保护未通过')
        if operation in ('block', 'open'):
            blocked = operation == 'block'
            if node == 'head':
                if blocked:
                    assert self.reader.values['business']['guard']['active_workflows'] == 0
                    assert self.reader.values['business']['guard']['db_running'] == 0
                for key in sample['guard']['gates'] if target == 'all' else [target]: sample['guard']['gates'][key] = 'blocked' if blocked else 'open'
            elif node == 'worker': sample['guard']['video']['blocked'] = blocked
            else: sample['guard']['blocked'] = blocked
        elif operation in ('start', 'stop'):
            if self.start_barrier is not None and target == 'deepseek' and operation == 'start': self.start_barrier.wait(timeout=3)
            binding = 'container.spark-deepseek-v4-flash' if node == 'worker' and target == 'deepseek' else target
            value = sample['services'][binding]; value['state'] = 'running' if operation == 'start' else 'stopped'; value['ready'] = operation == 'start'
        elif operation == 'route':
            sample['services']['route'] = {'state': 'running' if target == 'production' else 'stopped', 'ready': True}
            sample['guard']['route'] = {'mode': target, 'verified': True}
            return {'ok': True, 'verified': True, 'mode': target}
        elif operation.startswith('probe-'):
            assert self.reader.values['business']['guard']['blocked'] is True
            engine = operation.removeprefix('probe-')
            assert self.reader.values['head']['guard']['gates'][engine] == 'open'
            return {'passed': True}
        return {'ok': True}


class LegacyTests(unittest.TestCase):
    def setUp(self):
        self.reader = Reader(); self.client = Client(self.reader); self.now = 0
        self.reg = registry(); self.roles = {'head': 'head', 'worker': 'worker', 'business': 'business'}
        self.adapter = LegacyModeAdapter(self.reg, self.reader, self.client, self.roles, sleep=self.sleep, clock=lambda: self.now, poll_interval=.01, drain_timeout=1, load_timeout=1)
    def sleep(self, duration): self.now += duration
    def document(self, running):
        return {'name': '名字不参与编排', 'description': '', 'scope': ['head', 'worker'], 'catalog_revision': 1,
                'desired': {key: 'running' if key in running else 'stopped' for key in self.reg['services']}}
    def plan(self): return plan_mode(self.document(['vector', 'chat', 'video']), self.adapter.snapshot())

    def test_four_modes_use_same_executor_and_preserve_protected_vector(self):
        for running in (['vector', 'chat', 'video'], ['vector', 'chat', 'replica', 'embedding', 'route'], ['vector', 'pair'], ['vector', 'chat']):
            with self.subTest(running=running):
                self.setUp()
                with tempfile.TemporaryDirectory() as directory:
                    path = Path(directory) / 'state.sqlite'; modes = ModeStore(path); tasks = TaskStore(path)
                    document = self.document(running); document.pop('catalog_revision')
                    mode = modes.save(document, catalog_revision=1)
                    task = tasks.submit('admin', 'apply', 'apply_mode', {'mode_id': mode['id'], 'revision': 1})
                    result = ModeExecutor(tasks, modes, self.adapter).run(task['id'])
                    self.assertEqual(result['status'], 'succeeded', tasks.events(task['id']))
                    self.assertTrue(self.adapter.verify(mode['desired']))
                    self.assertEqual(self.reader.values['head']['services']['protected.embedding']['state'], 'running')

    def test_dependency_ready_probe_finishes_before_replica_start(self):
        plan = plan_mode(self.document(['vector', 'chat', 'replica', 'embedding', 'route']), self.adapter.snapshot())
        self.adapter.drain(plan)
        for step in plan['steps']: self.adapter.apply(step)
        self.assertLess(self.client.calls.index(('worker', 'probe', 'embedding')), self.client.calls.index(('worker', 'start', 'qwen')))
        self.assertLess(self.client.calls.index(('worker', 'probe', 'qwen')), self.client.calls.index(('head', 'route', 'production')))

    def test_distributed_start_is_concurrent_but_stop_is_head_first(self):
        plan = plan_mode(self.document(['vector', 'pair']), self.adapter.snapshot()); self.adapter.drain(plan)
        self.client.start_barrier = threading.Barrier(2)
        self.adapter.apply({'service': 'pair', 'node': 'head', 'action': 'start'})
        self.assertIn(('head', 'probe', 'deepseek'), self.client.calls)
        self.adapter.apply({'service': 'pair', 'node': 'head', 'action': 'stop'})
        self.assertLess(self.client.calls.index(('head', 'stop', 'deepseek')), self.client.calls.index(('worker', 'stop', 'deepseek')))

    def test_head_stop_failure_never_stops_distributed_worker(self):
        self.adapter.drain(self.plan()); self.client.fail = ('head', 'stop', 'deepseek')
        with self.assertRaises(RuntimeError): self.adapter.apply({'service': 'pair', 'node': 'head', 'action': 'stop'})
        self.assertNotIn(('worker', 'stop', 'deepseek'), self.client.calls)

    def test_unknown_queue_and_business_boot_change_stop_before_model_actions(self):
        for defect in ('queue', 'boot'):
            self.setUp(); plan = self.plan()
            if defect == 'queue': self.reader.values['head']['services']['qwen']['num_requests_running'] = None
            else:
                def changed_boot():
                    if self.reader.values['business']['guard']['blocked']: self.reader.values['business']['guard']['boot_id'] = 'restarted'
                self.reader.hook = changed_boot
            with self.assertRaises(ValueError): self.adapter.drain(plan)
            self.assertTrue(self.reader.values['business']['guard']['blocked'])
            self.assertFalse(any(operation in ('start', 'stop', 'route') for _, operation, _ in self.client.calls))

    def test_original_entry_flags_are_restored_on_same_boot_only(self):
        plan = self.plan(); before = self.adapter.snapshot()['entries']; self.adapter.drain(plan)
        self.adapter.restore_entries(before)
        self.assertFalse(self.reader.values['business']['guard']['blocked'])
        self.assertEqual(self.reader.values['head']['guard']['gates'], before['head']['gates'])
        self.reader.values['worker']['resources']['boot_id'] = 'new-boot'
        with self.assertRaises(ValueError): self.adapter.restore_entries(before)

    def test_stopping_every_llm_keeps_business_closed_without_restoring_archived_apps(self):
        plan = plan_mode(self.document(['vector', 'video']), self.adapter.snapshot()); self.adapter.drain(plan)
        for step in plan['steps']: self.adapter.apply(step)
        self.adapter.open_entries(plan['desired'])
        self.assertTrue(self.reader.values['business']['guard']['blocked'])
        self.assertFalse(any(operation.startswith('probe-') for _, operation, _ in self.client.calls))

    def test_cancel_is_checked_during_wait_but_recovery_drain_can_finish(self):
        plan = self.plan(); self.adapter.cancelled = lambda: self.reader.values['business']['guard']['blocked']
        with self.assertRaises(ValueError): self.adapter.drain(plan)
        self.adapter.drain_for_recovery(plan)

    def test_undeclared_or_protected_actions_never_reach_node_client(self):
        for service in ('missing', 'vector'):
            with self.assertRaises(ValueError): self.adapter.apply({'service': service, 'node': 'head', 'action': 'stop'})
        self.assertEqual(self.client.calls, [])

    def test_protection_ack_without_effect_is_not_a_valid_drain(self):
        plan = self.plan(); call = self.client.call
        def no_effect(node, operation, target='', **kwargs):
            if node == 'head' and operation == 'block': return {'ok': True}
            return call(node, operation, target, **kwargs)
        self.client.call = no_effect
        with self.assertRaises(ValueError): self.adapter.drain(plan)
        self.assertFalse(self.adapter.drained)

    def test_reboot_or_reopened_gate_after_drain_stops_before_write(self):
        for defect in ('boot', 'gate', 'queue'):
            with self.subTest(defect=defect):
                self.setUp(); self.adapter.drain(self.plan())
                if defect == 'boot': self.reader.values['head']['resources']['boot_id'] = 'rebooted'
                elif defect == 'gate': self.reader.values['head']['guard']['gates']['qwen'] = 'open'
                else: self.reader.values['head']['services']['qwen']['num_requests_running'] = 1
                with self.assertRaises(ValueError): self.adapter.apply({'service': 'chat', 'node': 'head', 'action': 'stop'})
                self.assertNotIn(('head', 'stop', 'qwen'), self.client.calls)

    def test_failed_provider_probe_never_restores_open_business(self):
        before = self.adapter.snapshot()['entries']; self.adapter.drain(self.plan()); call = self.client.call
        def failed_probe(node, operation, target='', **kwargs):
            if operation.startswith('probe-'): return {'passed': False}
            return call(node, operation, target, **kwargs)
        self.client.call = failed_probe
        with self.assertRaises(ValueError): self.adapter.restore_entries(before)
        self.assertTrue(self.reader.values['business']['guard']['blocked'])

    def test_model_action_carries_remote_boot_and_entry_preconditions(self):
        self.adapter.drain(self.plan())
        self.adapter.apply({'service': 'chat', 'node': 'head', 'action': 'stop'})
        entry = next(value for value in self.client.preconditions if value[:3] == ('head', 'stop', 'qwen'))
        self.assertEqual(entry[3], {'expected_boot': 'head-boot', 'require_blocked': True})

    def test_entry_open_rejects_reboot_between_sampling_and_remote_action(self):
        for node in ('head', 'business'):
            with self.subTest(node=node):
                self.setUp(); before = self.adapter.snapshot()['entries']; self.adapter.drain(self.plan()); call = self.client.call
                def reboot_before_open(target_node, operation, target='', **kwargs):
                    if target_node == node and operation == 'open':
                        if node == 'head': self.reader.values[node]['resources']['boot_id'] = 'raced-boot'
                        else: self.reader.values[node]['guard']['boot_id'] = 'raced-boot'
                    return call(target_node, operation, target, **kwargs)
                self.client.call = reboot_before_open
                with self.assertRaises(ValueError): self.adapter.restore_entries(before)
                if node == 'head': self.assertEqual(self.reader.values[node]['guard']['gates']['qwen'], 'blocked')
                else: self.assertTrue(self.reader.values[node]['guard']['blocked'])

    def test_unconfirmed_node_action_is_not_wrapped_into_retryable_recovery(self):
        for phase in ('drain', 'group-start'):
            with self.subTest(phase=phase):
                self.setUp(); call = self.client.call
                def uncertain(node, operation, target='', **kwargs):
                    if (phase == 'drain' and node == 'worker' and operation == 'block') or (phase == 'group-start' and node == 'head' and operation == 'start' and target == 'deepseek'):
                        self.client.calls.append((node, operation, target))
                        raise UnconfirmedNodeAction('节点动作仍未确认')
                    return call(node, operation, target, **kwargs)
                self.client.call = uncertain
                with tempfile.TemporaryDirectory() as directory:
                    path = Path(directory) / 'state.sqlite'; tasks = TaskStore(path); modes = ModeStore(path)
                    document = self.document(['vector', 'pair'] if phase == 'group-start' else ['vector', 'chat']); document.pop('catalog_revision')
                    item = modes.save(document, catalog_revision=1)
                    task = tasks.submit('admin', 'unknown', 'apply_mode', {'mode_id': item['id'], 'revision': 1})
                    result = ModeExecutor(tasks, modes, self.adapter).run(task['id'])
                    self.assertEqual(result['status'], 'needs_attention', tasks.events(task['id']))
                    if phase == 'drain': self.assertEqual(self.client.calls, [('worker', 'block', 'all')])
                    else:
                        first = next(i for i, value in enumerate(self.client.calls) if value[1:] == ('start', 'deepseek'))
                        self.assertTrue(all(value[1:] == ('start', 'deepseek') for value in self.client.calls[first:]))
