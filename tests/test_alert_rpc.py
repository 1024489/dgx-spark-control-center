"""告警查询只读，管理动作走认证任务，后台判定独立于客户端和长任务。"""
import copy
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path

from controller.rpc import Principal, RPCService
from controller.daemon import ControllerServer, rpc_exchange
from test_alerts import registry, rule, samples


class AlertRPCTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.service = RPCService(Path(self.tmp.name))
        document = registry(); document.pop('revision'); self.service.registry.save(document, 0)
        self.admin, self.operator, self.viewer = Principal('admin', 'admin'), Principal('operator', 'operator'), Principal('viewer', 'viewer')

    def call(self, method, params=None, actor=None):
        return self.service.handle({'version': 1, 'id': 'request', 'method': method, 'params': {} if params is None else params}, actor or self.admin)

    def request(self, **changes):
        payload = {'rule_id': 'pressure', 'expected_revision': 0, 'catalog_revision': 1, 'document': rule(for_seconds=0, recover_seconds=0)}
        payload.update(changes)
        return {'key': 'rule-key', 'action': 'alert_rule_save', 'payload': payload}

    def test_capabilities_and_readonly_queries_are_explicit(self):
        for actor, expected in ((self.admin, ['alert_acknowledge', 'alert_rule_save', 'alert_silence']),
                                (self.operator, ['alert_acknowledge', 'alert_silence']), (self.viewer, [])):
            caps = self.call('system.capabilities', actor=actor)['result']
            self.assertTrue(caps.get('alerts')); self.assertEqual(caps['alert_task_actions'], expected)
            self.assertTrue(self.call('alerts.rules', actor=actor)['ok'])
            self.assertEqual(self.call('alerts.list', actor=actor)['result']['items'], [])
        self.service.read_only = True
        self.assertEqual(self.call('system.capabilities')['result']['alert_task_actions'], [])
        self.assertTrue(self.call('alerts.states')['ok'])

    def test_rule_write_authentication_replay_result_and_withdrawal(self):
        request = self.request()
        for actor in (self.operator, self.viewer): self.assertEqual(self.call('tasks.submit', request, actor)['error']['code'], 'forbidden')
        task = self.call('tasks.submit', request); self.assertTrue(task['ok'], task)
        self.assertEqual(task['result']['actor'], self.admin.identity)
        self.assertEqual(self.call('tasks.submit', request)['result']['id'], task['result']['id'])
        self.assertEqual(self.call('tasks.result', {'task_id': task['result']['id']})['result']['alert']['after']['revision'], 1)
        self.assertEqual(len(self.call('alerts.rules')['result']), 1)
        request = self.request(rule_id='withdrawn'); request['key'] = 'withdrawn'
        self.assertTrue(self.call('tasks.withdraw', request)['result']['withdrawn'])
        self.assertFalse(self.call('tasks.submit', request)['ok'])
        self.assertEqual(len(self.service.tasks.list()), 1)

    def test_confirm_and_silence_use_operator_identity_but_viewer_cannot_write(self):
        self.assertTrue(self.call('tasks.submit', self.request())['ok'])
        self.service.alerts.evaluate(registry(), samples(100), now=100)
        item = self.call('alerts.list', {'active_only': True})['result']['items'][0]
        params = {'key': 'ack', 'action': 'alert_acknowledge', 'payload': {'incident_id': item['id'], 'expected_version': item['version']}}
        self.assertEqual(self.call('tasks.submit', params, self.viewer)['error']['code'], 'forbidden')
        task = self.call('tasks.submit', params, self.operator); self.assertTrue(task['ok'], task)
        item = self.call('alerts.get', {'incident_id': item['id']}, self.viewer)['result']
        self.assertEqual(item['acknowledged_by'], 'operator')
        params = {'key': 'silence', 'action': 'alert_silence', 'payload': {'incident_id': item['id'], 'expected_version': item['version'], 'seconds': 60}}
        self.assertTrue(self.call('tasks.submit', params, self.operator)['ok'])
        self.service.read_only = True
        self.assertEqual(self.call('tasks.withdraw', params, self.operator)['error']['code'], 'forbidden')
        self.assertTrue(self.call('alerts.events', {'incident_id': item['id']}, self.viewer)['ok'])

    def test_rpc_rejects_unknown_fields_targets_and_unbounded_reads(self):
        for params in ({'limit': 201}, {'before': True}, {'active_only': 1}, {'actor': 'forged'}): self.assertFalse(self.call('alerts.list', params)['ok'])
        self.assertFalse(self.call('alerts.rules', {'path': '/outside'})['ok'])
        self.assertFalse(self.call('alerts.get', {'incident_id': 'missing'})['ok'])
        self.assertFalse(self.call('alerts.events', {'after': -1})['ok'])
        request = self.request(); request['payload']['actor'] = 'forged'
        self.assertFalse(self.call('tasks.submit', request)['ok']); self.assertEqual(self.service.tasks.list(), [])

    def test_poller_samples_only_enabled_current_targets_and_rechecks_catalog(self):
        request = self.request(); self.assertTrue(self.call('tasks.submit', request)['ok'])
        calls = []; service = self.service
        class Reader:
            def collect(self, nodes):
                calls.append(list(nodes)); return samples(100)
        service.fleet = Reader(); service.poll_alerts(now=100)
        self.assertEqual(calls, [['n']]); self.assertEqual(len(service.alerts.incidents()['items']), 1)
        document = copy.deepcopy(request['payload']); document['expected_revision'] = 1; document['document']['enabled'] = False
        self.assertTrue(self.call('tasks.submit', {'key': 'disable', 'action': 'alert_rule_save', 'payload': document})['ok'])
        service.poll_alerts(now=110); self.assertEqual(calls, [['n']])
        document['expected_revision'] = 2; document['document']['enabled'] = True
        self.assertTrue(self.call('tasks.submit', {'key': 'enable', 'action': 'alert_rule_save', 'payload': document})['ok'])
        class DriftReader:
            def collect(self, nodes):
                data = registry(); data.pop('revision'); service.registry.save(data, 1)
                return samples(120)
        service.fleet = DriftReader(); service.poll_alerts(now=120)
        self.assertEqual(service.alerts.states()[0]['reason'], 'catalog_changed')
        self.assertEqual(service.alerts.incidents(active_only=True)['items'], [])

    def test_rule_added_during_collection_is_not_mistaken_for_failed_sampling(self):
        data = registry(); data.pop('revision'); data['nodes']['other'] = copy.deepcopy(data['nodes']['n'])
        self.service.registry.save(data, 1)
        self.assertTrue(self.call('tasks.submit', self.request(catalog_revision=2))['ok'])
        entered, release = threading.Event(), threading.Event()
        class Reader:
            def collect(self, nodes):
                entered.set(); release.wait(3)
                return samples(100)
        self.service.fleet = Reader()
        thread = threading.Thread(target=lambda: self.service.poll_alerts(now=100))
        thread.start(); self.addCleanup(lambda: (release.set(), thread.join(3)))
        self.assertTrue(entered.wait(2))
        request = self.request(rule_id='other-errors', catalog_revision=2,
                               document=rule('collector_error', target='other', for_seconds=0))
        request['key'] = 'other-rule'
        self.assertTrue(self.call('tasks.submit', request)['ok'])
        release.set(); thread.join(3); self.assertFalse(thread.is_alive())
        incidents = self.service.alerts.incidents()['items']
        self.assertFalse(any(item['rule_id'] == 'other-errors' for item in incidents))
        state = next(item for item in self.service.alerts.states() if item['rule_id'] == 'other-errors')
        self.assertEqual(state['status'], 'unknown')
        self.assertEqual(state['reason'], 'rule_changed_during_collection')


class AlertDaemonTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='sa-', dir='/tmp'); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.block = threading.Event(); self.release = threading.Event()
        self.service = RPCService(self.root)
        document = registry(); document.pop('revision'); self.service.registry.save(document, 0)
        self.calls = []
        owner = self
        class Reader:
            def collect(self, nodes):
                owner.calls.append(list(nodes))
                if owner.block.is_set(): owner.release.wait(3)
                return samples(time.time())
        self.service.fleet = Reader()
        self.server = ControllerServer(self.root, self.service)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True); self.thread.start()
        self.addCleanup(self.stop)

    def stop(self):
        self.release.set(); self.server.shutdown(); self.thread.join(3)

    def call(self, method, params=None):
        return rpc_exchange(self.root/'control.sock', {'version': 1, 'id': 'r', 'method': method, 'params': params or {}})

    def save(self):
        return self.call('tasks.submit', {'key': 'rule', 'action': 'alert_rule_save', 'payload': {
            'rule_id': 'pressure', 'expected_revision': 0, 'catalog_revision': 1, 'document': rule(for_seconds=0)}})

    def wait_incident(self):
        deadline = time.monotonic()+3
        while time.monotonic() < deadline:
            result = self.call('alerts.list')
            if result.get('ok') and result['result']['items']: return result['result']['items'][0]
            time.sleep(.02)
        self.fail('后台告警未在客户端退出后生成')

    def test_background_after_disconnect_persists_and_stops_with_daemon(self):
        self.assertTrue(self.save()['ok']); first = self.wait_incident()
        self.assertEqual(first['rule']['document']['name'], rule()['name'])
        self.assertEqual(self.call('system.capabilities')['result']['alert_monitor']['status'], 'ready')
        self.stop()
        self.assertFalse(self.server.alert_worker.is_alive())
        self.service = RPCService(self.root)
        self.server = ControllerServer(self.root, self.service)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True); self.thread.start()
        self.assertEqual(self.call('alerts.get', {'incident_id': first['id']})['result']['id'], first['id'])

    def test_slow_alert_sampling_does_not_block_task_worker_or_rpc(self):
        self.block.set(); self.assertTrue(self.save()['ok'])
        deadline = time.monotonic()+2
        while not self.calls and time.monotonic() < deadline: time.sleep(.01)
        self.assertTrue(self.calls)
        self.service.inspector = lambda: {'healthy': True}
        response = self.call('tasks.submit', {'key': 'inspect', 'action': 'inspect', 'payload': {}})
        self.assertTrue(response['ok'], response)
        deadline = time.monotonic()+1
        while time.monotonic() < deadline:
            task = self.call('tasks.get', {'task_id': response['result']['id']})['result']
            if task['status'] == 'succeeded': break
            time.sleep(.02)
        self.assertEqual(task['status'], 'succeeded'); self.assertFalse(self.release.is_set())
