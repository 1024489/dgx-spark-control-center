"""配方来源必须绑定服务器登记修订及每个真实参与节点。"""
import copy
import unittest

from core.model_sources import resolve_model_source
from test_registry import document


def inventory_asset(binding, container_id='c'*64):
    return {'bindings': [binding], 'identity_matches': True, 'exists': True, 'state': 'stopped',
            'container_id': container_id, 'image_id': 'sha256:'+'a'*64, 'container_config_sha256': 'b'*64,
            'parameters': {'model': '/models/actual', 'max_model_len': 65536, 'gpu_memory_utilization': .7},
            'source_model_path': '/registered/models/actual', 'model_mount': {'source': '/registered/models', 'destination': '/models', 'read_only': True},
            'model_files': {'status': 'read', 'origin': 'host_model_config', 'weights_verified': False,
                            'resolved_model_path': '/registered/models/actual', 'config_sha256': 'd'*64,
                            'file_identity': {'device': 1, 'inode': 2, 'size': 100, 'mtime_ns': 1000}}}


def source_nodes():
    return {node: {'node_id': node, 'online': True, 'observed_at': 100, 'supported': True, 'complete': True,
                   'assets': {'opaque-chat': inventory_asset('qwen'), 'opaque-pair': inventory_asset('deepseek', 'e'*64)}}
            for node in ('n1', 'n2')}


class ModelSourceTests(unittest.TestCase):
    def setUp(self):
        self.registry = dict(document(), revision=3); self.nodes = source_nodes()

    def resolve(self, service='chat1'):
        return resolve_model_source(self.registry, self.nodes, service, now=101)

    def test_source_uses_registered_binding_and_freezes_identity_without_granting_deployment(self):
        value = self.resolve(); member = value['members']['n1']
        self.assertEqual(value['registry_revision'], 3); self.assertEqual(value['service_id'], 'chat1')
        self.assertEqual(member['container'], 'opaque-chat'); self.assertEqual(member['binding'], 'qwen')
        self.assertEqual(member['container_config_sha256'], 'b'*64)
        self.assertEqual(member['model']['config_sha256'], 'd'*64)
        self.assertFalse(value['weights_verified']); self.assertFalse(value['deployable'])
        self.assertEqual(len(value['fingerprint']), 64)

    def test_distributed_source_requires_every_exact_participant(self):
        value = self.resolve('pair')
        self.assertEqual(set(value['members']), {'n1', 'n2'})
        del self.nodes['n2']
        with self.assertRaises(ValueError): self.resolve('pair')

    def test_unregistered_or_observe_driver_cannot_be_used_as_model_recipe(self):
        with self.assertRaises(ValueError): self.resolve('outside')
        self.registry['services']['chat1']['driver'] = 'observe'
        with self.assertRaises(ValueError): self.resolve()

    def test_offline_wrong_identity_and_stale_samples_are_rejected(self):
        original = copy.deepcopy(self.nodes['n1'])
        for changed in ({'online': False}, {'node_id': 'n2'}, {'supported': False},
                        {'observed_at': 60}, {'observed_at': 120}, {'observed_at': True}):
            with self.subTest(changed=changed):
                self.nodes['n1'] = dict(copy.deepcopy(original), **changed)
                with self.assertRaises(ValueError): self.resolve()

    def test_missing_ambiguous_or_unverified_asset_never_resolves_by_name(self):
        original = copy.deepcopy(self.nodes['n1']['assets'])
        for changed in ({'bindings': []}, {'bindings': 'qwen'}, {'identity_matches': False},
                        {'exists': False}, {'state': 'unknown'}, {'container_config_sha256': None}):
            with self.subTest(changed=changed):
                self.nodes['n1']['assets'] = copy.deepcopy(original)
                self.nodes['n1']['assets']['opaque-chat'].update(changed)
                with self.assertRaises(ValueError): self.resolve()
        self.nodes['n1']['assets'] = original
        self.nodes['n1']['assets']['another-chat'] = inventory_asset('qwen')
        with self.assertRaises(ValueError): self.resolve()

    def test_model_configuration_must_be_real_and_validated_separately_from_weights(self):
        original = copy.deepcopy(self.nodes['n1']['assets']['opaque-chat']['model_files'])
        for changed in ({'status': 'unavailable'}, {'origin': 'client'}, {'config_sha256': 'short'},
                        {'resolved_model_path': 'relative'}, {'file_identity': {'size': 0}}):
            with self.subTest(changed=changed):
                self.nodes['n1']['assets']['opaque-chat']['model_files'] = dict(original, **changed)
                with self.assertRaises(ValueError): self.resolve()

    def test_fingerprint_is_stable_across_reads_and_changes_with_deployment_configuration(self):
        before = self.resolve()['fingerprint']; self.nodes['n1']['observed_at'] = 101
        self.assertEqual(self.resolve()['fingerprint'], before)
        self.nodes['n1']['assets']['opaque-chat']['parameters']['max_model_len'] = 32768
        self.assertNotEqual(self.resolve()['fingerprint'], before)

    def test_protection_and_projection_come_from_server_and_ignore_unrelated_partial_asset(self):
        self.registry['services']['chat1']['protected'] = True
        self.nodes['n1']['complete'] = False
        self.nodes['n1']['assets']['opaque-chat']['parameters']['api_key'] = 'must-not-return'
        self.nodes['n1']['assets']['opaque-chat']['Env'] = ['TOKEN=must-not-return']
        self.nodes['n1']['assets']['opaque-chat']['model_files']['weights_verified'] = True
        before = copy.deepcopy(self.nodes)
        value = self.resolve()
        self.assertTrue(value['protected']); self.assertFalse(value['weights_verified']); self.assertFalse(value['deployable'])
        self.assertNotIn('must-not-return', str(value)); self.assertEqual(self.nodes, before)
