"""真实 Unix socket 的身份、服务锁和后台任务闭环。"""
import os
import tempfile
import threading
import time
import unittest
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
