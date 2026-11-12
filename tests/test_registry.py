"""登记配置不可变修订与多节点资源计划合约。"""
import copy
import tempfile
import unittest
from pathlib import Path
from core.registry import RegistryStore, build_catalog
from core.modes import plan_mode, ModeStore
from controller.store import TaskStore
from test_modes import catalog, mode


def document():
    return {'version': 1,
            'nodes': {'n1': {'label': '第一台', 'role': 'spark', 'reserved_memory_gib': 4},
                      'n2': {'label': '第二台', 'role': 'spark', 'reserved_memory_gib': 4}},
            'services': {
                'chat1': {'label': '问答', 'node': 'n1', 'driver': 'legacy_engine', 'members': {'n1': 'qwen'},
                          'allocations': {'n1': {'fraction': .6}}, 'depends_on': [], 'protected': False,
                          'claims': {'n1.gpu': 'qwen'}, 'actions': ['start', 'stop']},
                'pair': {'label': '双机模型', 'node': 'n1', 'driver': 'legacy_engine', 'members': {'n1': 'deepseek', 'n2': 'deepseek'},
                         'allocations': {'n1': {'fraction': .75}, 'n2': {'fraction': .75}}, 'depends_on': [], 'protected': False,
                         'claims': {'n1.gpu': 'distributed', 'n2.gpu': 'distributed'}, 'actions': ['start', 'stop']}}}


