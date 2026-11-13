"""诊断结果每次交付须先持久审计，只记录身份、引用与摘要。"""
import hashlib
import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from controller.rpc import Principal, RPCService
from controller.daemon import ControllerServer, rpc_exchange
from core.database import canonical


class DiagnosticAccessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.service = RPCService(self.root)
        self.admin = Principal('uid:501', 'admin')
        self.operator = Principal('uid:502', 'operator')
        self.viewer = Principal('uid:503', 'viewer')
        self.task = self.service.tasks.submit(self.admin.identity, 'original-inspection', 'inspect', {})
        self.result = {'inspection': {'sample': {'private_raw': 'do-not-copy-secret'}, 'system': 'Linux'}}
        self.service.tasks.checkpoint(self.task['id'], 'inspection', self.result['inspection'])

    def call(self, method, params=None, principal=None):
        return self.service.handle({'version': 1, 'id': 'same-wire-id', 'method': method,
                                    'params': params or {}}, principal or self.admin)

    def records(self, **params):
        response = self.call('diagnostics.access.list', params)
        self.assertTrue(response['ok'], response)
        return response['result']

    def test_capability_defines_coordinator_result_reads_without_claiming_local_exports(self):
        caps = self.call('system.capabilities')['result']
        self.assertTrue(caps.get('diagnostic_access_audit'))
        self.assertEqual(caps['diagnostic_access_operations'], ['result_read'])

    def test_each_result_read_records_actual_identity_role_original_task_and_digest(self):
        before = self.service.tasks.get(self.task['id'])
        events = self.service.tasks.events(self.task['id'])
        for principal in [self.admin, self.operator, self.viewer]:
            result = self.call('tasks.result', {'task_id': self.task['id']}, principal)
            self.assertTrue(result['ok'], result); self.assertEqual(result['result'], self.result)
        page = self.records(); self.assertEqual(page['schema_version'], 1)
        self.assertIsNone(page['next_before']); self.assertEqual(len(page['items']), 3)
        self.assertEqual([r['actor'] for r in page['items']], ['uid:503', 'uid:502', 'uid:501'])
        self.assertEqual([r['role'] for r in page['items']], ['viewer', 'operator', 'admin'])
        expected = hashlib.sha256(canonical(self.result).encode()).hexdigest()
        for row in page['items']:
            self.assertEqual(set(row), {'seq', 'actor', 'role', 'operation', 'task_id', 'at', 'content_sha256'})
            self.assertEqual(row['operation'], 'result_read'); self.assertEqual(row['task_id'], self.task['id'])
            self.assertGreater(row['at'], 0); self.assertEqual(row['content_sha256'], expected)
        self.assertNotIn('do-not-copy-secret', json.dumps(page))
        self.assertEqual(self.service.tasks.get(self.task['id']), before)
        self.assertEqual(self.service.tasks.events(self.task['id']), events)
        self.assertEqual(len(self.service.tasks.list()), 1)

    def test_repeated_wire_id_is_each_actual_release_and_survives_coordinator_reopen(self):
        for _ in range(3): self.assertTrue(self.call('tasks.result', {'task_id': self.task['id']})['ok'])
        rows = self.records()['items']
        self.assertEqual([r['seq'] for r in rows], [3, 2, 1])
        self.service = RPCService(self.root)
        self.assertEqual(self.records()['items'], rows)
        self.assertEqual(os.stat(self.root / 'control.sqlite').st_mode & 0o777, 0o600)

    def test_admin_bounded_pagination_and_concurrent_reads_do_not_lose_accesses(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.call('tasks.result', {'task_id': self.task['id']}), range(9)))
        self.assertTrue(all(r['ok'] for r in results))
        first = self.records(limit=4); self.assertEqual([r['seq'] for r in first['items']], [9, 8, 7, 6])
        self.assertEqual(first['next_before'], 6)
        self.assertTrue(self.call('tasks.result', {'task_id': self.task['id']})['ok'])
        second = self.records(limit=4, before=first['next_before'])
        self.assertEqual([r['seq'] for r in second['items']], [5, 4, 3, 2])
        last = self.records(limit=4, before=second['next_before'])
        self.assertEqual([r['seq'] for r in last['items']], [1]); self.assertIsNone(last['next_before'])
        self.assertEqual(len(self.records()['items']), 10)

    def test_audit_read_does_not_grant_other_roles_or_accept_forged_identity(self):
        for principal in [self.operator, self.viewer, Principal('outside', 'unknown')]:
            self.assertEqual(self.call('diagnostics.access.list', principal=principal)['error']['code'], 'forbidden')
        for params in [{'limit': True}, {'limit': 0}, {'limit': 201}, {'before': True}, {'before': 0},
                       {'before': 2 ** 63}, {'actor': self.admin.identity}, {'path': '/outside'}]:
            self.assertFalse(self.call('diagnostics.access.list', params)['ok'], params)
        self.assertFalse(self.call('tasks.result', {'task_id': self.task['id'], 'actor': 'forged'})['ok'])
        self.assertEqual(self.records()['items'], [])

    def test_missing_tasks_and_other_task_results_do_not_create_diagnostic_audits(self):
        self.assertFalse(self.call('tasks.result', {'task_id': 'missing'})['ok'])
        task = self.service.tasks.submit(self.admin.identity, 'other', 'other', {})
        self.service.tasks.checkpoint(task['id'], 'other', {'value': 1})
        self.assertEqual(self.call('tasks.result', {'task_id': task['id']})['result'], {'other': {'value': 1}})
        self.assertEqual(self.records()['items'], [])

    def test_observer_service_still_audits_permitted_result_release_without_device_writes(self):
        self.service.read_only = True
        self.assertTrue(self.call('tasks.result', {'task_id': self.task['id']}, self.viewer)['ok'])
        self.assertEqual(len(self.records()['items']), 1)
        caps = self.call('system.capabilities')['result']
        self.assertTrue(caps.get('diagnostic_access_audit')); self.assertFalse(caps['inspect'])

    def test_audit_insert_failure_refuses_release_and_does_not_leak_database_message(self):
        with self.service.tasks.connect(write=True) as db:
            db.execute("CREATE TRIGGER reject_diagnostic_audit BEFORE INSERT ON diagnostic_access BEGIN SELECT RAISE(ABORT, 'private-database-detail'); END")
        result = self.call('tasks.result', {'task_id': self.task['id']})
        self.assertFalse(result['ok']); self.assertEqual(result['error']['code'], 'internal_error')
        self.assertNotIn('private-database-detail', json.dumps(result)); self.assertNotIn('result', result)
        self.assertEqual(self.records()['items'], [])

    def test_real_unix_socket_audits_kernel_authenticated_identity(self):
        self.service.tasks.claim(self.task['id'], ['inspection'])
        for state in ['running', 'verifying', 'succeeded']:
            self.service.tasks.transition(self.task['id'], state, '合成诊断阶段')
        self.service.read_only = True
        server = ControllerServer(self.root, self.service, roles={os.geteuid(): 'admin'})
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        try:
            def call(method, params):
                return rpc_exchange(server.path, {'version': 1, 'id': 'real-peer', 'method': method, 'params': params})
            task_before = self.service.tasks.get(self.task['id'])
            events_before = self.service.tasks.events(self.task['id'])
            for _ in range(2):
                response = call('tasks.result', {'task_id': self.task['id']})
                self.assertTrue(response['ok'], response); self.assertEqual(response['result'], self.result)
            page = call('diagnostics.access.list', {'limit': 1})['result']
            self.assertEqual(page['items'][0]['actor'], 'uid:' + str(os.geteuid()))
            self.assertEqual(page['items'][0]['seq'], 2); self.assertEqual(page['next_before'], 2)
            previous = call('diagnostics.access.list', {'limit': 1, 'before': 2})['result']
            self.assertEqual(previous['items'][0]['seq'], 1); self.assertIsNone(previous['next_before'])
            self.assertFalse(call('tasks.result', {'task_id': self.task['id'], 'actor': 'forged'})['ok'])
            self.assertEqual(len(self.records()['items']), 2)
            self.assertEqual(self.service.tasks.get(self.task['id']), task_before)
            self.assertEqual(self.service.tasks.events(self.task['id']), events_before)
        finally:
            server.shutdown(); thread.join(5)
        self.assertFalse(thread.is_alive())


if __name__ == '__main__':
    unittest.main()
