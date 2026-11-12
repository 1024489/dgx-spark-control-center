"""只在已登记模型挂载内读取固定配置，配置摘要不充当权重校验。"""
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from agents import model_inventory as inventory


class ModelFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name).resolve(); self.mount=self.root/'models'; self.model=self.mount/'example'
        self.model.mkdir(parents=True)
        self.config=self.model/'config.json'
        self.document={'model_type':'qwen3_5_moe','architectures':['Qwen3_5MoeForCausalLM'],'torch_dtype':'bfloat16',
            'max_position_embeddings':262144,'_commit_hash':'a'*40,'hidden_size':4096,
            'quantization_config':{'quant_method':'modelopt','quant_algo':'NVFP4','bits':4,'group_size':16,'private':'must-not-return'},
            'token':'must-not-return','auto_map':{'AutoModel':'must-not-execute'}}
        self.config.write_text(json.dumps(self.document))
        self.asset={'identity_matches':True,'source_model_path':str(self.model),'model_mount':{'source':str(self.mount),'destination':'/models','read_only':True}}

    def read(self): return inventory.model_files(self.asset)

    def test_filtered_host_model_configuration_has_exact_config_identity_without_claiming_weights(self):
        value=self.read()
        self.assertEqual(value['status'],'read'); self.assertEqual(value['origin'],'host_model_config')
        self.assertEqual(value['config_sha256'],hashlib.sha256(self.config.read_bytes()).hexdigest())
        self.assertEqual(value['resolved_model_path'],str(self.model)); self.assertEqual(value['declared_revision'],'a'*40)
        self.assertEqual(value['quantization'],{'method':'modelopt','algorithm':'NVFP4','bits':4,'group_size':16})
        self.assertEqual(value['model_type'],'qwen3_5_moe'); self.assertEqual(value['architectures'],['Qwen3_5MoeForCausalLM'])
        self.assertFalse(value['weights_verified']); self.assertNotIn('hidden_size',value)
        self.assertNotIn('must-not-return',str(value)); self.assertNotIn('must-not-execute',str(value))

    def test_unknown_path_or_changed_deployment_does_not_open_model_config(self):
        for changes in ({'source_model_path':None},{'identity_matches':False}):
            original=dict(self.asset); self.asset.update(changes)
            with patch.object(os,'open',side_effect=AssertionError('不得读取')):
                self.assertEqual(self.read()['status'],'unavailable')
            self.asset=original

    def test_relative_model_source_is_not_accepted_as_a_registered_absolute_path(self):
        self.asset['source_model_path']=os.path.relpath(self.model)
        value=self.read(); self.assertEqual(value['status'],'unavailable'); self.assertEqual(value['reason'],'model_path_unknown')

    def test_model_and_config_symlinks_cannot_escape_registered_mount(self):
        outside=self.root/'outside'; outside.mkdir(); (outside/'config.json').write_text(json.dumps({'model_type':'private-model'}))
        alias=self.mount/'alias'; alias.symlink_to(outside,target_is_directory=True)
        self.asset['source_model_path']=str(alias)
        self.assertEqual(self.read()['reason'],'outside_model_mount')
        self.asset['source_model_path']=str(self.model); self.config.unlink(); self.config.symlink_to(outside/'config.json')
        value=self.read(); self.assertEqual(value['reason'],'outside_model_mount'); self.assertNotIn('private-model',str(value))

    def test_config_symlink_inside_registered_mount_can_be_read_without_importing_code(self):
        blobs=self.mount/'blobs'; blobs.mkdir(); source=blobs/'config-blob'; self.config.rename(source); self.config.symlink_to(source)
        self.assertEqual(self.read()['status'],'read')

    def test_missing_oversize_invalid_or_nonregular_configuration_is_explicitly_unavailable(self):
        for content in ('not-json', '[]', '{"max_position_embeddings":NaN}', 'x'*(1024*1024+1)):
            self.config.write_text(content)
            self.assertEqual(self.read()['status'],'unavailable')
        self.config.unlink(); self.assertEqual(self.read()['status'],'unavailable')
        os.mkfifo(self.config)
        self.assertEqual(self.read()['reason'],'config_not_regular')

    def test_unverified_declared_fields_do_not_invent_dtype_revision_dimension_or_zero(self):
        self.config.write_text(json.dumps({'model_type':'valid','torch_dtype':None,'_commit_hash':'main',
            'max_position_embeddings':False,'architectures':['invalid;execute'], 'quantization_config':{'bits':True}}))
        value=self.read(); self.assertIsNone(value['dtype']); self.assertIsNone(value['declared_revision'])
        self.assertIsNone(value['max_position_embeddings']); self.assertEqual(value['architectures'],[])
        self.assertIsNone(value['quantization']); self.assertNotIn('embedding_dimension',value)

    def test_configuration_change_while_read_is_not_a_stable_model_identity(self):
        original=os.fstat; count=[0]
        def changed(fd):
            value=original(fd); count[0]+=1
            if count[0]==2:
                return SimpleNamespace(st_mode=value.st_mode,st_dev=value.st_dev,st_ino=value.st_ino,
                    st_size=value.st_size,st_mtime_ns=value.st_mtime_ns+1)
            return value
        with patch.object(os,'fstat',side_effect=changed):
            value=self.read()
        self.assertEqual(value['reason'],'config_changed_during_read'); self.assertNotIn('config_sha256',value)