def samples():
    return {n: {'online': True, 'memory': {'total': 120 * 1024 ** 3}, 'services': {'qwen': {'state': 'running', 'ready': True}, 'deepseek': {'state': 'stopped', 'ready': False}}} for n in ('n1', 'n2')}


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'control.sqlite'; self.store = RegistryStore(self.path)

    def test_registry_revisions_are_immutable_and_stale_edit_is_rejected(self):
        first = self.store.save(document(), expected_revision=0)
        updated = document(); updated['nodes']['n1']['label'] = '新名称'
        second = self.store.save(updated, expected_revision=1)
        self.assertEqual(second['revision'], 2)
        self.assertEqual(self.store.get(1)['nodes']['n1']['label'], '第一台')
        with self.assertRaisesRegex(ValueError, '修订'): self.store.save(document(), expected_revision=1)

    def test_arbitrary_commands_and_missing_participants_are_rejected(self):
        item = document(); item['services']['chat1']['command'] = 'rm -rf /'
        with self.assertRaises(ValueError): self.store.save(item, expected_revision=0)
        item = document(); item['services']['pair']['members']['unknown'] = 'deepseek'
        with self.assertRaises(ValueError): self.store.save(item, expected_revision=0)

    def test_active_or_queued_tasks_block_registry_change(self):
        self.store.save(document(), expected_revision=0)
        tasks = TaskStore(self.path); tasks.submit('admin', 'one', 'inspect', {})
        with self.assertRaisesRegex(ValueError, '任务'): self.store.save(document(), expected_revision=1)

    def test_catalog_uses_all_participants_and_reports_partial_state_unknown(self):
        r = self.store.save(document(), expected_revision=0)
        observed = samples(); observed['n1']['services']['deepseek']['state'] = 'running'
        current = build_catalog(r, observed)
        self.assertEqual(current['services']['pair']['state'], 'unknown')
        self.assertEqual(current['services']['pair']['allocations'], {'n1': 90, 'n2': 90})
        self.assertEqual(current['registry_revision'], 1)

    def test_missing_peer_never_becomes_stopped(self):
        r = self.store.save(document(), expected_revision=0)
        observed = samples(); del observed['n2']
        self.assertEqual(build_catalog(r, observed)['services']['pair']['state'], 'unknown')

    def test_mode_pins_registry_revision_and_clone_keeps_it(self):
        modes = ModeStore(self.path)
        saved = modes.save(mode(), catalog_revision=3)
        self.assertEqual(saved['catalog_revision'], 3)
        self.assertEqual(modes.clone(saved['id'], 1, '副本')['catalog_revision'], 3)

    def test_stale_mode_registry_binding_rejected(self):
        item = dict(mode(), catalog_revision=1)
        env = dict(catalog(), registry_revision=2)
        with self.assertRaisesRegex(ValueError, '登记'): plan_mode(item, env)

    def test_unbound_legacy_mode_cannot_use_live_registered_catalog(self):
        with self.assertRaisesRegex(ValueError, '登记'):
            plan_mode(mode(), dict(catalog(), registry_revision=1))

    def test_mode_save_checks_catalog_revision_inside_write_transaction(self):
        self.store.save(document(), expected_revision=0)
        modes = ModeStore(self.path)
        saved = modes.save(mode(), catalog_revision=1)
        self.store.save(document(), expected_revision=1)
        with self.assertRaisesRegex(ValueError, '登记'):
            modes.save(mode('新名称'), saved['id'], expected_revision=1, catalog_revision=1)
        self.assertEqual(modes.get(saved['id'], 1)['name'], saved['name'])
        self.assertEqual(modes.list()[0]['revision'], 1)

    def test_distributed_budget_is_checked_on_each_node(self):
        env = catalog()
        env['services']['pair'] = {'node': 'n1', 'state': 'stopped', 'allocations': {'n1': 40, 'n2': 100}, 'depends_on': []}
        item = {'name': '双机运行', 'description': '', 'scope': ['n1', 'n2'], 'desired': {'pair': 'running'}}
        with self.assertRaisesRegex(ValueError, '资源'): plan_mode(item, env)

    def test_distributed_participants_are_required_in_scope_and_locks(self):
        env = catalog()
        env['services']['pair'] = {'node': 'n1', 'state': 'stopped', 'allocations': {'n1': 10, 'n2': 10}, 'depends_on': []}
        item = {'name': '双机运行', 'description': '', 'scope': ['n1'], 'desired': {'pair': 'running'}}
        with self.assertRaises(ValueError): plan_mode(item, env)
        item['scope'] = ['n1', 'n2']
        self.assertIn('node:n2', plan_mode(item, env)['lock_resources'])

    def test_incompatible_resource_claims_block_combination(self):
        env = catalog(); env['services']['chat1']['claims'] = {'n1.gpu': 'inference'}
        env['services']['video'] = {'node': 'n1', 'state': 'stopped', 'memory_gib': 1, 'depends_on': [], 'claims': {'n1.gpu': 'video'}}
        item = mode(); item['desired']['video'] = 'running'
        with self.assertRaisesRegex(ValueError, '不兼容'): plan_mode(item, env)

    def test_observe_only_service_cannot_be_started(self):
        env = catalog(); env['services']['chat2']['state'] = 'stopped'; env['services']['chat2']['actions'] = []
        item = mode(); item['desired']['chat2'] = 'running'
        with self.assertRaisesRegex(ValueError, '能力'): plan_mode(item, env)

    def test_same_actual_binding_cannot_be_registered_under_protected_alias(self):
        item = document(); item['services']['alias'] = copy.deepcopy(item['services']['chat1'])
        item['services']['alias']['protected'] = True
        with self.assertRaisesRegex(ValueError, '绑定'):
            self.store.save(item, expected_revision=0)

    def test_editing_mode_without_rebinding_preserves_old_registry_pin(self):
        modes = ModeStore(self.path); first = modes.save(mode(), catalog_revision=1)
        edited = modes.save(mode('新名称'), first['id'], expected_revision=1)
        self.assertEqual(edited['catalog_revision'], 1)
        with self.assertRaisesRegex(ValueError, '登记'):
            plan_mode(edited, dict(catalog(), registry_revision=2))

    def test_unrelated_claim_conflict_does_not_block_local_mode(self):
        env = catalog()
        env['services']['unrelated1'] = {'node': 'elsewhere', 'state': 'running', 'memory_gib': 1, 'claims': {'other.gpu': 'a'}}
        env['services']['unrelated2'] = {'node': 'elsewhere', 'state': 'running', 'memory_gib': 1, 'claims': {'other.gpu': 'b'}}
        self.assertEqual(plan_mode(mode(), env)['steps'][0]['service'], 'chat2')

    def test_missing_sample_time_stays_unknown(self):
        item = self.store.save(document(), expected_revision=0)
        observed = samples()
        self.assertIsNone(build_catalog(item, observed)['nodes']['n1']['sampled_at'])

    def test_unknown_external_holder_of_related_resource_is_not_free(self):
        env = catalog(); env['services']['chat1']['state'] = 'stopped'
        env['services']['chat1']['claims'] = {'shared.accelerator': 'qwen'}
        env['services']['chat2']['claims'] = {'shared.accelerator': 'video'}
        env['nodes']['n2']['online'] = False
        item = {'name': '独立启动', 'description': '', 'scope': ['n1'], 'desired': {'chat1': 'running'}}
        for state in ['unknown', 'stopped']:
            env['services']['chat2']['state'] = state
            with self.assertRaises(ValueError): plan_mode(item, env)
