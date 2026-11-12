"""真实 Unix socket 的身份、服务锁和后台任务闭环。"""
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from pathlib import Path
from controller.daemon import ControllerServer, rpc_exchange
from controller.rpc import RPCService


class DaemonTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='sm-', dir='/tmp'); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.service = RPCService(self.root, inspector=lambda: {'healthy': True, 'scope': 'isolated-test'})
        self.server = ControllerServer(self.root, self.service)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True); self.thread.start()
        self.addCleanup(self.stop)

    def stop(self):
        self.server.shutdown(); self.thread.join(timeout=3)

    def call(self, method, params=None):
        return rpc_exchange(self.root / 'control.sock', {'version': 1, 'id': 'r', 'method': method, 'params': params or {}})

    def test_real_peer_identity_and_socket_permissions(self):
        task = self.call('tasks.submit', {'key': 'once', 'action': 'inspect', 'payload': {}})['result']
        self.assertEqual(task['actor'], 'uid:' + str(os.getuid()))
        self.assertEqual((self.root / 'control.sock').stat().st_mode & 0o777, 0o600)

    def test_task_finishes_after_client_disconnect_and_survives_restart(self):
        task = self.call('tasks.submit', {'key': 'once', 'action': 'inspect', 'payload': {}})['result']
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            result = self.call('tasks.get', {'task_id': task['id']})['result']
            if result['status'] == 'succeeded': break
            time.sleep(.03)
        self.assertEqual(result['status'], 'succeeded')
        self.stop()
        self.server = ControllerServer(self.root, RPCService(self.root))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True); self.thread.start()
        self.assertEqual(self.call('tasks.get', {'task_id': task['id']})['result']['status'], 'succeeded')

    def test_second_daemon_cannot_reconcile_or_replace_live_socket(self):
        with self.assertRaisesRegex(RuntimeError, '已运行'):
            ControllerServer(self.root, RPCService(self.root))
        self.assertTrue(self.call('system.capabilities')['ok'])

    def test_unauthorized_peer_is_denied(self):
        self.server.roles = {}
        result = self.call('system.capabilities')
        self.assertEqual(result['error']['code'], 'forbidden')

    def wait_task(self, task_id, timeout=4):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            task = self.call('tasks.get', {'task_id': task_id})['result']
            if task['status'] in ('succeeded', 'failed', 'needs_attention'): return task
            time.sleep(.03)
        return task

    def test_failed_inspection_does_not_block_next_readonly_task(self):
        self.service.inspector = lambda: (_ for _ in ()).throw(RuntimeError('一次诊断失败'))
        first = self.call('tasks.submit', {'key': 'bad', 'action': 'inspect', 'payload': {}})['result']
        self.assertEqual(self.wait_task(first['id'])['status'], 'failed')
        self.service.inspector = lambda: {'healthy': True}
        second = self.call('tasks.submit', {'key': 'good', 'action': 'inspect', 'payload': {}})['result']
        self.assertEqual(self.wait_task(second['id'])['status'], 'succeeded')

    def test_worker_recovers_after_real_sqlite_lock_timeout(self):
        import sqlite3
        db = sqlite3.connect(self.root / 'control.sqlite', isolation_level=None)
        try:
            db.execute('BEGIN EXCLUSIVE')
            time.sleep(5.5)
        finally:
            db.rollback(); db.close()
        task = self.call('tasks.submit', {'key': 'after-lock', 'action': 'inspect', 'payload': {}})['result']
        self.assertEqual(self.wait_task(task['id'])['status'], 'succeeded')
        self.assertTrue(self.server.worker.is_alive())

    def test_independent_task_is_not_starved_by_one_hundred_blocked_modes(self):
        from test_executor import Adapter
        from test_modes import mode
        self.service.mode_adapter_factory = lambda task_id: Adapter()
        document = self.service.modes.save(mode())
        # 先完成占锁场景准备，再让真实后台线程读取队列。
        paused=threading.Event()
        def empty_queue(*args, **kwargs): paused.set();return []
        with patch.object(self.service.tasks, 'list', side_effect=empty_queue):
            self.assertTrue(paused.wait(2))
            hold = self.service.tasks.submit('admin', 'holder', 'apply_mode', {'mode_id': document['id'], 'revision': 1})
            self.service.tasks.claim(hold['id'], ['entry:managed'])
            self.service.tasks.transition(hold['id'], 'needs_attention', '保留锁等待核查')
            for i in range(100):
                self.service.tasks.submit('admin', 'blocked-' + str(i), 'apply_mode', {'mode_id': document['id'], 'revision': 1})
        task = self.call('tasks.submit', {'key': 'independent', 'action': 'inspect', 'payload': {}})['result']
        self.assertEqual(self.wait_task(task['id'])['status'], 'succeeded')
        self.assertEqual([self.service.tasks.find('admin','blocked-'+str(i))['status'] for i in range(100)],['queued']*100)

    def test_each_mode_task_has_fresh_adapter_after_legitimate_reboot(self):
        from test_legacy import Reader, Client, registry
        from controller.legacy import LegacyModeAdapter
        reader = Reader(); client = Client(reader); created = []; elapsed = [0]
        def factory(task_id):
            adapter = LegacyModeAdapter(registry(), reader, client, {'head': 'head', 'worker': 'worker', 'business': 'business'},
                sleep=lambda duration: elapsed.__setitem__(0, elapsed[0] + duration), clock=lambda: elapsed[0], poll_interval=.01,
                cancelled=lambda: self.service.tasks.cancel_requested(task_id))
            created.append(adapter); return adapter
        self.service.mode_adapter_factory = factory
        desired = {key: 'running' if key in ('vector', 'chat', 'video') else 'stopped' for key in registry()['services']}
        item = self.service.modes.save({'name': '跨任务核对', 'description': '', 'scope': ['head', 'worker'], 'desired': desired}, catalog_revision=1)
        for key in ('first', 'after-reboot'):
            response = self.call('tasks.submit', {'key': key, 'action': 'apply_mode', 'payload': {'mode_id': item['id'], 'revision': 1}})
            self.assertTrue(response['ok'], response)
            self.assertEqual(self.wait_task(response['result']['id'])['status'], 'succeeded')
            reader.values['head']['resources']['boot_id'] = 'later-boot'
        self.assertEqual(len(created), 2)
        self.assertIsNot(created[0], created[1])
        self.assertFalse(reader.values['business']['guard']['blocked'])

    def test_invalid_adapter_configuration_ends_queued_task_with_reason(self):
        from test_modes import mode
        attempts = []
        def invalid(task_id): attempts.append(task_id); raise ValueError('节点角色不完整')
        self.service.mode_adapter_factory = invalid
        item = self.service.modes.save(mode())
        task = self.call('tasks.submit', {'key': 'invalid-adapter', 'action': 'apply_mode', 'payload': {'mode_id': item['id'], 'revision': 1}})['result']
        deadline = time.monotonic() + .7
        while time.monotonic() < deadline:
            current = self.service.tasks.get(task['id'])
            if current['status'] != 'queued': break
            time.sleep(.02)
        self.assertEqual(current['status'], 'failed')
        self.assertEqual(len(attempts), 1)
        self.assertIn('节点角色不完整', self.service.tasks.events(task['id'])[-1]['message'])

    def test_write_worker_exception_is_marked_for_attention_without_reexecution(self):
        import sqlite3
        from test_executor import Adapter
        from test_modes import mode
        self.service.mode_adapter_factory = lambda task_id: Adapter()
        item = self.service.modes.save(mode()); attempts = []
        def interrupted(executor, task_id):
            tasks = self.service.tasks; tasks.claim(task_id, ['entry:managed'])
            tasks.transition(task_id, 'waiting_drain', '准备执行'); tasks.begin_running(task_id)
            attempts.append(task_id)
            raise sqlite3.OperationalError('注入执行后的数据库不可用')
        with patch('controller.daemon.ModeExecutor.run', interrupted):
            task = self.call('tasks.submit', {'key': 'write-exception', 'action': 'apply_mode', 'payload': {'mode_id': item['id'], 'revision': 1}})['result']
            deadline = time.monotonic() + 1
            while time.monotonic() < deadline:
                current = self.service.tasks.get(task['id'])
                if current['status'] == 'needs_attention': break
                time.sleep(.02)
            self.assertEqual(current['status'], 'needs_attention')
        self.assertEqual(attempts, [task['id']])
        other = self.service.tasks.submit('admin', 'locked-after-error', 'apply_mode', {'mode_id': item['id'], 'revision': 1})
        with self.assertRaises(ValueError): self.service.tasks.claim(other['id'], ['entry:managed'])

    def test_failed_result_persistence_is_cleaned_after_database_recovers(self):
        import sqlite3
        trigger, locked, released = threading.Event(), threading.Event(), threading.Event()
        def hold_database():
            db = sqlite3.connect(self.root / 'control.sqlite', isolation_level=None)
            try:
                db.execute('BEGIN EXCLUSIVE'); locked.set(); time.sleep(11)
            finally:
                db.rollback(); db.close(); released.set()
        def inspect():
            trigger.wait(3)
            thread = threading.Thread(target=hold_database, daemon=True); thread.start()
            self.assertTrue(locked.wait(3))
            return {'scope': 'readonly'}
        self.service.inspector = inspect
        task = self.call('tasks.submit', {'key': 'double-timeout', 'action': 'inspect', 'payload': {}})['result']
        trigger.set()
        self.assertTrue(released.wait(15))
        self.assertEqual(self.wait_task(task['id'])['status'], 'failed')
        self.service.inspector = lambda: {'healthy': True}
        next_task = self.call('tasks.submit', {'key': 'after-recovery', 'action': 'inspect', 'payload': {}})['result']
        self.assertEqual(self.wait_task(next_task['id'])['status'], 'succeeded')
