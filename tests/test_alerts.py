"""告警按真实观察持续判定，不把缺失或停采当作恢复。"""
import copy
import sqlite3
import tempfile
import unittest
from pathlib import Path

from controller.alerts import AlertStore, measure
from core.database import canonical
from core.registry import RegistryStore


def registry():
    return {'version': 1, 'revision': 1,
            'nodes': {'n': {'label': '设备', 'role': 'spark', 'reserved_memory_gib': 1}},
            'services': {'s': {'label': '服务', 'node': 'n', 'driver': 'legacy_engine',
                             'members': {'n': 'engine'}, 'allocations': {'n': {'gib': 1}},
                             'depends_on': [], 'protected': False, 'claims': {}, 'actions': ['start', 'stop']}}}


def samples(at=100, **values):
    value = {'node_id': 'n', 'online': True, 'observed_at': at,
             'memory': {'total': 100*1024**3, 'available': 5*1024**3},
             'resources': {'sampled_at': at, 'disk': {'total': 100*1024**3, 'free': 4*1024**3},
                           'gpu': {'temperature_c': 90}, 'errors': {}},
             'services': {'engine': {'state': 'running', 'ready': True, 'num_requests_waiting': 12}}}
    value.update(values)
    return {'n': value}


def rule(metric='memory_percent', **changes):
    value = {'name': '持续资源压力', 'metric': metric, 'target': 'n', 'threshold': 90,
             'clear_threshold': 80, 'for_seconds': 10, 'recover_seconds': 10, 'enabled': True}
    if metric in ('node_unreachable', 'collector_error', 'service_unready'):
        value.update(threshold=1, clear_threshold=0)
    if metric in ('service_unready', 'queue_waiting'):
        value['target'] = 's'
    value.update(changes)
    return value


class AlertStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)/'control.sqlite'
        self.store = AlertStore(self.path)
        data = registry(); data.pop('revision'); RegistryStore(self.path).save(data, 0)
        self.counter = 0

    def save(self, document=None, expected=0, key=None):
        self.counter += 1
        return self.store.perform('admin', key or 'rule-'+str(self.counter), 'alert_rule_save',
                                  {'rule_id': 'pressure', 'expected_revision': expected, 'catalog_revision': 1,
                                   'document': document or rule()}, now=100)

    def evaluate(self, at, data=None, catalog=None):
        self.store.evaluate(catalog or registry(), samples(at) if data is None else data, now=at)

    def incident(self):
        return self.store.incidents(active_only=True)['items'][0]

    def test_configuration_is_atomic_task_and_same_key_replays_after_reopen(self):
        task = self.save(key='same')
        result = self.store.checkpoints(task['id'])['alert']
        self.assertEqual(task['status'], 'succeeded'); self.assertEqual(task['actor'], 'admin')
        self.assertIsNone(result['before']); self.assertEqual(result['after']['revision'], 1)
        self.assertEqual(AlertStore(self.path).perform('admin', 'same', 'alert_rule_save', task['payload'], now=500)['id'], task['id'])
        self.assertEqual(len(self.store.rules()), 1); self.assertEqual(len(self.store.list()), 1)
        with self.assertRaises(ValueError): self.save(rule(name='不同请求'), key='same')

    def test_pending_requires_continuous_fresh_evidence_and_deduplicates(self):
        self.save(); self.evaluate(100); self.assertEqual(self.store.incidents()['items'], [])
        self.evaluate(105); self.assertEqual(self.store.states()[0]['status'], 'pending')
        self.evaluate(110); first = self.incident()
        for at in (115, 120, 125): self.evaluate(at)
        self.assertEqual(self.incident()['id'], first['id'])
        self.assertEqual([e['kind'] for e in self.store.alert_events()['items']].count('firing'), 1)
        self.assertEqual(self.incident()['rule_revision'], 1)

    def test_missing_duplicate_stale_and_clock_regression_cannot_trigger_or_clear(self):
        self.save(); self.evaluate(100)
        self.evaluate(110, samples(100)); self.assertEqual(self.store.incidents()['items'], [])
        self.evaluate(115); self.evaluate(120, {})
        self.evaluate(125); self.evaluate(130)
        self.assertEqual(self.store.incidents()['items'], [])
        self.evaluate(135); active = self.incident()
        self.evaluate(140, samples(100)); self.evaluate(90, samples(90))
        self.assertEqual(self.incident()['id'], active['id'])
        self.assertEqual(self.store.states()[0]['status'], 'unknown')
        self.assertIsNone(self.incident()['resolved_at'])

    def test_process_gap_does_not_complete_pending_or_recovery_duration(self):
        self.save(); self.evaluate(100)
        restarted = AlertStore(self.path); restarted.evaluate(registry(), samples(200), now=200)
        self.assertEqual(restarted.incidents()['items'], [])
        restarted.evaluate(registry(), samples(210), now=210)
        first = restarted.incidents()['items'][0]
        healthy = lambda at: samples(at, memory={'total': 100, 'available': 30})
        restarted.evaluate(registry(), healthy(215), now=215)
        restarted.evaluate(registry(), healthy(300), now=300)
        self.assertIsNone(restarted.incident(first['id'])['resolved_at'])
        restarted.evaluate(registry(), healthy(310), now=310)
        self.assertEqual(restarted.incident(first['id'])['resolved_at'], 310)

    def test_clock_regression_starts_new_sampling_epoch_and_records_actual_recovery_time(self):
        self.save(); self.evaluate(1000); self.evaluate(100)
        self.assertEqual(self.store.states()[0]['reason'], 'clock_regressed')
        self.evaluate(110); self.evaluate(120)
        self.assertEqual(len(self.store.incidents(active_only=True)['items']), 1)
        first = self.incident()
        self.evaluate(10)
        for at in (20, 30): self.evaluate(at, samples(at, memory={'total': 100, 'available': 50}))
        resolved = self.store.incident(first['id'])
        self.assertEqual(resolved['close_reason'], 'recovered')
        self.assertEqual(resolved['resolved_at'], 30)
        events = self.store.alert_events()['items']
        self.assertTrue(any(e['kind'] == 'unknown' and e['payload'].get('reason') == 'clock_regressed' for e in events))
        self.assertEqual([e for e in events if e['kind'] == 'recovered'][0]['at'], 30)

    def test_hysteresis_and_recovery_event_then_new_incident(self):
        self.save(); self.evaluate(100); self.evaluate(110); first = self.incident()
        self.evaluate(115, samples(115, memory={'total': 100, 'available': 15}))
        self.assertIsNone(self.incident()['resolved_at'])
        for at in (120, 130): self.evaluate(at, samples(at, memory={'total': 100, 'available': 30}))
        self.assertEqual(self.store.incidents(active_only=True)['items'], [])
        self.assertEqual(self.store.incident(first['id'])['close_reason'], 'recovered')
        self.evaluate(140); self.evaluate(150)
        self.assertNotEqual(self.incident()['id'], first['id'])
        self.assertEqual([e['kind'] for e in self.store.alert_events()['items']].count('recovered'), 1)

    def test_ack_and_silence_are_versioned_idempotent_tasks_not_recovery(self):
        self.save(); self.evaluate(100); self.evaluate(110); item = self.incident()
        payload = {'incident_id': item['id'], 'expected_version': item['version']}
        task = self.store.perform('operator', 'ack', 'alert_acknowledge', payload, now=111)
        self.assertEqual(self.incident()['acknowledged_by'], 'operator')
        self.assertEqual(self.store.perform('operator', 'ack', 'alert_acknowledge', payload, now=112)['id'], task['id'])
        with self.assertRaises(ValueError): self.store.perform('operator', 'stale', 'alert_silence', dict(payload, seconds=60), now=112)
        item = self.incident()
        self.store.perform('operator', 'quiet', 'alert_silence', {'incident_id': item['id'], 'expected_version': item['version'], 'seconds': 20}, now=112)
        self.assertEqual(self.incident()['silenced_until'], 132)
        self.evaluate(130); self.evaluate(140)
        self.assertIsNone(self.incident()['silenced_until']); self.assertIsNone(self.incident()['resolved_at'])
        kinds = [e['kind'] for e in self.store.alert_events()['items']]
        self.assertEqual(kinds.count('acknowledged'), 1); self.assertEqual(kinds.count('silenced'), 1); self.assertEqual(kinds.count('silence_expired'), 1)

    def test_explicit_unsilence_disable_and_rule_revision_keep_history(self):
        self.save(); self.evaluate(100); self.evaluate(110); item = self.incident()
        self.store.perform('admin', 'quiet', 'alert_silence', {'incident_id': item['id'], 'expected_version': item['version'], 'seconds': 100}, now=111)
        item = self.incident()
        self.store.perform('admin', 'unquiet', 'alert_silence', {'incident_id': item['id'], 'expected_version': item['version'], 'seconds': 0}, now=112)
        self.assertIsNone(self.incident()['silenced_until'])
        self.save(rule(enabled=False), expected=1)
        old = self.store.incident(item['id'])
        self.assertEqual(old['close_reason'], 'disabled'); self.assertEqual(old['rule']['document']['enabled'], True)
        self.evaluate(150); self.assertEqual(self.store.incidents(active_only=True)['items'], [])
        self.assertEqual(self.store.states()[0]['status'], 'disabled')
        self.assertEqual(self.store.rule('pressure', 1)['document'], rule())

    def test_changed_catalog_becomes_unknown_and_does_not_heal_active_incident(self):
        self.save(); self.evaluate(100); self.evaluate(110); first = self.incident()
        changed = registry(); changed['revision'] = 2
        self.evaluate(120, samples(120, memory={'total': 100, 'available': 50}), changed)
        self.assertEqual(self.incident()['id'], first['id'])
        self.assertEqual(self.store.states()[0]['reason'], 'catalog_changed')

    def test_missing_collector_payload_does_not_recover_existing_incident(self):
        self.save(rule('collector_error', for_seconds=0, recover_seconds=0))
        self.evaluate(100, {'n': {'online': False}}); first = self.incident()
        self.evaluate(110, {'n': {'node_id': 'n', 'online': True, 'observed_at': 110}})
        self.assertIsNone(self.store.incident(first['id'])['resolved_at'])
        self.evaluate(120); self.assertEqual(self.store.incident(first['id'])['close_reason'], 'recovered')

    def test_directory_change_after_final_read_is_checked_inside_evaluation_transaction(self):
        self.save(rule(for_seconds=0, recover_seconds=0))
        final_read = registry()
        new_directory = registry(); new_directory.pop('revision')
        RegistryStore(self.path).save(new_directory, 1)
        self.store.evaluate(final_read, samples(100), now=100)
        self.assertEqual(self.store.incidents()['items'], [])
        self.assertEqual(self.store.states()[0]['reason'], 'catalog_changed')

    def test_failure_rolls_back_configuration_task_events_and_shared_keys(self):
        from unittest.mock import patch
        with patch.object(self.store, '_event', side_effect=sqlite3.OperationalError('注入事务失败')):
            with self.assertRaises(sqlite3.Error): self.save(key='rollback')
        self.assertEqual(self.store.rules(), []); self.assertEqual(self.store.list(), [])
        payload = {'rule_id': 'pressure', 'expected_revision': 0, 'catalog_revision': 1, 'document': rule()}
        self.store.withdraw('admin', 'withdrawn', 'alert_rule_save', payload)
        with self.assertRaises(ValueError): self.store.perform('admin', 'withdrawn', 'alert_rule_save', payload)
        self.store.submit('admin', 'collision', 'inspect', {})
        with self.assertRaises(ValueError): self.store.perform('admin', 'collision', 'alert_rule_save', payload)
        self.assertEqual(self.store.rules(), [])

    def test_rule_validation_cas_targets_permissions_fields_and_bounded_queries(self):
        for change in ({'metric': 'shell'}, {'target': 'outside'}, {'threshold': True}, {'threshold': float('nan')},
                       {'clear_threshold': 95}, {'for_seconds': -1}, {'recover_seconds': 86401}, {'enabled': 1}, {'command': 'anything'}):
            with self.subTest(change=change), self.assertRaises(ValueError): self.save(rule(**change))
        self.save()
        with self.assertRaises(ValueError): self.save(expected=0)
        for kwargs in ({'limit': 0}, {'limit': 201}, {'before': True}):
            with self.assertRaises(ValueError): self.store.incidents(**kwargs)
        with self.assertRaises(ValueError): self.store.alert_events(after=-1)
        with self.assertRaises(ValueError): self.store.perform('admin', 'bad', 'alert_silence', {'incident_id': 'missing', 'expected_version': 1, 'seconds': 86401})
        self.assertEqual(self.store.incidents()['items'], [])

    def test_event_cursor_and_incident_pagination_keep_order(self):
        self.save(rule(for_seconds=0, recover_seconds=0))
        self.evaluate(100); self.evaluate(110, samples(110, memory={'total': 100, 'available': 50})); self.evaluate(120)
        newest = self.store.incidents(limit=1)
        oldest = self.store.incidents(limit=1, before=newest['next_before'])
        self.assertNotEqual(newest['items'][0]['id'], oldest['items'][0]['id'])
        self.assertIsNone(oldest['next_before'])
        one = self.store.alert_events(limit=1)
        rest = self.store.alert_events(after=one['next_after'])
        self.assertTrue(all(e['seq'] > one['items'][0]['seq'] for e in rest['items']))


