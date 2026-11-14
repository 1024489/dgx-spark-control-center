"""维护范围预览：依赖影响不扩大电源目标，也不授权执行。"""
import copy
from contextlib import contextmanager
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from controller.rpc import Principal, RPCService


def document():
    nodes = {key: dict(label=key, role='guard' if key == 'business' else 'spark', reserved_memory_gib=0)
             for key in ('head', 'worker', 'third', 'business')}
    def service(node, binding, *, members=None, depends=(), protected=False, driver='legacy_engine'):
        members = members or {node: binding}
        return dict(label=binding, node=node, driver=driver, members=members,
                    allocations={key: {'gib': 0} for key in members}, depends_on=list(depends),
                    protected=protected, claims={}, actions=[] if driver == 'observe' else ['start', 'stop'])
    services = {
        'vector': service('worker', 'embedding', protected=True),
        'pair': service('head', 'deepseek', members={'head': 'deepseek', 'worker': 'deepseek'}, depends=['vector']),
        'edge': service('third', 'route', depends=['pair'], driver='legacy_route'),
        'chat': service('head', 'qwen'), 'video': service('worker', 'video', driver='legacy_video'),
        'unrelated': service('third', 'other'),
    }
    services['edge']['claims'] = {'chat.route': 'distributed'}
    return dict(version=1, nodes=nodes, services=services)


def samples(doc, stamp=None):
    stamp = time.time() if stamp is None else stamp
    observed = {node: dict(online=True, observed_at=stamp, memory={'total': 128 * 1024**3}, services={}) for node in doc['nodes']}
    for spec in doc['services'].values():
        for node, binding in spec['members'].items():
            observed[node]['services'][binding] = dict(state='running', ready=True)
    return observed


class MaintenanceImpactRPCTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='maintenance-impact-'); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name); self.service = RPCService(self.root, read_only=True)
        self.doc = document(); self.service.registry.save(self.doc, 0)
        self.fleet = self.root / 'fleet.json'
        self.config = dict(version=1, local_node='head', peers={'worker': dict(host='192.0.2.2', user='spark', port=22), 'third': dict(host='192.0.2.3', user='spark', port=22), 'business': dict(host='192.0.2.4', user='guard', port=22)})
        self.fleet.write_text(json.dumps(self.config)); self.fleet.chmod(0o600)
        self.observed = samples(self.doc)

    def call(self, params=None, role='viewer', method='maintenance.impact'):
        params = dict(action='reboot', nodes=['worker'], registry_revision=1) if params is None else params
        return self.service.handle(dict(version=1, id='maintenance-impact', method=method, params=params), Principal('uid:501', role))

    def preview(self, params=None):
        with patch.object(self.service.fleet, 'collect', return_value=self.observed):
            response = self.call(params)
        self.assertTrue(response['ok'], response)
        return response['result']

    def test_single_node_shows_distributed_peer_and_transitive_entry_without_powering_peer(self):
        value = self.preview()
        self.assertEqual(value['power_nodes'], ['worker']); self.assertEqual(value['power_order'], ['worker'])
        self.assertEqual(value['affected_nodes'], ['head', 'third', 'worker'])
        self.assertEqual({item['id'] for item in value['services']}, {'vector', 'pair', 'edge', 'video'})
        order = value['dependency_stop_order']
        self.assertLess(order.index('edge'), order.index('pair')); self.assertLess(order.index('pair'), order.index('vector'))
        self.assertNotIn('chat', order); self.assertNotIn('unrelated', order)

    def test_internal_impact_and_catalog_use_one_identical_observation(self):
        request=dict(action='reboot',nodes=['worker'],registry_revision=1)
        self.observed['worker']['services']['embedding']=dict(state='stopped',ready=False)
        with patch.object(self.service.fleet,'collect',return_value=self.observed) as collect:
            impact,catalog=self.service.maintenance_impact_with_catalog(request,include_catalog=True)
        collect.assert_called_once()
        for node,observation in impact['node_observations'].items():
            self.assertEqual(catalog['nodes'][node]['sampled_at'],observation['sampled_at'])
        for service in impact['services']:
            self.assertEqual(catalog['services'][service['id']]['state'],service['state'])
        self.assertEqual(catalog['services']['vector']['state'],'stopped')
        self.assertFalse(impact['execution_available'])

    def test_coordinator_is_last_only_when_explicitly_selected(self):
        value = self.preview(dict(action='poweroff', nodes=['head', 'worker'], registry_revision=1))
        self.assertEqual(value['power_order'], ['worker', 'head']); self.assertTrue(value['coordinator_targeted'])
        self.assertEqual(value['action'], 'poweroff'); self.assertEqual(value['recovery_policy'], 'manual')
        self.assertFalse(self.preview()['coordinator_targeted'])

    def test_protected_services_guard_nodes_and_resource_claims_are_visible(self):
        value = self.preview()
        self.assertEqual(value['guard_nodes'], ['business'])
        self.assertEqual(value['protected_services'], ['vector'])
        self.assertIn({'code': 'protected_service_affected', 'object': 'vector'}, value['warnings'])
        for resource in ('node:head', 'node:worker', 'node:third', 'guard:business', 'service:edge', 'profile:chat.route', 'entry:managed'):
            self.assertIn(resource, value['required_locks'])

    def test_capability_is_read_only_and_does_not_advertise_power_execution(self):
        value = self.call({}, method='system.capabilities')['result']
        self.assertIs(value.get('maintenance_impact'), True)
        self.assertEqual(value.get('maintenance_impact_versions'), [1]); self.assertEqual(value.get('maintenance_actions'), [])
        preview = self.preview()
        for key in ('execution_available', 'drain_verified', 'power_confirmed', 'business_verified'):
            self.assertIs(preview[key], False)
        self.assertEqual(preview['scope'], 'registered_maintenance_impact')

    def test_viewer_operator_admin_reads_never_create_task_event_or_lock(self):
        with self.service.tasks.connect() as db:
            before = {table: db.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0] for table in ('tasks', 'task_events', 'resource_locks')}
        for role in ('viewer', 'operator', 'admin'):
            with patch.object(self.service.fleet, 'collect', return_value=self.observed): self.assertTrue(self.call(role=role)['ok'])
        with self.service.tasks.connect() as db:
            after = {table: db.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0] for table in before}
        self.assertEqual(before, after); self.assertEqual(after, dict(tasks=0, task_events=0, resource_locks=0))

    def test_invalid_targets_revisions_actions_and_injected_authority_do_not_sample(self):
        base = dict(action='reboot', nodes=['worker'], registry_revision=1)
        cases = [dict(base, nodes=[]), dict(base, nodes=['worker', 'worker']), dict(base, nodes=['business']), dict(base, nodes=['missing']), dict(base, nodes='worker'), dict(base, nodes=[{}]), dict(base, registry_revision=True), dict(base, registry_revision=2), dict(base, action='shell'), dict(base, command='reboot'), dict(base, force=True), dict(base, coordinator_node='worker'), dict(base, recovery_policy='automatic')]
        with patch.object(self.service.fleet, 'collect', side_effect=AssertionError('无效请求不得采样')) as read:
            for params in cases:
                with self.subTest(params=params): self.assertFalse(self.call(params)['ok'])
            read.assert_not_called()

    def test_unknown_role_cannot_read(self):
        self.assertEqual(self.call(role='anonymous')['error']['code'], 'forbidden')

    def test_node_unknown_stale_or_bad_clock_is_warning_and_not_confirmed_shutdown(self):
        for change in ({'online': False, 'error': 'private-key-path'}, {'observed_at': time.time() - 40}, {'observed_at': time.time() + 10}, {'observed_at': float('nan')}, {'observed_at': True}):
            with self.subTest(change=change):
                self.observed = samples(self.doc); self.observed['worker'].update(change)
                value = self.preview(); status = value['node_observations']['worker']['status']
                self.assertIn(status, ('unknown', 'stale')); self.assertFalse(value['power_confirmed'])
                self.assertNotIn('private-key-path', json.dumps(value))

    def test_unknown_service_and_observe_only_stop_are_explicit(self):
        doc = copy.deepcopy(self.doc); doc['services']['video']['driver'] = 'observe'; doc['services']['video']['actions'] = []
        self.service.registry.save(doc, 1)
        self.observed['worker']['services']['video'] = dict(state='starting', ready=False)
        value = self.preview(dict(action='reboot', nodes=['worker'], registry_revision=2))
        self.assertIn({'code': 'service_state_unknown', 'object': 'video'}, value['warnings'])
        self.assertIn({'code': 'stop_capability_unavailable', 'object': 'video'}, value['warnings'])

    def test_directory_drift_during_sampling_rejects_original_preview(self):
        def collect(_nodes, **_kwargs):
            doc = copy.deepcopy(self.doc); doc['nodes']['worker']['label'] = '变化'; self.service.registry.save(doc, 1)
            return self.observed
        with patch.object(self.service.fleet, 'collect', side_effect=collect): self.assertFalse(self.call()['ok'])

    def test_fleet_drift_during_sampling_rejects_original_preview(self):
        def collect(_nodes, **_kwargs):
            config = copy.deepcopy(self.config); config['local_node'] = 'worker'; config['peers'].pop('worker'); config['peers']['head'] = dict(host='192.0.2.9', user='spark', port=22)
            self.fleet.write_text(json.dumps(config)); return self.observed
        with patch.object(self.service.fleet, 'collect', side_effect=collect): self.assertFalse(self.call()['ok'])

    def test_missing_invalid_or_guard_coordinator_does_not_guess_first_node(self):
        for config in ({}, dict(self.config, local_node='business'), dict(self.config, local_node='unregistered')):
            self.fleet.write_text(json.dumps(config))
            with patch.object(self.service.fleet, 'collect', side_effect=AssertionError('协调身份未知不得采样')) as read:
                self.assertFalse(self.call()['ok']); read.assert_not_called()

    def test_temporary_fleet_change_cannot_supply_another_source_under_original_digest(self):
        original_collect = self.service.fleet.collect; used = []
        changed = copy.deepcopy(self.config); changed['peers']['worker']['host'] = '192.0.2.99'
        def collect(nodes, **kwargs):
            self.fleet.write_text(json.dumps(changed))
            try: return original_collect(nodes, **kwargs)
            finally: self.fleet.write_text(json.dumps(self.config))
        def read(node, config, *, method='status'):
            used.append(copy.deepcopy(config)); return self.observed[node]
        with patch.object(self.service.fleet, 'collect', side_effect=collect), patch.object(self.service.fleet, 'read', side_effect=read):
            response = self.call()
        self.assertTrue(response['ok'], response)
        self.assertEqual(len(used), len(self.doc['nodes']))
        self.assertTrue(all(config == self.config for config in used), '不得把临时B配置采样绑定到原A摘要')

    def test_existing_related_lock_is_reported_and_preserved(self):
        task = self.service.tasks.submit('prior', 'prior-key', 'inspect', {})
        self.service.tasks.claim(task['id'], ['node:worker'])
        value = self.preview()
        self.assertEqual(value['observed_lock_conflicts'], [{'resource': 'node:worker', 'task_id': task['id']}])
        with self.service.tasks.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT task_id FROM resource_locks').fetchone()[0], task['id'])

    def test_source_changes_while_waiting_for_resource_lock_read_are_rechecked(self):
        for change in ('registry', 'fleet'):
            with self.subTest(change=change):
                entered, proceed = threading.Event(), threading.Event(); response = []
                original = self.service.tasks.connect
                @contextmanager
                def waiting(*args, **kwargs):
                    entered.set()
                    if not proceed.wait(3): raise AssertionError('未解除本轮读入口挂闸')
                    with original(*args, **kwargs) as db: yield db
                revision = self.service.registry.get()['revision']
                params = dict(action='reboot', nodes=['worker'], registry_revision=revision)
                with patch.object(self.service.tasks, 'connect', side_effect=waiting), patch.object(self.service.fleet, 'collect', return_value=self.observed):
                    worker = threading.Thread(target=lambda: response.append(self.call(params))); worker.start()
                    try:
                        self.assertTrue(entered.wait(3), '请求须确实到达资源锁读取入口')
                        if change == 'registry':
                            doc = copy.deepcopy(self.doc); doc['nodes']['worker']['label'] = '等待SQL期间更改'; self.service.registry.save(doc, revision)
                        else:
                            config = copy.deepcopy(self.config); config['peers']['worker']['host'] = '192.0.2.88'; self.fleet.write_text(json.dumps(config))
                    finally: proceed.set(); worker.join(4)
                self.assertFalse(worker.is_alive()); self.assertEqual(len(response), 1)
                self.assertFalse(response[0]['ok'], '等待资源锁读取之后不得发布原来源预览')

    def test_freshness_is_measured_after_potentially_blocking_lock_read(self):
        now = time.time(); self.observed = samples(self.doc, now); clock = [now]
        original = self.service.tasks.connect
        @contextmanager
        def waiting(*args, **kwargs):
            clock[0] = now + 40
            with original(*args, **kwargs) as db: yield db
        with patch.object(self.service.tasks, 'connect', side_effect=waiting), patch('controller.rpc.time.time', side_effect=lambda: clock[0]):
            value = self.preview()
        self.assertEqual(value['node_observations']['worker']['status'], 'stale')
        self.assertEqual(value['checked_at'], now + 40)

    def test_source_digest_changes_on_directory_or_connection_change(self):
        first = self.preview(); doc = copy.deepcopy(self.doc); doc['nodes']['worker']['label'] = '新名称'; self.service.registry.save(doc, 1)
        second = self.preview(dict(action='reboot', nodes=['worker'], registry_revision=2))
        self.assertNotEqual(first['registry_sha256'], second['registry_sha256'])
        config = copy.deepcopy(self.config); config['peers']['worker']['host'] = '192.0.2.8'; self.fleet.write_text(json.dumps(config))
        third = self.preview(dict(action='reboot', nodes=['worker'], registry_revision=2))
        self.assertNotEqual(second['connection_sha256'], third['connection_sha256'])
        self.assertNotIn('192.0.2.', json.dumps(third)); self.assertNotIn('user', third)

    def test_registry_order_and_target_order_do_not_change_topology_result(self):
        first = self.preview(dict(action='reboot', nodes=['head', 'worker'], registry_revision=1))
        second = self.preview(dict(action='reboot', nodes=['worker', 'head'], registry_revision=1))
        for key in ('power_nodes', 'power_order', 'affected_nodes', 'dependency_stop_order', 'required_locks'):
            self.assertEqual(first[key], second[key])
