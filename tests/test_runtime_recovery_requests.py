"""恢复请求先查询原键；关闭后仍可回读，撤销拦截迟到清理请求。"""
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import test_recipe_runtime as fixture
from controller.rpc import RPCService, Principal


class RuntimeRecoveryRequestTests(unittest.TestCase):
    call = fixture.RecipeRuntimeTests.call
    plan = fixture.RecipeRuntimeTests.plan
    submit = fixture.RecipeRuntimeTests.submit
    locks = fixture.RecipeRuntimeTests.locks

    def setUp(self):
        fixture.RecipeRuntimeTests.setUp(self)
        self.service.runtime_transport = self.transport
        self.task = self.submit()
        self.transport.unknown = True
        self.checks.run(self.task['id'])
        self.params = {'task_id': self.task['id'], 'key': 'original-cleanup', 'control_generation': 'owner-one'}

    def test_query_is_readonly_and_binds_original_request(self):
        before = len(self.transport.calls)
        lookup = self.call('recipes.runtime.recovery.find', self.params)
        self.assertTrue(lookup['ok'], lookup)
        self.assertEqual(lookup['result'], {'recovery': None, 'withdrawn': False})
        accepted = self.call('recipes.runtime.recover', self.params)['result']
        result = self.call('recipes.runtime.recovery.find', self.params)
        self.assertEqual(result['result'], {'recovery': accepted, 'withdrawn': False})
        for field, value in [('task_id', 'different'), ('control_generation', 'owner-other')]:
            response = self.call('recipes.runtime.recovery.find', dict(self.params, **{field: value}))
            self.assertEqual(response['error']['code'], 'invalid_request')
        self.assertEqual(len(self.transport.calls), before)
        self.assertEqual(self.store.get(self.task['id'])['status'], 'needs_attention')
        self.assertGreater(self.locks(), 0)

    def test_withdrawal_survives_reopen_and_blocks_late_recovery(self):
        response = self.call('recipes.runtime.recovery.withdraw', self.params)
        self.assertTrue(response['ok'], response)
        self.assertEqual(response['result'], {'recovery': None, 'withdrawn': True})
        self.service = RPCService(self.root)
        self.assertEqual(self.call('recipes.runtime.recovery.find', self.params)['result'], response['result'])
        rejected = self.call('recipes.runtime.recover', self.params)
        self.assertEqual(rejected['error']['code'], 'invalid_request')
        self.assertIn('撤销', rejected['error']['message'])
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM runtime_recovery_requests').fetchone()[0], 0)
        self.assertGreater(self.locks(), 0)

    def test_withdraw_after_accept_returns_original_receipt_without_cancelling(self):
        accepted = self.call('recipes.runtime.recover', self.params)['result']
        self.transport.enabled = False
        withdrawn = self.call('recipes.runtime.recovery.withdraw', self.params)
        self.assertEqual(withdrawn['result'], {'recovery': accepted, 'withdrawn': False})
        self.assertEqual(self.call('recipes.runtime.recover', self.params)['result'], accepted)
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM runtime_recovery_requests').fetchone()[0], 1)
        self.assertGreater(self.locks(), 0)

    def test_closed_capability_separates_query_withdraw_and_execution(self):
        self.transport.enabled = False
        caps = self.call('system.capabilities')['result']
        self.assertTrue(caps['runtime_recovery_requests'])
        self.assertFalse(caps['recover_recipe_runtime'])
        self.assertTrue(self.call('recipes.runtime.recovery.find', self.params)['ok'])
        self.assertTrue(self.call('recipes.runtime.recovery.withdraw', self.params)['ok'])

    def test_closed_execution_refuses_new_recovery(self):
        self.transport.enabled = False
        result = self.call('recipes.runtime.recover', self.params)
        self.assertFalse(result['ok'], result)
        self.assertEqual(result['error']['code'], 'unsupported')
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM runtime_recovery_requests').fetchone()[0], 0)

    def test_non_admin_cannot_withdraw_and_readonly_never_writes(self):
        for role in ('operator', 'viewer'):
            result = self.call('recipes.runtime.recovery.withdraw', self.params, principal=Principal('other-' + role, role))
            self.assertEqual(result['error']['code'], 'forbidden')
        self.service.read_only = True
        self.assertTrue(self.call('recipes.runtime.recovery.find', self.params)['ok'])
        self.assertEqual(self.call('recipes.runtime.recovery.withdraw', self.params)['error']['code'], 'forbidden')
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM submission_withdrawals').fetchone()[0], 0)

    def test_withdrawn_key_cannot_be_rebound_or_used_for_normal_task(self):
        self.assertTrue(self.call('recipes.runtime.recovery.withdraw', self.params)['ok'])
        changed = dict(self.params, task_id='another-task')
        self.assertEqual(self.call('recipes.runtime.recovery.withdraw', changed)['error']['code'], 'invalid_request')
        result = self.call('tasks.submit', {'key': self.params['key'], 'action': 'inspect', 'payload': {}})
        self.assertEqual(result['error']['code'], 'invalid_request')

    def test_existing_normal_task_key_cannot_be_reused_for_recovery_or_its_withdrawal(self):
        self.store.submit(self.admin.identity, self.params['key'], 'inspect', {})
        for method in ('recipes.runtime.recovery.find', 'recipes.runtime.recover', 'recipes.runtime.recovery.withdraw'):
            with self.subTest(method=method):
                response = self.call(method, self.params)
                self.assertFalse(response['ok'], response)
                self.assertEqual(response['error']['code'], 'invalid_request')
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM runtime_recovery_requests').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM submission_withdrawals').fetchone()[0], 0)

    def test_accepted_recovery_key_blocks_all_normal_task_writers(self):
        actor, key = self.admin.identity, self.params['key']
        file_plan = self.service.file_checks.preview(self.recipe['id'], 1)
        assessment_plan = self.service.recipe_assessments.preview(self.recipe['id'], 1, self.baseline_id)
        runtime_plan = self.plan()
        actions = [
            lambda: self.store.submit(actor, key, 'inspect', {}),
            lambda: self.store.withdraw(actor, key, 'inspect', {}),
            lambda: self.service.recipes.clone_recipe(actor, key, {'recipe_id': self.recipe['id'], 'revision': 1, 'name': '不能产生的副本'}),
            lambda: self.service.file_check_store.submit_check(actor, key, {field: file_plan[field] for field in ('recipe_id', 'revision', 'plan_sha256')}, file_plan),
            lambda: self.service.assessment_store.submit_assessment(actor, key, {field: assessment_plan[field] for field in ('recipe_id', 'revision', 'baseline_task_id', 'plan_sha256')}, assessment_plan),
            lambda: self.store.submit_runtime(actor, key, {field: runtime_plan[field] for field in ('recipe_id', 'revision', 'assessment_task_id', 'control_generation', 'plan_sha256')}, runtime_plan),
        ]
        for index, action in enumerate(actions):
            key = 'occupied-recovery-' + str(index)
            self.store.request_recovery(self.task['id'], actor, key, 'owner-one')
            # 已结束但未确认的恢复尝试仍占用原编号，不释放原任务锁。
            with self.store.connect(write=True) as db:
                db.execute("UPDATE runtime_recovery_requests SET status='completed' WHERE actor=? AND request_key=?", (actor, key))
            with self.subTest(writer=index), self.assertRaisesRegex(ValueError, '编号|幂等键'):
                action()
            with self.subTest(writer_state=index), self.store.connect() as db:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM tasks WHERE actor=? AND idem_key=?', (actor, key)).fetchone()[0], 0)
                self.assertEqual(db.execute('SELECT COUNT(*) FROM submission_withdrawals WHERE actor=? AND idem_key=?', (actor, key)).fetchone()[0], 0)

    def test_task_and_recovery_race_accepts_only_one_request(self):
        barrier = Barrier(2)
        actor, key = self.admin.identity, self.params['key']
        def normal():
            barrier.wait()
            try: self.store.submit(actor, key, 'inspect', {}); return True
            except ValueError: return False
        def recovery():
            barrier.wait()
            try: self.store.request_recovery(self.task['id'], actor, key, 'owner-one'); return True
            except ValueError: return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.submit(normal), pool.submit(recovery)
            self.assertEqual(sum([first.result(timeout=10), second.result(timeout=10)]), 1)
        with self.store.connect() as db:
            normal_count = db.execute('SELECT COUNT(*) FROM tasks WHERE actor=? AND idem_key=?', (actor, key)).fetchone()[0]
            recovery_count = db.execute('SELECT COUNT(*) FROM runtime_recovery_requests WHERE actor=? AND request_key=?', (actor, key)).fetchone()[0]
            self.assertEqual(normal_count + recovery_count, 1)

    def test_same_key_is_isolated_between_authenticated_actors(self):
        accepted = self.call('recipes.runtime.recover', self.params)['result']
        other = Principal('another-admin', 'admin')
        self.assertEqual(self.call('recipes.runtime.recovery.find', self.params, other)['result'], {'recovery': None, 'withdrawn': False})
        self.assertEqual(self.call('recipes.runtime.recovery.withdraw', self.params, other)['result'], {'recovery': None, 'withdrawn': True})
        self.assertEqual(self.call('recipes.runtime.recovery.find', self.params)['result'], {'recovery': accepted, 'withdrawn': False})


if __name__ == '__main__':
    unittest.main()
