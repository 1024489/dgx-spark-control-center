"""通用模式执行器的变更、排空、补偿与重复执行合约。"""
import copy
import tempfile
import unittest
from pathlib import Path
from core.modes import ModeStore
from controller.store import TaskStore
from controller.executor import ModeExecutor
from controller.errors import UnconfirmedNodeAction
from test_modes import catalog, mode


class Adapter:
    def __init__(self):
        self.catalog = catalog(); self.calls = []; self.busy = False; self.fail = None; self.reopened = False
        self.catalog['entries'] = {'business': {'blocked': False}}
        self.entry_restores = []; self.desired_opens = []
    def snapshot(self): return copy.deepcopy(self.catalog)
    def drain(self, plan):
        self.calls.append('drain')
        if self.busy: raise ValueError('任务未排空')
    def apply(self, step):
        self.calls.append(step['action'] + ':' + step['service'])
        if self.fail == step['action']: raise RuntimeError('注入执行失败')
        self.catalog['services'][step['service']]['state'] = 'running' if step['action'] == 'start' else 'stopped'
    def verify(self, desired): return all(self.catalog['services'][key]['state'] == state for key, state in desired.items())
    def reopen(self): self.calls.append('reopen'); self.reopened = True
    def open_entries(self, desired): self.desired_opens.append(desired); self.reopen()
    def restore_entries(self, entries): self.entry_restores.append(copy.deepcopy(entries)); self.reopen()
    def drain_for_recovery(self, plan): self.drain(plan)


class ExecutorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'control.sqlite'
        self.modes = ModeStore(self.path); self.tasks = TaskStore(self.path)
        self.mode = self.modes.save(mode()); self.adapter = Adapter()
        self.task = self.tasks.submit('admin', 'apply-1', 'apply_mode', {'mode_id': self.mode['id'], 'revision': 1})
        self.executor = ModeExecutor(self.tasks, self.modes, self.adapter)

    def test_apply_executes_plan_then_verifies_and_records_checkpoint(self):
        self.executor.run(self.task['id'])
        self.assertEqual(self.tasks.get(self.task['id'])['status'], 'succeeded')
        self.assertEqual(self.adapter.calls, ['drain', 'stop:chat2', 'reopen'])
        checkpoint = self.tasks.checkpoints(self.task['id'])['before_apply']
        self.assertEqual(checkpoint['original']['chat2'], 'running')
        self.assertEqual(checkpoint['mode_revision'], 1)

    def test_repeated_worker_call_never_executes_terminal_task(self):
        self.executor.run(self.task['id']); calls = self.adapter.calls[:]
        self.executor.run(self.task['id'])
        self.assertEqual(self.adapter.calls, calls)

    def test_drain_failure_does_not_stop_services_and_restores_ingress(self):
        self.adapter.busy = True; self.executor.run(self.task['id'])
        self.assertEqual(self.tasks.get(self.task['id'])['status'], 'failed')
        self.assertEqual(self.adapter.calls, ['drain', 'reopen'])
        self.assertEqual(self.adapter.catalog['services']['chat2']['state'], 'running')

    def test_execution_failure_restores_original_state(self):
        self.adapter.fail = 'stop'; self.executor.run(self.task['id'])
        self.assertEqual(self.tasks.get(self.task['id'])['status'], 'rolled_back')
        self.assertTrue(self.adapter.reopened)
        self.assertEqual(self.adapter.catalog['services']['chat2']['state'], 'running')

    def test_partial_failure_compensates_by_observed_state_not_ack(self):
        base_apply = self.adapter.apply
        def lost_ack(step):
            base_apply(step)
            if step['action'] == 'stop': raise RuntimeError('动作完成但回执丢失')
        self.adapter.apply = lost_ack
        self.executor.run(self.task['id'])
        self.assertEqual(self.tasks.get(self.task['id'])['status'], 'rolled_back')
        self.assertIn('start:chat2', self.adapter.calls)

    def test_bound_registry_revision_survives_rollback_and_lost_ack(self):
        for lost_ack in (False, True):
            with self.subTest(lost_ack=lost_ack):
                item = self.modes.save(mode(), catalog_revision=1)
                task = self.tasks.submit('admin', 'bound-' + str(lost_ack), 'apply_mode', {'mode_id': item['id'], 'revision': 1})
                adapter = Adapter(); adapter.catalog['registry_revision'] = 1
                apply = adapter.apply
                def fail_stop(step):
                    if lost_ack: apply(step)
                    if step['action'] == 'stop': raise RuntimeError('注入失败')
                    if not lost_ack: apply(step)
                adapter.apply = fail_stop
                ModeExecutor(self.tasks, self.modes, adapter).run(task['id'])
                self.assertEqual(self.tasks.get(task['id'])['status'], 'rolled_back')
                self.assertTrue(adapter.reopened)

    def test_unknown_actual_state_requires_attention(self):
        def lost_connection(step):
            self.adapter.catalog['services']['chat2']['state'] = 'unknown'
            raise RuntimeError('连接失联')
        self.adapter.apply = lost_connection
        self.executor.run(self.task['id'])
        self.assertEqual(self.tasks.get(self.task['id'])['status'], 'needs_attention')

    def test_new_revision_does_not_change_pinned_operation(self):
        changed = mode('后来版本'); changed['desired']['chat2'] = 'running'
        self.modes.save(changed, self.mode['id'], expected_revision=1)
        self.executor.run(self.task['id'])
        self.assertIn('stop:chat2', self.adapter.calls)

    def test_late_precheck_failure_cannot_end_another_worker(self):
        def competing_snapshot():
            self.tasks.claim(self.task['id'], ['entry:managed'])
            self.tasks.transition(self.task['id'], 'waiting_drain', '另一 worker 排空中')
            raise RuntimeError('迟到的采样失败')
        self.adapter.snapshot = competing_snapshot
        self.executor.run(self.task['id'])
        self.assertEqual(self.tasks.get(self.task['id'])['status'], 'waiting_drain')
        other = self.tasks.submit('admin', 'apply-2', 'apply_mode', {'mode_id': self.mode['id'], 'revision': 1})
        with self.assertRaises(ValueError): self.tasks.claim(other['id'], ['entry:managed'])

    def test_partial_reopen_failure_redrains_before_compensation(self):
        opened = [False]; unsafe = []; attempts = [0]
        apply = self.adapter.apply; drain = self.adapter.drain
        def checked_apply(step):
            if opened[0]: unsafe.append(step)
            apply(step)
        def checked_drain(plan):
            opened[0] = False; drain(plan)
        def partial_reopen():
            opened[0] = True; attempts[0] += 1
            if attempts[0] == 1: raise RuntimeError('一部分入口恢复失败')
        self.adapter.apply = checked_apply; self.adapter.drain = checked_drain; self.adapter.reopen = partial_reopen
        self.executor.run(self.task['id'])
        self.assertEqual(unsafe, [])
        self.assertEqual(self.tasks.get(self.task['id'])['status'], 'rolled_back')

    def test_cancel_during_drain_restores_ingress_before_releasing_lock(self):
        drain = self.adapter.drain
        def cancelling_drain(plan):
            drain(plan); self.tasks.request_cancel(self.task['id'])
            self.assertEqual(self.tasks.get(self.task['id'])['status'], 'waiting_drain')
        self.adapter.drain = cancelling_drain
        self.executor.run(self.task['id'])
        self.assertEqual(self.tasks.get(self.task['id'])['status'], 'cancelled')
        self.assertTrue(self.adapter.reopened)
        self.assertNotIn('stop:chat2', self.adapter.calls)

    def add_route(self):
        self.adapter.catalog['services']['route'] = {'node': 'n1', 'state': 'running', 'memory_gib': 0, 'depends_on': ['chat1']}
        document = mode(); document['desired']['route'] = 'running'
        self.mode = self.modes.save(document)
        self.task = self.tasks.submit('admin', 'with-route', 'apply_mode', {'mode_id': self.mode['id'], 'revision': 1})

    def test_success_opens_target_entries_and_checkpoint_keeps_original_flags(self):
        self.executor.run(self.task['id'])
        self.assertEqual(self.adapter.desired_opens, [self.mode['desired']])
        self.assertEqual(self.tasks.checkpoints(self.task['id'])['before_apply']['entries'], {'business': {'blocked': False}})

    def test_plan_is_rebuilt_after_drain_changes_route(self):
        self.add_route(); drain = self.adapter.drain
        def changing_drain(plan):
            drain(plan); self.adapter.catalog['services']['route']['state'] = 'stopped'
        self.adapter.drain = changing_drain
        self.executor.run(self.task['id'])
        self.assertEqual(self.tasks.get(self.task['id'])['status'], 'succeeded')
        self.assertIn('start:route', self.adapter.calls)
        self.assertIn('after_drain', self.tasks.checkpoints(self.task['id']))

    def test_cancel_restores_drain_route_change_and_original_entry_flags(self):
        self.add_route(); drain = self.adapter.drain
        def cancel_first_drain(plan):
            drain(plan)
            if self.adapter.calls.count('drain') == 1:
                self.adapter.catalog['services']['route']['state'] = 'stopped'
                self.adapter.catalog['entries']['business']['blocked'] = True
                self.tasks.request_cancel(self.task['id'])
        self.adapter.drain = cancel_first_drain
        self.executor.run(self.task['id'])
        self.assertEqual(self.tasks.get(self.task['id'])['status'], 'cancelled')
        self.assertEqual(self.adapter.catalog['services']['route']['state'], 'running')
        self.assertEqual(self.adapter.entry_restores, [{'business': {'blocked': False}}])

    def test_rollback_plan_is_rebuilt_after_second_drain(self):
        self.add_route(); drain = self.adapter.drain; verify = self.adapter.verify; checks = [0]
        def changing_second_drain(plan):
            drain(plan)
            if self.adapter.calls.count('drain') == 2: self.adapter.catalog['services']['route']['state'] = 'stopped'
        def fail_target_once(desired):
            checks[0] += 1
            return False if checks[0] == 1 else verify(desired)
        self.adapter.drain = changing_second_drain; self.adapter.verify = fail_target_once
        self.executor.run(self.task['id'])
        self.assertEqual(self.tasks.get(self.task['id'])['status'], 'rolled_back')
        self.assertEqual(self.adapter.catalog['services']['route']['state'], 'running')
        self.assertEqual(self.adapter.entry_restores, [{'business': {'blocked': False}}])

    def test_catalog_revision_change_during_drain_stops_before_unload(self):
        self.mode = self.modes.save(mode(), catalog_revision=1)
        self.task = self.tasks.submit('admin', 'catalog-drift', 'apply_mode', {'mode_id': self.mode['id'], 'revision': 1})
        self.adapter.catalog['registry_revision'] = 1; drain = self.adapter.drain
        def drift(plan):
            drain(plan); self.adapter.catalog['registry_revision'] = 2
        self.adapter.drain = drift
        self.executor.run(self.task['id'])
        self.assertEqual(self.tasks.get(self.task['id'])['status'], 'failed')
        self.assertNotIn('stop:chat2', self.adapter.calls)

    def test_cancel_entry_restore_failure_keeps_locks_and_requires_attention(self):
        drain = self.adapter.drain
        def cancel(plan): drain(plan); self.tasks.request_cancel(self.task['id'])
        def failed_restore(entries): raise RuntimeError('入口恢复失败')
        self.adapter.drain = cancel; self.adapter.restore_entries = failed_restore
        self.executor.run(self.task['id'])
        self.assertEqual(self.tasks.get(self.task['id'])['status'], 'needs_attention')
        other = self.tasks.submit('admin', 'other', 'apply_mode', {'mode_id': self.mode['id'], 'revision': 1})
        with self.assertRaises(ValueError): self.tasks.claim(other['id'], ['entry:managed'])

    def test_partial_open_with_unknown_service_closes_entries_before_recovery_check(self):
        opened = [False]; drain = self.adapter.drain
        def tracked_drain(plan): opened[0] = False; drain(plan)
        def partial_open():
            opened[0] = True
            self.adapter.catalog['services']['chat2']['state'] = 'unknown'
            raise RuntimeError('入口部分开放后状态失联')
        self.adapter.drain = tracked_drain; self.adapter.reopen = partial_open
        self.executor.run(self.task['id'])
        self.assertEqual(self.tasks.get(self.task['id'])['status'], 'needs_attention')
        self.assertFalse(opened[0])

    def test_cancel_interrupts_drain_wait_and_restores_original_entries(self):
        def interrupted_drain(plan):
            self.adapter.calls.append('drain')
            self.tasks.request_cancel(self.task['id'])
            raise ValueError('排空等待收到取消请求')
        self.adapter.drain = interrupted_drain
        self.executor.run(self.task['id'])
        self.assertEqual(self.tasks.get(self.task['id'])['status'], 'cancelled')
        self.assertEqual(self.adapter.entry_restores, [{'business': {'blocked': False}}])

    def test_unconfirmed_inflight_node_action_keeps_locks_without_competing_rollback(self):
        def in_flight(step):
            self.adapter.calls.append('inflight-node-action')
            raise UnconfirmedNodeAction('节点动作仍在执行')
        self.adapter.apply = in_flight
        self.executor.run(self.task['id'])
        self.assertEqual(self.tasks.get(self.task['id'])['status'], 'needs_attention')
        self.assertEqual(self.adapter.calls, ['drain', 'inflight-node-action'])
        other = self.tasks.submit('admin', 'another-mode', 'apply_mode', {'mode_id': self.mode['id'], 'revision': 1})
        with self.assertRaises(ValueError): self.tasks.claim(other['id'], ['entry:managed'])
