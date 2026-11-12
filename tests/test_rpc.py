"""固定 RPC、服务端角色和观察模式的行为合约。"""
import os
import tempfile
import unittest
from pathlib import Path
from controller.rpc import Principal, RPCService
from test_modes import mode, catalog
from test_registry import document


class RPCServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.service = RPCService(Path(self.tmp.name), snapshot=catalog)
        self.admin = Principal('uid:501', 'admin')
        self.viewer = Principal('uid:502', 'viewer')

    def call(self, method, params=None, principal=None):
        return self.service.handle({'version': 1, 'id': 'req1', 'method': method, 'params': params or {}}, principal or self.admin)

    def test_version_and_capabilities_are_explicit(self):
        result = self.call('system.capabilities')['result']
        self.assertEqual(result['protocol_version'], 1)
        self.assertFalse(result['execute_modes'])
        self.assertTrue(result['author_modes'])

    def test_inventory_is_readonly_registered_scope_and_does_not_create_tasks(self):
        self.assertEqual(self.call('inventory.get')['result'],{'registry_revision':None,'nodes':{}})
        saved=self.service.registry.save(document(),0); calls=[]
        class Reader:
            def inventory(self,nodes):
                calls.append(list(nodes)); return {node:{'node_id':node,'online':False,'error':'unavailable'} for node in nodes}
        self.service.fleet=Reader(); self.service.read_only=True
        result=self.call('inventory.get',principal=self.viewer)
        self.assertTrue(result['ok'],result); self.assertEqual(result['result']['registry_revision'],saved['revision'])
        self.assertEqual(calls,[list(saved['nodes'])]); self.assertEqual(self.service.tasks.list(),[])
        self.assertFalse(self.call('inventory.get',{'nodes':['outside']})['ok'])
        self.assertTrue(self.call('system.capabilities')['result']['model_inventory'])

    def test_arbitrary_method_and_client_identity_are_rejected(self):
        self.assertEqual(self.call('shell.exec', {'command': 'touch forbidden'})['error']['code'], 'invalid_request')
        result = self.service.handle({'version': 1, 'id': 'r', 'method': 'modes.list', 'params': {}, 'role': 'admin'}, self.viewer)
        self.assertEqual(result['error']['code'], 'invalid_request')

    def test_viewer_can_read_but_not_create_or_submit(self):
        self.assertEqual(self.call('modes.list', principal=self.viewer)['result'], [])
        for method, params in [('modes.save', {'document': mode()}), ('tasks.submit', {'key': 'k', 'action': 'inspect', 'payload': {}})]:
            self.assertEqual(self.call(method, params, self.viewer)['error']['code'], 'forbidden')
        self.assertEqual(self.service.modes.list(), [])

    def test_fourth_mode_revision_clone_and_archive_over_rpc(self):
        items = [self.call('modes.save', {'document': mode(str(i))})['result'] for i in range(4)]
        first = items[0]
        second = self.call('modes.save', {'document': mode('编辑'), 'mode_id': first['id'], 'expected_revision': 1})['result']
        self.assertEqual(second['revision'], 2)
        self.assertEqual(self.call('modes.get', {'mode_id': first['id'], 'revision': 1})['result']['name'], '0')
        clone = self.call('modes.clone', {'mode_id': first['id'], 'revision': 1, 'name': '副本'})['result']
        self.assertNotEqual(clone['id'], first['id'])
        self.call('modes.archive', {'mode_id': clone['id']})
        self.assertEqual(len(self.call('modes.list')['result']), 4)

    def test_preflight_has_no_task_or_device_side_effect(self):
        item = self.call('modes.save', {'document': mode()})['result']
        plan = self.call('modes.preflight', {'mode_id': item['id'], 'revision': 1})['result']
        self.assertEqual(plan['steps'][0]['service'], 'chat2')
        self.assertEqual(self.call('tasks.list')['result'], [])

    def test_mode_execution_is_server_disabled_during_authoring(self):
        item = self.call('modes.save', {'document': mode()})['result']
        result = self.call('tasks.submit', {'key': 'k', 'action': 'apply_mode', 'payload': {'mode_id': item['id'], 'revision': 1}})
        self.assertEqual(result['error']['code'], 'unsupported')
        self.assertEqual(self.call('tasks.list')['result'], [])

    def test_inspection_task_uses_authenticated_identity_and_persists(self):
        task = self.call('tasks.submit', {'key': 'k', 'action': 'inspect', 'payload': {}})['result']
        self.assertEqual(task['actor'], 'uid:501')
        again = self.call('tasks.submit', {'key': 'k', 'action': 'inspect', 'payload': {}})['result']
        self.assertEqual(task['id'], again['id'])
        self.assertEqual(len(self.call('tasks.events', {'task_id': task['id'], 'after': 0})['result']), 1)

    def test_lost_submission_can_be_found_by_same_authenticated_key_when_writes_are_disabled(self):
        task = self.call('tasks.submit', {'key': 'lost-ack', 'action': 'inspect', 'payload': {}})['result']
        self.service.read_only = True
        found = self.call('tasks.find', {'key': 'lost-ack'})
        self.assertTrue(found['ok'], found); self.assertEqual(found['result']['task']['id'], task['id'])
        self.assertIsNone(self.call('tasks.find', {'key': 'missing'})['result']['task'])
        self.assertIsNone(self.call('tasks.find', {'key': 'lost-ack'}, self.viewer)['result']['task'])
        self.assertFalse(self.call('tasks.find', {'key': 'lost-ack', 'actor': self.admin.identity})['ok'])
        self.assertEqual(len(self.service.tasks.list()), 1)

    def test_unaccepted_mode_request_can_be_withdrawn_without_enabling_execution(self):
        item = self.service.modes.save(mode()); payload = {'mode_id': item['id'], 'revision': 1, 'control_generation': 'owner-one'}
        request = {'key': 'uncertain', 'action': 'apply_mode', 'payload': payload}
        result = self.call('tasks.withdraw', request)
        self.assertTrue(result['ok'], result); self.assertTrue(result['result']['withdrawn'])
        self.assertEqual(self.service.tasks.list(), [])
        self.assertFalse(self.call('tasks.withdraw', request, self.viewer)['ok'])
        self.assertFalse(self.call('tasks.withdraw', dict(request, actor=self.admin.identity))['ok'])
        self.service.mode_adapter_factory = lambda task_id: None
        self.assertFalse(self.call('tasks.submit', request)['ok']); self.assertEqual(self.service.tasks.list(), [])

    def test_observer_server_rejects_admin_writes(self):
        service = RPCService(Path(self.tmp.name), snapshot=catalog, read_only=True)
        result = service.handle({'version': 1, 'id': 'r', 'method': 'modes.save', 'params': {'document': mode()}}, self.admin)
        self.assertEqual(result['error']['code'], 'forbidden')

    def test_invalid_version_and_parameters_do_not_leak_tracebacks(self):
        result = self.service.handle({'version': 99, 'id': 'r', 'method': 'modes.list', 'params': {}}, self.admin)
        self.assertEqual(result['error']['code'], 'protocol_mismatch')
        self.assertEqual(self.call('modes.get', {'mode_id': 'missing', 'revision': True})['error']['code'], 'invalid_request')
        self.assertNotIn('Traceback', str(result))

    def test_registered_modes_require_explicit_current_catalog_revision(self):
        saved = self.call('registry.save', {'document': document(), 'expected_revision': 0})
        self.assertTrue(saved['ok'], saved)
        self.assertEqual(saved['result']['revision'], 1)
        self.assertFalse(self.call('modes.save', {'document': mode()})['ok'])
        item = self.call('modes.save', {'document': mode(), 'catalog_revision': 1})['result']
        self.assertEqual(item['catalog_revision'], 1)
        self.call('registry.save', {'document': document(), 'expected_revision': 1})
        self.assertFalse(self.call('modes.save', {'document': mode(), 'catalog_revision': 1})['ok'])
        edited = self.call('modes.save', {'document': mode('调整'), 'mode_id': item['id'], 'expected_revision': 1, 'catalog_revision': 2})['result']
        self.assertEqual(edited['revision'], 2)
        self.assertEqual(edited['catalog_revision'], 2)
        self.assertEqual(self.call('modes.get', {'mode_id': item['id'], 'revision': 1})['result']['catalog_revision'], 1)

    def test_registry_reads_and_authorization_and_stale_edits(self):
        params = {'document': document(), 'expected_revision': 0}
        for role in ('viewer', 'operator'):
            self.assertEqual(self.call('registry.save', params, Principal('uid:502', role))['error']['code'], 'forbidden')
        self.assertTrue(self.call('registry.save', params)['ok'])
        self.assertEqual(self.call('registry.get', principal=self.viewer)['result']['document']['revision'], 1)
        self.assertFalse(self.call('registry.save', params)['ok'])
        service = RPCService(Path(self.tmp.name), read_only=True)
        result = service.handle({'version': 1, 'id': 'r', 'method': 'registry.save', 'params': params}, self.admin)
        self.assertEqual(result['error']['code'], 'forbidden')

    def test_registered_catalog_without_observation_keeps_state_unknown(self):
        service = RPCService(Path(self.tmp.name))
        self.service = service
        self.assertTrue(self.call('registry.save', {'document': document(), 'expected_revision': 0})['ok'])
        result = self.call('catalog.get')['result']
        self.assertEqual(result['registry_revision'], 1)
        self.assertEqual(result['services']['pair']['state'], 'unknown')
        self.assertIsNone(result['nodes']['n1']['sampled_at'])
        self.assertIsNone(result['services']['pair']['allocations']['n2'])
