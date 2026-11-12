"""恢复请求先查询原键；关闭后仍可回读，撤销拦截迟到清理请求。"""
import unittest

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


if __name__ == '__main__':
    unittest.main()