class AlertMeasurementTests(unittest.TestCase):
    def test_all_supported_metrics_have_explicit_units_and_unknown_values(self):
        expected = {'memory_percent': 95, 'disk_free_gib': 4, 'temperature_c': 90,
                    'queue_waiting': 12, 'node_unreachable': 0, 'service_unready': 0, 'collector_error': 0}
        for metric, value in expected.items():
            with self.subTest(metric=metric):
                result = measure(rule(metric), registry(), samples(), now=100)
                self.assertAlmostEqual(result['value'], value); self.assertEqual(result['reason'], 'valid')
        bad = samples(); bad['n']['resources']['gpu']['temperature_c'] = None
        self.assertIsNone(measure(rule('temperature_c'), registry(), bad, now=100)['value'])
        for memory in ({}, {'total': True, 'available': 0}, {'total': 10, 'available': 11}):
            self.assertIsNone(measure(rule(), registry(), samples(memory=memory), now=100)['value'])

    def test_unreachable_and_collection_failures_never_expose_raw_errors(self):
        missing = {'n': {'online': False, 'error': 'secret-token-and-path'}}
        self.assertEqual(measure(rule('node_unreachable'), registry(), missing, now=100)['value'], 1)
        self.assertEqual(measure(rule('collector_error'), registry(), missing, now=100)['value'], 1)
        self.assertNotIn('secret', canonical(measure(rule(), registry(), missing, now=100)))
        bad = samples(); bad['n']['resources']['errors'] = {'gpu': 'secret'}
        self.assertEqual(measure(rule('collector_error'), registry(), bad, now=100)['value'], 1)
        for data in (samples(20), samples(200), samples(node_id='other')):
            self.assertIsNone(measure(rule(), registry(), data, now=100)['value'])

    def test_service_rule_checks_every_member_and_primary_queue(self):
        catalog = registry(); catalog['nodes']['other'] = copy.deepcopy(catalog['nodes']['n'])
        catalog['services']['s']['members']['other'] = 'worker'
        data = samples(); data['other'] = {'node_id': 'other', 'online': True, 'observed_at': 100, 'services': {'worker': {'state': 'stopped', 'ready': False}}}
        self.assertEqual(measure(rule('service_unready'), catalog, data, now=100)['value'], 1)
        self.assertEqual(measure(rule('queue_waiting'), catalog, data, now=100)['value'], 12)
        data['other']['services']['worker']['state'] = 'unknown'
        self.assertIsNone(measure(rule('service_unready'), catalog, data, now=100)['value'])

    def test_queue_count_without_trusted_ready_service_is_unknown(self):
        for state, ready in (('unknown', False), ('running', False), ('stopped', False)):
            for waiting in (0, 100):
                data = samples(); data['n']['services']['engine'].update(state=state, ready=ready, num_requests_waiting=waiting)
                with self.subTest(state=state, waiting=waiting):
                    self.assertIsNone(measure(rule('queue_waiting'), registry(), data, now=100)['value'])

    def test_spark_collection_requires_explicit_fresh_resource_envelope(self):
        for resources in (None, [], {}, {'errors': False, 'sampled_at': 100}, {'errors': {}, 'sampled_at': 1}, {'errors': {}, 'sampled_at': 200}):
            with self.subTest(resources=resources):
                self.assertEqual(measure(rule('collector_error'), registry(), samples(resources=resources), now=100)['value'], 1)
        data = registry(); data['nodes']['n']['role'] = 'integration'
        self.assertEqual(measure(rule('collector_error'), data, samples(resources=None), now=100)['value'], 0)
