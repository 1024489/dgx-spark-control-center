"""权重清单与本地摘要不得越过登记挂载，也不能把配置摘要当作权重。"""
import copy
import fcntl
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agents.model_inventory import model_files
from agents.weight_files import build_manifest, hash_weight_file, hash_busy, reader_lease
from agents import weight_files


class WeightFilesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve(); self.mount = self.root/'models'; self.model = self.mount/'current'; self.model.mkdir(parents=True)
        self.model.joinpath('config.json').write_text('{"model_type":"test"}')
        self.model.joinpath('model.safetensors').write_bytes(b'local-test-weights')
        self.asset = {'identity_matches': True, 'container_id': 'c'*64, 'image_id': 'sha256:'+'a'*64, 'container_config_sha256': 'b'*64,
                      'source_model_path': str(self.model), 'model_mount': {'source': str(self.mount), 'destination': '/models', 'read_only': True}}
        self.asset['model_files'] = model_files(self.asset)
        self.state = self.root/'state'

    def sharded(self):
        self.model.joinpath('model.safetensors').unlink()
        self.model.joinpath('part-1.safetensors').write_bytes(b'first-weight-shard')
        self.model.joinpath('part-2.safetensors').write_bytes(b'second-weight-shard')
        self.model.joinpath('model.safetensors.index.json').write_text(json.dumps({'metadata': {'private': 'must-not-return'},
            'weight_map': {'private.tensor.one': 'part-1.safetensors', 'private.tensor.two': 'part-2.safetensors'}}))

    def test_single_file_manifest_and_hash_are_distinct_from_configuration_digest(self):
        manifest = build_manifest(self.asset)
        self.assertEqual(manifest['format'], 'safetensors_single'); self.assertEqual(len(manifest['files']), 1)
        self.assertEqual(manifest['total_bytes'], len(b'local-test-weights')); self.assertFalse(manifest['weights_verified'])
        result = hash_weight_file(self.asset, manifest['manifest_sha256'], 0, self.state)
        self.assertEqual(result['sha256'], hashlib.sha256(b'local-test-weights').hexdigest())
        self.assertNotEqual(result['sha256'], self.asset['model_files']['config_sha256'])
        self.assertEqual(result['bytes_hashed'], manifest['total_bytes']); self.assertFalse(result['trusted_source'])
        self.assertFalse(hash_busy(self.state))

    def test_sharded_index_binds_all_files_without_exposing_tensor_names_or_metadata(self):
        self.sharded(); manifest = build_manifest(self.asset)
        self.assertEqual(manifest['format'], 'safetensors_sharded')
        self.assertEqual([item['name'] for item in manifest['files']], ['part-1.safetensors', 'part-2.safetensors'])
        self.assertEqual(manifest['index']['tensor_count'], 2)
        self.assertNotIn('private.tensor', str(manifest)); self.assertNotIn('must-not-return', str(manifest))

    def test_missing_unindexed_or_additional_weight_file_is_not_complete(self):
        self.sharded(); self.model.joinpath('part-2.safetensors').unlink()
        with self.assertRaises(ValueError): build_manifest(self.asset)
        self.model.joinpath('part-2.safetensors').write_bytes(b'second'); self.model.joinpath('extra.safetensors').write_bytes(b'extra')
        with self.assertRaises(ValueError): build_manifest(self.asset)
        self.model.joinpath('extra.safetensors').unlink(); self.model.joinpath('model.safetensors.index.json').unlink()
        with self.assertRaises(ValueError): build_manifest(self.asset)

    def test_index_paths_and_unknown_formats_are_not_guessed(self):
        self.sharded()
        for name in ('../outside.safetensors', '/outside.safetensors', 'nested/part.safetensors'):
            self.model.joinpath('model.safetensors.index.json').write_text(json.dumps({'weight_map': {'key': name}}))
            with self.subTest(name=name), self.assertRaises(ValueError): build_manifest(self.asset)
        self.model.joinpath('model.safetensors.index.json').unlink()
        for path in self.model.glob('*.safetensors'): path.unlink()
        self.model.joinpath('model.gguf').write_bytes(b'not-supported')
        with self.assertRaises(ValueError): build_manifest(self.asset)

    def test_weight_symlinks_are_limited_to_the_registered_mount(self):
        weight = self.model/'model.safetensors'; weight.unlink()
        outside = self.root/'outside.safetensors'; outside.write_bytes(b'do-not-read'); weight.symlink_to(outside)
        with self.assertRaises(ValueError): build_manifest(self.asset)
        weight.unlink(); blob = self.mount/'blob'; blob.write_bytes(b'allowed-blob'); weight.symlink_to(blob)
        manifest = build_manifest(self.asset)
        self.assertEqual(hash_weight_file(self.asset, manifest['manifest_sha256'], 0, self.state)['sha256'], hashlib.sha256(b'allowed-blob').hexdigest())

    def test_nonregular_weights_and_oversized_index_are_rejected(self):
        weight = self.model/'model.safetensors'; weight.unlink(); os.mkfifo(weight)
        with self.assertRaises(ValueError): build_manifest(self.asset)
        weight.unlink(); self.sharded_without_single()
        self.model.joinpath('model.safetensors.index.json').write_bytes(b' '*(16*1024*1024+1))
        with self.assertRaises(ValueError): build_manifest(self.asset)

    def sharded_without_single(self):
        self.model.joinpath('part-1.safetensors').write_bytes(b'first')

    def test_unverified_or_changed_configuration_prevents_weight_access(self):
        unverified = copy.deepcopy(self.asset); unverified['identity_matches'] = False
        with self.assertRaises(ValueError): build_manifest(unverified)
        self.model.joinpath('config.json').write_text('{"model_type":"changed"}')
        with self.assertRaises(ValueError): build_manifest(self.asset)

    def test_manifest_change_and_invalid_slot_prevent_hashing(self):
        manifest = build_manifest(self.asset)
        for slot in (-1, 1, True):
            with self.subTest(slot=slot), self.assertRaises(ValueError): hash_weight_file(self.asset, manifest['manifest_sha256'], slot, self.state)
        self.model.joinpath('model.safetensors').write_bytes(b'new-weights')
        with self.assertRaises(ValueError): hash_weight_file(self.asset, manifest['manifest_sha256'], 0, self.state)

    def test_changes_during_read_do_not_publish_a_digest(self):
        manifest = build_manifest(self.asset); read = os.read; changed = [False]
        def mutate(fd, count):
            data = read(fd, count)
            if data and not changed[0]:
                changed[0] = True; self.model.joinpath('model.safetensors').write_bytes(b'changed-after-open')
            return data
        with patch.object(os, 'read', side_effect=mutate), self.assertRaises(ValueError):
            hash_weight_file(self.asset, manifest['manifest_sha256'], 0, self.state)
        self.assertFalse(hash_busy(self.state))

    def test_deadline_and_hash_lock_failure_do_not_look_complete(self):
        manifest = build_manifest(self.asset); times = iter([0, 181])
        with self.assertRaises(ValueError): hash_weight_file(self.asset, manifest['manifest_sha256'], 0, self.state, clock=lambda: next(times))
        self.assertFalse(hash_busy(self.state))
        self.state.joinpath('weights.hash.lock').unlink(); self.state.joinpath('weights.hash.lock').symlink_to(self.root/'foreign')
        with self.assertRaises(ValueError): hash_busy(self.state)

    def test_live_kernel_lock_blocks_a_second_hash_without_reading_content(self):
        manifest = build_manifest(self.asset); self.state.mkdir(mode=0o700)
        descriptor = os.open(self.state/'weights.hash.lock', os.O_CREAT|os.O_RDWR, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX|fcntl.LOCK_NB)
            self.assertTrue(hash_busy(self.state))
            with patch.object(os, 'read', side_effect=AssertionError('另一个读取不能开始')), self.assertRaises(ValueError):
                hash_weight_file(self.asset, manifest['manifest_sha256'], 0, self.state)
        finally: os.close(descriptor)
        self.assertFalse(hash_busy(self.state))

    def test_content_reader_applies_a_finite_io_rate_budget(self):
        manifest = build_manifest(self.asset); pauses = []
        result = hash_weight_file(self.asset, manifest['manifest_sha256'], 0, self.state, clock=lambda: 0, pause=pauses.append)
        self.assertEqual(result['bytes_hashed'], manifest['total_bytes']); self.assertGreater(sum(pauses), 0)

    def test_replaced_index_path_does_not_return_old_inode_as_current_manifest(self):
        self.sharded(); original = weight_files.open_model_config; changed = [False]
        def replace(root, candidate):
            descriptor = original(root, candidate)
            if candidate.name == 'model.safetensors.index.json' and not changed[0]:
                changed[0] = True; replacement = self.model/'replacement'; replacement.write_bytes(candidate.read_bytes()); os.replace(replacement, candidate)
            return descriptor
        with patch.object(weight_files, 'open_model_config', side_effect=replace), self.assertRaises(ValueError): build_manifest(self.asset)

    def test_index_replacement_after_its_stream_closed_is_detected_before_manifest_return(self):
        self.sharded(); original = weight_files.anchor; calls = [0]
        def replace(asset):
            calls[0] += 1
            if calls[0] == 2:
                index = self.model/'model.safetensors.index.json'; replacement = self.model/'replacement'
                replacement.write_bytes(index.read_bytes()); os.replace(replacement, index)
            return original(asset)
        with patch.object(weight_files, 'anchor', side_effect=replace), self.assertRaises(ValueError): build_manifest(self.asset)

    def test_active_hash_reader_prevents_component_installation_lock(self):
        with reader_lease(self.root):
            path = self.root/'.local/share/sparkmanager-node/install.lock'; descriptor = os.open(path,os.O_RDWR)
            try:
                with self.assertRaises(BlockingIOError): fcntl.flock(descriptor,fcntl.LOCK_EX|fcntl.LOCK_NB)
            finally: os.close(descriptor)

    def test_hash_kernel_lock_covers_manifest_preparation_before_any_content_read(self):
        manifest=build_manifest(self.asset); original=weight_files.build_manifest; observations=[]
        def collect(asset):
            observations.append(hash_busy(self.state)); return original(asset)
        with patch.object(weight_files,'build_manifest',side_effect=collect):
            hash_weight_file(self.asset,manifest['manifest_sha256'],0,self.state)
        self.assertTrue(all(observations))

    def test_settle_fences_a_late_request_and_busy_does_not_claim_it_is_closed(self):
        request='a'*64
        with weight_files.hash_request(self.state,request):
            self.assertTrue(weight_files.settle_request(self.state,request))
        self.assertFalse(weight_files.settle_request(self.state,request))
        with self.assertRaises(ValueError):
            with weight_files.hash_request(self.state,request): self.fail('已关闭的晚到请求不能读取')
        self.assertFalse(hash_busy(self.state))
        for token in ('../outside','a'*63,True):
            with self.subTest(token=token), self.assertRaises(ValueError): weight_files.settle_request(self.state,token)
