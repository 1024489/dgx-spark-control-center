"""撤销未受理请求与迟到提交在同一SQLite事务中互斥，不能据一次查无记录就遗忘请求。"""
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from controller.store import TaskStore
from core.modes import ModeStore
from test_modes import mode


class SubmissionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        path = Path(self.tmp.name) / 'control.sqlite'; self.tasks = TaskStore(path)
        item = ModeStore(path).save(mode()); self.payload = {'mode_id': item['id'], 'revision': 1, 'control_generation': 'owner-one'}

    def test_withdrawn_request_blocks_late_submit_and_same_key_cannot_change_payload(self):
        result = self.tasks.withdraw('admin', 'one', 'apply_mode', self.payload)
        self.assertTrue(result['withdrawn']); self.assertIsNone(result['task'])
        self.assertEqual(self.tasks.withdraw('admin', 'one', 'apply_mode', self.payload), result)
        with self.assertRaises(ValueError): self.tasks.submit('admin', 'one', 'apply_mode', self.payload)
        with self.assertRaises(ValueError): self.tasks.withdraw('admin', 'one', 'apply_mode', dict(self.payload, control_generation='different'))
        self.assertEqual(self.tasks.list(), [])

    def test_accepted_task_is_returned_without_implicit_cancellation(self):
        task = self.tasks.submit('admin', 'one', 'apply_mode', self.payload)
        result = self.tasks.withdraw('admin', 'one', 'apply_mode', self.payload)
        self.assertFalse(result['withdrawn']); self.assertEqual(result['task']['id'], task['id'])
        self.assertEqual(self.tasks.get(task['id'])['status'], 'queued')

    def test_actual_sqlite_race_cannot_report_withdrawn_and_accept_a_task(self):
        barrier = threading.Barrier(2)
        def submit():
            barrier.wait(timeout=3)
            try: return self.tasks.submit('admin', 'race', 'apply_mode', self.payload)
            except ValueError: return None
        def withdraw():
            barrier.wait(timeout=3)
            return self.tasks.withdraw('admin', 'race', 'apply_mode', self.payload)
        with ThreadPoolExecutor(max_workers=2) as pool:
            left, right = pool.submit(submit), pool.submit(withdraw)
            task, result = left.result(), right.result()
        actual = self.tasks.find('admin', 'race')
        if result['withdrawn']:
            self.assertIsNone(task); self.assertIsNone(actual)
        else:
            self.assertEqual(result['task']['id'], actual['id']); self.assertEqual(task['id'], actual['id'])

    def test_withdrawal_is_scoped_to_exact_authenticated_actor(self):
        task = self.tasks.submit('admin', 'one', 'apply_mode', self.payload)
        self.assertTrue(self.tasks.withdraw('different', 'one', 'apply_mode', self.payload)['withdrawn'])
        self.assertEqual(self.tasks.submit('admin', 'one', 'apply_mode', self.payload)['id'], task['id'])
