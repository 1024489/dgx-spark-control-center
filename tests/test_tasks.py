"""持久任务的受理、互斥与崩溃核对合约。"""
import tempfile
from concurrent.futures import ThreadPoolExecutor
import unittest
from pathlib import Path
from controller.store import TaskStore
from core.modes import ModeStore
from test_modes import mode


class TaskTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'control.sqlite'; self.store = TaskStore(self.path)
        self.modes = ModeStore(self.path); self.mode = self.modes.save(mode())

    def submit(self, key='request-1', actor='admin', payload=None):
        return self.store.submit(actor, key, 'apply_mode', payload or {'mode_id': self.mode['id'], 'revision': 1})

    def test_idempotency_and_actor_isolation(self):
        task = self.submit()
        self.assertEqual(self.submit()['id'], task['id'])
        self.assertNotEqual(self.submit(actor='other')['id'], task['id'])

    def test_different_payload_same_key_rejected(self):
        self.submit()
        with self.assertRaisesRegex(ValueError, '幂等'): self.submit(payload={'mode_id': 'm1', 'revision': 2})

    def test_reopen_keeps_pinned_payload_and_event_cursor(self):
        task = self.submit(); store = TaskStore(self.path)
        self.assertEqual(store.get(task['id'])['payload']['revision'], 1)
        self.assertEqual(len(store.events(task['id'], after=0)), 1)
        self.assertEqual(store.events(task['id'], after=1), [])

    def test_resource_conflict_and_release(self):
        a = self.submit(); b = self.submit('request-2')
        self.store.claim(a['id'], ['node:n1', 'route:production'])
        with self.assertRaisesRegex(ValueError, '冲突'): self.store.claim(b['id'], ['route:production'])
        self.store.request_cancel(a['id'])
        self.store.finish_cancel(a['id'])
        self.store.claim(b['id'], ['route:production'])
        self.assertEqual(self.store.get(b['id'])['status'], 'checking')

    def test_invalid_transition_and_terminal_replay_rejected(self):
        task = self.submit()
        with self.assertRaises(ValueError): self.store.transition(task['id'], 'succeeded', '跳过执行')
        self.store.transition(task['id'], 'cancelled', '取消')
        with self.assertRaises(ValueError): self.store.claim(task['id'], ['node:n1'])

    def test_crash_requires_attention_and_retains_locks(self):
        task = self.submit(); self.store.claim(task['id'], ['node:n1'])
        self.store.transition(task['id'], 'running', '执行')
        reopened = TaskStore(self.path); reopened.reconcile_interrupted()
        self.assertEqual(reopened.get(task['id'])['status'], 'needs_attention')
        other = self.submit('request-2')
        with self.assertRaises(ValueError): reopened.claim(other['id'], ['node:n1'])

    def test_success_requires_execution_and_verification(self):
        task = self.submit(); self.store.claim(task['id'], ['node:n1'])
        for state in ['running', 'verifying', 'succeeded']: self.store.transition(task['id'], state, state)
        self.assertEqual([e['seq'] for e in self.store.events(task['id'])], [1, 2, 3, 4, 5])


    def test_accepted_task_atomically_pins_mode_revision(self):
        self.submit()
        with self.assertRaisesRegex(ValueError, '引用'):
            self.modes.delete(self.mode['id'])

    def test_missing_mode_revision_rejected_before_acceptance(self):
        with self.assertRaisesRegex(ValueError, '修订'):
            self.submit(payload={'mode_id': self.mode['id'], 'revision': 99})


    def test_simultaneous_duplicate_acceptance_is_single_task(self):
        def submit(_): return TaskStore(self.path).submit('admin', 'same', 'apply_mode', {'mode_id': self.mode['id'], 'revision': 1})['id']
        with ThreadPoolExecutor(max_workers=4) as pool:
            ids = list(pool.map(submit, range(8)))
        self.assertEqual(len(set(ids)), 1)
        self.assertEqual(len(self.store.events(ids[0])), 1)

    def test_direct_active_cancel_cannot_bypass_safe_point(self):
        task = self.submit(); self.store.claim(task['id'], ['node:n1'])
        with self.assertRaises(ValueError):
            self.store.transition(task['id'], 'cancelled', '绕过执行器取消')

    def test_cancel_request_retains_locks_until_worker_confirms_cleanup(self):
        task = self.submit(); self.store.claim(task['id'], ['node:n1'])
        self.store.transition(task['id'], 'waiting_drain', '排空')
        self.store.request_cancel(task['id'])
        self.assertFalse(self.store.begin_running(task['id']))
        other = self.submit('another')
        with self.assertRaises(ValueError): self.store.claim(other['id'], ['node:n1'])
        self.store.finish_cancel(task['id'])
        self.store.claim(other['id'], ['node:n1'])
