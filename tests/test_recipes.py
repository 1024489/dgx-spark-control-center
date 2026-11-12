"""配方保存是有认证身份、幂等任务及不可变来源引用的配置写入。"""
import copy
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path

from controller.recipes import RecipeStore
from core.model_sources import resolve_model_source
from core.registry import RegistryStore
from test_model_sources import source_nodes
from test_registry import document


class RecipeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)/'control.sqlite'
        self.store = RecipeStore(self.path); self.registry = RegistryStore(self.path)
        self.current = self.registry.save(document(), 0)
        nodes = source_nodes()
        for node in nodes.values(): node['observed_at'] = time.time()
        self.source = resolve_model_source(self.current, nodes, 'chat1')
        self.payload = {'service_id': 'chat1', 'catalog_revision': 1, 'source_fingerprint': self.source['fingerprint'],
                        'document': {'name': '单机问答配方', 'description': '', 'overrides': {}}}

    def save(self, key='one', payload=None, source=None):
        return self.store.save_recipe('uid:501', key, payload or self.payload, source or self.source)

    def result(self, task):
        return self.store.checkpoints(task['id'])['recipe']

    def counts(self):
        with self.store.connect() as db:
            return tuple(db.execute('SELECT COUNT(*) FROM '+table).fetchone()[0]
                         for table in ('tasks', 'recipes', 'recipe_revisions', 'model_sources', 'model_source_revisions'))

    def test_save_creates_atomic_completed_task_and_frozen_draft(self):
        task = self.save(); recipe = self.result(task)
        self.assertEqual(task['actor'], 'uid:501'); self.assertEqual(task['action'], 'recipe_save'); self.assertEqual(task['status'], 'succeeded')
        self.assertEqual(recipe['status'], 'draft'); self.assertFalse(recipe['deployable']); self.assertFalse(recipe['weights_verified'])
        self.assertEqual(recipe['revision'], 1); self.assertEqual(recipe['source_revision'], 1)
        self.assertEqual(recipe['source']['fingerprint'], self.source['fingerprint'])
        self.assertEqual(recipe['policy']['members'], {'n1': 'qwen'})
        self.assertEqual(self.counts(), (1, 1, 1, 1, 1))
        self.assertEqual(self.store.events(task['id'])[-1]['status'], 'succeeded')
        self.assertEqual(self.store.get_recipe(recipe['id'], 1), recipe)

    def test_edit_creates_new_revision_and_stale_edit_has_no_side_effect(self):
        first = self.result(self.save())
        edited = copy.deepcopy(self.payload); edited.update(recipe_id=first['id'], expected_revision=1)
        edited['document']['name'] = '新名称'; edited['document']['overrides'] = {'n1': {'max_model_len': 32768}}
        second = self.result(self.save('two', edited))
        self.assertEqual(second['revision'], 2)
        self.assertEqual(second['parameters']['n1']['max_model_len'], 32768)
        self.assertEqual(self.store.get_recipe(first['id'], 1)['name'], '单机问答配方')
        with self.assertRaisesRegex(ValueError, '修订'): self.save('stale', edited)
        self.assertEqual(self.counts(), (2, 1, 2, 1, 1))

    def test_null_edit_identity_never_silently_creates_another_recipe(self):
        first = self.result(self.save())
        for recipe_id, revision in ((None, 1), ('', 1), (False, 1), (first['id'], True)):
            with self.subTest(recipe_id=recipe_id, revision=revision):
                payload = dict(self.payload, recipe_id=recipe_id, expected_revision=revision)
                with self.assertRaises(ValueError): self.save('invalid-edit', payload)
        self.assertEqual(self.counts(), (1, 1, 1, 1, 1))

    def test_retry_survives_restart_and_conflicting_key_cannot_write(self):
        task = self.save(); restarted = RecipeStore(self.path)
        repeated = restarted.save_recipe('uid:501', 'one', self.payload, self.source)
        self.assertEqual(task['id'], repeated['id']); self.assertEqual(self.counts(), (1, 1, 1, 1, 1))
        changed = copy.deepcopy(self.payload); changed['document']['name'] = '另一份'
        with self.assertRaisesRegex(ValueError, '幂等'): self.save('one', changed)
        self.assertEqual(restarted.find('uid:501', 'one')['id'], task['id'])

    def test_clone_keeps_exact_source_policy_and_does_not_follow_latest_revision(self):
        first = self.result(self.save())
        edited = copy.deepcopy(self.payload); edited.update(recipe_id=first['id'], expected_revision=1)
        edited['document']['overrides'] = {'n1': {'max_model_len': 32768}}
        self.save('two', edited)
        task = self.store.clone_recipe('uid:501', 'clone', {'recipe_id': first['id'], 'revision': 1, 'name': '副本'})
        clone = self.result(task)
        self.assertNotEqual(first['id'], clone['id']); self.assertEqual(clone['revision'], 1)
        self.assertEqual(clone['source_id'], first['source_id']); self.assertEqual(clone['source_revision'], 1)
        self.assertEqual(clone['policy'], first['policy']); self.assertEqual(clone['parameters'], first['parameters'])

    def test_archive_keeps_old_revision_and_requires_expected_revision(self):
        recipe = self.result(self.save()); request = {'recipe_id': recipe['id'], 'expected_revision': 1}
        with self.assertRaises(ValueError): self.store.archive_recipe('uid:501', 'wrong', dict(request, expected_revision=2))
        task = self.store.archive_recipe('uid:501', 'archive', request)
        self.assertEqual(task['status'], 'succeeded'); self.assertEqual(self.store.list_recipes(), [])
        self.assertEqual(self.store.get_recipe(recipe['id'], 1)['name'], recipe['name'])
        self.assertEqual(self.store.archive_recipe('uid:501', 'archive', request)['id'], task['id'])
        edited = dict(self.payload, recipe_id=recipe['id'], expected_revision=1)
        with self.assertRaises(ValueError): self.save('edited', edited)

    def test_unknown_fields_arbitrary_paths_and_invalid_overrides_are_rejected(self):
        for changed in ({'command': 'anything'}, {'status': 'usable'}, {'overrides': {'outside': {'max_model_len': 4}}},
                        {'overrides': {'n1': {'dtype': 'float16'}}}, {'overrides': {'n1': {'max_model_len': True}}},
                        {'overrides': {'n1': {'gpu_memory_utilization': float('nan')}}}, {'overrides': {'n1': {'gpu_memory_utilization': 1.1}}}):
            with self.subTest(changed=changed):
                payload = copy.deepcopy(self.payload); payload['document'].update(changed)
                with self.assertRaises(ValueError): self.save(payload=payload)
        for extra in ({'path': '/outside'}, {'actor': 'admin'}, {'source': self.source}):
            with self.assertRaises(ValueError): self.save(payload=dict(self.payload, **extra))
        self.assertEqual(self.counts(), (0, 0, 0, 0, 0))

    def test_protection_is_derived_and_cannot_be_removed_by_copy_or_rename(self):
        changed = document(); changed['services']['chat1']['protected'] = True
        self.current = self.registry.save(changed, 1)
        nodes = source_nodes()
        for node in nodes.values(): node['observed_at'] = time.time()
        self.source = resolve_model_source(self.current, nodes, 'chat1')
        self.payload.update(catalog_revision=2, source_fingerprint=self.source['fingerprint'])
        first = self.result(self.save()); self.assertTrue(first['protected'])
        clone = self.result(self.store.clone_recipe('uid:501', 'clone', {'recipe_id': first['id'], 'revision': 1, 'name': '改名副本'}))
        self.assertTrue(clone['protected']); self.assertFalse(clone['deployable'])
        edited = copy.deepcopy(self.payload); edited['document']['overrides'] = {'n1': {'max_model_len': 32768}}
        with self.assertRaisesRegex(ValueError, '保护'): self.save('override', edited)

    def test_source_has_stable_id_and_new_immutable_revision_on_actual_change(self):
        first = self.result(self.save()); nodes = source_nodes()
        for node in nodes.values(): node['observed_at'] = time.time()
        nodes['n1']['assets']['opaque-chat']['model_files']['config_sha256'] = 'f'*64
        source = resolve_model_source(self.current, nodes, 'chat1')
        payload = dict(self.payload, source_fingerprint=source['fingerprint'])
        second = self.result(self.save('new-source', payload, source))
        self.assertEqual(second['source_id'], first['source_id']); self.assertEqual(second['source_revision'], 2)
        self.assertEqual(self.store.get_recipe(first['id'], 1)['source']['fingerprint'], first['source']['fingerprint'])

    def test_registry_and_preview_fingerprint_are_rechecked_inside_save(self):
        with self.assertRaises(ValueError): self.save(payload=dict(self.payload, source_fingerprint='0'*64))
        self.registry.save(document(), 1)
        with self.assertRaisesRegex(ValueError, '目录'): self.save()
        self.assertEqual(self.counts(), (0, 0, 0, 0, 0))

    def test_failed_receipt_write_rolls_back_recipe_source_and_task_together(self):
        with self.store.connect(write=True) as db:
            db.execute("CREATE TRIGGER stop_receipt BEFORE INSERT ON task_checkpoints BEGIN SELECT RAISE(ABORT,'模拟回执写入失败'); END")
        with self.assertRaises(sqlite3.IntegrityError): self.save()
        self.assertEqual(self.counts(), (0, 0, 0, 0, 0))

    def test_withdrawn_request_cannot_create_configuration(self):
        self.store.withdraw('uid:501', 'one', 'recipe_save', self.payload)
        with self.assertRaisesRegex(ValueError, '撤销'): self.save()
        self.assertEqual(self.counts(), (0, 0, 0, 0, 0))

    def test_concurrent_same_key_creates_one_task_recipe_and_source(self):
        barrier = threading.Barrier(2); results = []; errors = []
        def save():
            try: barrier.wait(timeout=3); results.append(self.save()['id'])
            except BaseException as error: errors.append(error)
        threads = [threading.Thread(target=save) for _ in range(2)]
        for thread in threads: thread.start()
        for thread in threads: thread.join(timeout=8)
        self.assertFalse(any(thread.is_alive() for thread in threads)); self.assertEqual(errors, [])
        self.assertEqual(len(set(results)), 1); self.assertEqual(self.counts(), (1, 1, 1, 1, 1))

    def test_diff_shows_explicit_per_node_parameter_changes(self):
        first = self.result(self.save()); payload = copy.deepcopy(self.payload)
        payload.update(recipe_id=first['id'], expected_revision=1)
        payload['document']['overrides'] = {'n1': {'max_model_len': 32768}}
        self.save('edited', payload)
        diff = self.store.diff_recipe(first['id'], 1, 2)
        self.assertIn({'field': 'parameters.n1.max_model_len', 'before': 65536, 'after': 32768}, diff['changes'])
        self.assertEqual(self.store.diff_recipe(first['id'], 1, 1)['changes'], [])
