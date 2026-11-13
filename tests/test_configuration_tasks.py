"""配置变更、任务及审计结果必须原子持久，重试不重复修改。"""
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from controller.rpc import Principal, RPCService
from core.registry import build_catalog
from test_registry import document, samples


class ConfigurationTaskTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.service = self.reopen()
        self.service.registry.save(document(), 0)
        self.admin = Principal('configuration-admin', 'admin')

    def reopen(self, read_only=False):
        service = RPCService(self.root, read_only=read_only)
        service.snapshot = lambda: build_catalog(service.registry.get(), samples())
        return service

    def call(self, method, params=None, principal=None, service=None):
        return (service or self.service).handle({'version': 1, 'id': 'config', 'method': method,
            'params': params or {}}, principal or self.admin)

    def payload(self, **changes):
        value = {'document': {'name': '可增减的配置', 'description': '', 'scope': ['n1', 'n2'],
            'desired': {'chat1': 'running', 'pair': 'stopped'}}, 'catalog_revision': 1}
        value.update(changes)
        return value

    def submit(self, action, payload, key='configuration-key', **kwargs):
        return self.call('tasks.submit', {'key': key, 'action': action, 'payload': payload}, **kwargs)

    def saved(self, payload=None, key='configuration-key'):
        response = self.submit('mode_save', payload or self.payload(), key)
        self.assertTrue(response['ok'], response)
        task = response['result']
        result = self.call('tasks.result', {'task_id': task['id']})['result']['configuration']
        return task, result['after']

    def test_save_task_contains_identity_payload_events_and_configuration(self):
        task, mode = self.saved()
        self.assertEqual((task['actor'], task['action'], task['status']), (self.admin.identity, 'mode_save', 'succeeded'))
        self.assertEqual(task['payload'], self.payload())
        self.assertEqual(self.service.modes.get(mode['id'], 1), mode)
        events = self.call('tasks.events', {'task_id': task['id']})['result']
        self.assertEqual([e['status'] for e in events], ['queued', 'checking', 'running', 'verifying', 'succeeded'])
        with self.service.tasks.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM resource_locks').fetchone()[0], 0)

    def test_edit_and_restore_create_revisions_and_preserve_history(self):
        _, first = self.saved()
        payload = self.payload(mode_id=first['id'], expected_revision=1)
        payload['document']['name'] = '修订二'
        _, second = self.saved(payload, 'edit')
        restore = self.payload(mode_id=first['id'], expected_revision=2)
        _, third = self.saved(restore, 'restore')
        self.assertEqual(third['revision'], 3)
        self.assertEqual(self.service.modes.get(first['id'], 1), first)
        self.assertEqual(self.service.modes.get(first['id'], 2), second)

    def test_reopen_and_replay_after_catalog_change_returns_same_receipt(self):
        task, mode = self.saved()
        self.service.registry.save(document(), 1)
        response = self.submit('mode_save', self.payload(), service=self.reopen())
        self.assertEqual(response['result'], task)
        self.assertEqual(self.service.modes.list(), [mode])
        changed = self.payload(); changed['document']['name'] = '另一个请求'
        self.assertFalse(self.submit('mode_save', changed)['ok'])

    def test_shared_keys_and_authenticated_identities(self):
        self.service.tasks.submit(self.admin.identity, 'configuration-key', 'inspect', {})
        self.assertFalse(self.submit('mode_save', self.payload())['ok'])
        other = Principal('another-admin', 'admin')
        self.assertTrue(self.submit('mode_save', self.payload(), principal=other)['ok'])

    def test_withdrawal_before_acceptance_blocks_mutation_and_replays(self):
        params = {'key': 'configuration-key', 'action': 'mode_save', 'payload': self.payload()}
        result = self.call('tasks.withdraw', params)
        self.assertTrue(result['ok'], result)
        self.assertTrue(result['result']['withdrawn'])
        self.assertEqual(self.call('tasks.withdraw', params), result)
        self.assertFalse(self.submit('mode_save', self.payload())['ok'])
        self.assertEqual(self.service.modes.list(), [])

    def test_late_withdrawal_returns_original_task(self):
        task, _ = self.saved()
        result = self.call('tasks.withdraw', {'key': 'configuration-key', 'action': 'mode_save', 'payload': self.payload()})
        self.assertEqual(result['result'], {'withdrawn': False, 'task': task})

    def test_clone_is_a_new_identity_with_a_persistent_receipt(self):
        _, first = self.saved()
        payload = {'mode_id': first['id'], 'revision': 1, 'name': '新组合'}
        result = self.submit('mode_clone', payload, 'clone')
        self.assertTrue(result['ok'], result)
        clone = self.call('tasks.result', {'task_id': result['result']['id']})['result']['configuration']['after']
        self.assertNotEqual(clone['id'], first['id'])
        self.assertEqual(clone['revision'], 1)
        self.assertEqual(self.submit('mode_clone', payload, 'clone')['result'], result['result'])

    def test_archive_and_delete_use_cas_and_reference_protection(self):
        _, first = self.saved()
        stale = {'mode_id': first['id'], 'expected_revision': 2}
        self.assertFalse(self.submit('mode_archive', stale, 'stale')['ok'])
        payload = {'mode_id': first['id'], 'expected_revision': 1}
        self.service.modes.reference(first['id'], 1, 'schedule', 'fixture')
        self.assertFalse(self.submit('mode_delete', payload, 'delete')['ok'])
        archived = self.submit('mode_archive', payload, 'archive')
        self.assertTrue(archived['ok'], archived)
        self.assertEqual(self.service.modes.list(), [])
        self.assertEqual(self.service.modes.get(first['id'], 1), first)
        self.assertEqual(self.submit('mode_archive', payload, 'archive'), archived)

    def test_unreferenced_delete_keeps_before_snapshot_in_task_result(self):
        _, first = self.saved()
        deleted = self.submit('mode_delete', {'mode_id': first['id'], 'expected_revision': 1}, 'delete')
        self.assertTrue(deleted['ok'], deleted)
        result = self.call('tasks.result', {'task_id': deleted['result']['id']})['result']['configuration']
        self.assertEqual(result['before'], first)
        self.assertTrue(result['after']['deleted'])
        with self.assertRaises(ValueError): self.service.modes.get(first['id'], 1)
        self.assertEqual(self.submit('mode_delete', {'mode_id': first['id'], 'expected_revision': 1}, 'delete'), deleted)

    def test_registry_change_task_preserves_old_revision_and_inflight_guard(self):
        pending = self.service.tasks.submit(self.admin.identity, 'pending', 'inspect', {})
        payload = {'document': document(), 'expected_revision': 1}
        self.assertFalse(self.submit('registry_save', payload, 'registry')['ok'])
        self.service.tasks.request_cancel(pending['id'])
        saved = self.submit('registry_save', payload, 'registry')
        self.assertTrue(saved['ok'], saved)
        result = self.call('tasks.result', {'task_id': saved['result']['id']})['result']['configuration']
        self.assertEqual((result['kind'], result['before']['revision'], result['after']['revision']), ('registry', 1, 2))
        self.assertEqual(self.service.registry.get(1)['revision'], 1)

    def test_nonadmin_and_observer_cannot_submit_or_withdraw_configuration(self):
        params = {'key': 'k', 'action': 'mode_save', 'payload': self.payload()}
        for role in ('viewer', 'operator'):
            for method in ('tasks.submit', 'tasks.withdraw'):
                result = self.call(method, params, principal=Principal('caller', role))
                self.assertEqual(result['error']['code'], 'forbidden')
        result = self.call('tasks.submit', params, service=self.reopen(read_only=True))
        self.assertEqual(result['error']['code'], 'forbidden')
        self.assertEqual(self.service.modes.list(), [])

    def test_unknown_document_fields_and_incomplete_cas_are_rejected(self):
        bad = self.payload(); bad['document']['script'] = 'never execute'
        for payload in (bad, self.payload(mode_id='missing'), self.payload(expected_revision=1), self.payload(catalog_revision=True)):
            self.assertFalse(self.submit('mode_save', payload)['ok'])
        self.assertEqual(self.service.modes.list(), [])

    def test_event_failure_rolls_back_configuration_and_task(self):
        from controller.configuration_tasks import ConfigurationStore
        with patch.object(ConfigurationStore, '_event', side_effect=RuntimeError('fixture rollback')):
            result = self.submit('mode_save', self.payload())
        self.assertFalse(result['ok'])
        self.assertEqual(self.service.modes.list(), [])
        self.assertEqual(self.service.tasks.list(), [])

    def test_concurrent_same_request_creates_one_revision_and_task(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.submit('mode_save', self.payload(), service=self.reopen()), range(2)))
        self.assertTrue(all(r['ok'] for r in results), results)
        self.assertEqual(results[0]['result']['id'], results[1]['result']['id'])
        self.assertEqual(len(self.service.modes.list()), 1)
        self.assertEqual(len(self.service.tasks.list()), 1)

    def test_legacy_configuration_calls_keep_shape_and_record_a_task(self):
        response = self.call('modes.save', self.payload())
        self.assertTrue(response['ok'], response)
        self.assertEqual(response['result']['revision'], 1)
        tasks = self.service.tasks.list()
        self.assertEqual(len(tasks), 1)
        self.assertEqual((tasks[0]['action'], tasks[0]['actor']), ('mode_save', self.admin.identity))

    def test_capabilities_advertise_explicit_actions(self):
        value = self.call('system.capabilities')['result']
        self.assertEqual(set(value['configuration_task_actions']), {'mode_save', 'mode_clone', 'mode_archive', 'mode_delete', 'registry_save'})

    def test_all_legacy_configuration_routes_are_audited(self):
        first = self.call('modes.save', self.payload())['result']
        clone = self.call('modes.clone', {'mode_id': first['id'], 'revision': 1, 'name': '旧入口副本'})
        self.assertTrue(clone['ok'], clone)
        for method, params in [('modes.archive', {'mode_id': first['id']}), ('modes.delete', {'mode_id': clone['result']['id']}),
                ('registry.save', {'document': document(), 'expected_revision': 1})]:
            result = self.call(method, params)
            self.assertTrue(result['ok'], result)
        tasks = self.service.tasks.list()
        self.assertEqual({task['action'] for task in tasks}, {'mode_save', 'mode_clone', 'mode_archive', 'mode_delete', 'registry_save'})
        self.assertTrue(all(task['actor'] == self.admin.identity and task['status'] == 'succeeded' for task in tasks))

    def test_registry_event_failure_rolls_back_revision(self):
        from controller.configuration_tasks import ConfigurationStore
        with patch.object(ConfigurationStore, '_event', side_effect=RuntimeError('fixture registry rollback')):
            result = self.submit('registry_save', {'document': document(), 'expected_revision': 1})
        self.assertFalse(result['ok'])
        self.assertEqual(self.service.registry.get()['revision'], 1)
        self.assertEqual(self.service.tasks.list(), [])

    def test_two_different_edits_with_same_cas_cannot_both_commit(self):
        _, first = self.saved()
        def edit(index):
            payload = self.payload(mode_id=first['id'], expected_revision=1)
            payload['document']['name'] = '并发编辑' + str(index)
            return self.submit('mode_save', payload, 'edit-'+str(index), service=self.reopen())
        with ThreadPoolExecutor(max_workers=2) as pool: results = list(pool.map(edit, range(2)))
        self.assertEqual(sum(result['ok'] for result in results), 1)
        self.assertEqual(self.service.modes.list()[0]['revision'], 2)
        self.assertEqual(len(self.service.tasks.list()), 2)

    def test_cloning_stale_catalog_does_not_create_configuration_or_task(self):
        _, first = self.saved()
        self.service.registry.save(document(), 1)
        result = self.submit('mode_clone', {'mode_id': first['id'], 'revision': 1, 'name': '过期副本'}, 'clone')
        self.assertFalse(result['ok'])
        self.assertEqual(len(self.service.modes.list()), 1)
        self.assertEqual(len(self.service.tasks.list()), 1)


if __name__ == '__main__':
    unittest.main()
