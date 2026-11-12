"""模式扩展、修订和变更计划保护的行为合约。"""
import copy
import time
import tempfile
import unittest
from pathlib import Path
from core.modes import ModeStore, plan_mode


def catalog():
    return {'nodes': {'n1': {'online': True, 'memory_gib': 120, 'sampled_at': time.time()}, 'n2': {'online': True, 'memory_gib': 120, 'sampled_at': time.time()}},
            'services': {
                'embed': {'node': 'n1', 'state': 'running', 'memory_gib': 8, 'protected': True, 'depends_on': []},
                'chat1': {'node': 'n1', 'state': 'running', 'memory_gib': 50, 'depends_on': ['embed']},
                'chat2': {'node': 'n2', 'state': 'running', 'memory_gib': 50, 'depends_on': []}}}


def mode(name='单机问答'):
    return {'name': name, 'description': '', 'scope': ['n1', 'n2'],
            'desired': {'embed': 'running', 'chat1': 'running', 'chat2': 'stopped'}}


class ModeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.store = ModeStore(Path(self.tmp.name) / 'control.sqlite')

    def test_four_modes_without_fixed_enum(self):
        ids = [self.store.save(mode('模式' + str(i)))['id'] for i in range(4)]
        self.assertEqual(len(set(ids)), 4)
        self.assertEqual(len(self.store.list()), 4)

    def test_edit_preserves_old_revision(self):
        first = self.store.save(mode())
        second = self.store.save(mode('新名称'), first['id'], expected_revision=1)
        self.assertEqual(second['revision'], 2)
        self.assertEqual(self.store.get(first['id'], 1)['name'], '单机问答')

    def test_stale_edit_rejected(self):
        first = self.store.save(mode())
        self.store.save(mode('修订二'), first['id'], expected_revision=1)
        with self.assertRaisesRegex(ValueError, '修订冲突'):
            self.store.save(mode(), first['id'], expected_revision=1)

    def test_reopen_preserves_revision(self):
        first = self.store.save(mode())
        self.assertEqual(ModeStore(self.store.path).get(first['id'], 1), first)

    def test_arbitrary_command_fields_rejected(self):
        item = mode(); item['script'] = 'rm -rf /'
        with self.assertRaises(ValueError): self.store.save(item)

    def test_empty_target_and_duplicate_scope_rejected(self):
        for key, value in [('desired', {}), ('scope', ['n1', 'n1'])]:
            item = mode(); item[key] = value
            with self.assertRaises(ValueError): self.store.save(item)

    def test_clone_gets_new_identity(self):
        first = self.store.save(mode()); cloned = self.store.clone(first['id'], 1, '副本')
        self.assertNotEqual(first['id'], cloned['id'])
        self.assertEqual(cloned['revision'], 1)

    def test_references_block_delete_but_allow_archive(self):
        first = self.store.save(mode())
        self.store.reference(first['id'], 1, 'schedule', 'nightly')
        with self.assertRaisesRegex(ValueError, '引用'): self.store.delete(first['id'])
        self.store.archive(first['id'])
        self.assertEqual(self.store.list(), [])
        self.assertEqual(self.store.get(first['id'], 1)['name'], '单机问答')

    def test_plan_has_no_side_effect_and_only_explicit_targets(self):
        env = catalog(); before = copy.deepcopy(env)
        result = plan_mode(mode(), env)
        self.assertEqual(result['steps'], [{'service': 'chat2', 'node': 'n2', 'action': 'stop'}])
        self.assertEqual(env, before)

    def test_protected_service_cannot_stop(self):
        item = mode(); item['desired']['embed'] = 'stopped'
        with self.assertRaisesRegex(ValueError, '保护'): plan_mode(item, catalog())

    def test_dependency_and_capacity_checks(self):
        item = mode(); item['desired']['embed'] = 'stopped'
        env = catalog(); env['services']['embed']['protected'] = False
        with self.assertRaisesRegex(ValueError, '依赖'): plan_mode(item, env)
        env = catalog(); env['nodes']['n1']['memory_gib'] = 10
        with self.assertRaisesRegex(ValueError, '资源'): plan_mode(mode(), env)

    def test_unknown_loading_and_offline_rejected(self):
        for state in ['unknown', 'loading']:
            env = catalog(); env['services']['chat2']['state'] = state
            with self.assertRaises(ValueError): plan_mode(mode(), env)
        env = catalog(); env['nodes']['n2']['online'] = False
        with self.assertRaises(ValueError): plan_mode(mode(), env)

    def test_out_of_scope_rejected(self):
        item = mode(); item['scope'] = ['n1']
        with self.assertRaises(ValueError): plan_mode(item, catalog())

    def test_dependency_cycle_rejected(self):
        env = catalog(); env['services']['embed']['depends_on'] = ['chat1']
        with self.assertRaisesRegex(ValueError, '循环'): plan_mode(mode(), env)


class DependencyBoundaryTests(unittest.TestCase):
    def test_offline_dependency_outside_scope_blocks_start(self):
        env = catalog()
        env['services']['chat1']['state'] = 'stopped'
        env['services']['embed']['node'] = 'n2'
        env['nodes']['n2']['online'] = False
        item = mode(); item['scope'] = ['n1']; item['desired'] = {'chat1': 'running'}
        with self.assertRaisesRegex(ValueError, '离线'):
            plan_mode(item, env)

    def test_unrelated_broken_dependency_does_not_block_independent_mode(self):
        env = catalog(); env['services']['chat1']['state'] = 'stopped'
        env['services']['chat2']['depends_on'] = ['unregistered-unrelated-service']
        item = mode(); item['scope'] = ['n1']; item['desired'] = {'chat1': 'running'}
        self.assertEqual(plan_mode(item, env)['steps'][0]['service'], 'chat1')


class FreshnessTests(unittest.TestCase):
    def test_stale_or_future_node_sample_is_unknown(self):
        for offset in [-120, 120]:
            env = catalog(); env['nodes']['n2']['sampled_at'] = time.time() + offset
            with self.assertRaisesRegex(ValueError, '采样'):
                plan_mode(mode(), env)

    def test_missing_sample_time_is_not_live(self):
        env = catalog(); del env['nodes']['n1']['sampled_at']
        with self.assertRaisesRegex(ValueError, '采样'):
            plan_mode(mode(), env)
