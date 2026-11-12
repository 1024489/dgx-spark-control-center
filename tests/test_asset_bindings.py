"""模式与配方按已登记服务绑定关联资产，不按模型或容器名称猜测。"""
import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from agents.model_inventory import collect


class AssetBindingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.item = {'Id': 'c'*64, 'Image': 'sha256:'+'a'*64, 'Config': {'Cmd': []},
                     'HostConfig': {}, 'State': {'Running': True}, 'Mounts': []}
        self.expected = {'id': self.item['Id'], 'image': self.item['Image'],
                         'config_sha256': hashlib.sha256(json.dumps([self.item['Config'], self.item['HostConfig']], sort_keys=True).encode()).hexdigest()}
        self.names = ['first-model', 'second-model', 'vector-model']
        self.root.joinpath('manifest.json').write_text(json.dumps({'containers': {name: self.expected for name in self.names}}))
        self.policy = {'node_id': 'head', 'kind': 'spark', 'legacy_root': str(self.root), 'files': {}, 'observers': {}}
        self.calls = []

    def pin(self, name, text):
        path = self.root / name; path.write_text(text)
        self.policy['files'][name] = hashlib.sha256(path.read_bytes()).hexdigest()
        return path

    def runner(self, args, **kwargs):
        self.calls.append(args)
        return subprocess.CompletedProcess(args, 0, json.dumps([self.item]), '')

    def read(self):
        return collect(self.policy, runner=self.runner)['assets']

    def test_literal_declarations_and_observer_bindings_are_projected_without_execution(self):
        self.pin('remote_agent.py', "QWEN = 'first-model'\nDEEP = 'second-model'\nEMBED = 'vector-model'\nraise RuntimeError('不得执行源码')\n")
        self.policy['observers'] = {'protected.embedding': {'container': 'vector-model', 'identity': self.expected}}
        assets = self.read()
        self.assertEqual(assets['first-model']['bindings'], ['container.first-model', 'qwen'])
        self.assertEqual(assets['second-model']['bindings'], ['container.second-model', 'deepseek'])
        self.assertEqual(assets['vector-model']['bindings'], ['container.vector-model', 'embedding', 'protected.embedding'])
        self.assertNotIn('managed', assets['first-model'])
        self.assertEqual(self.calls, [['docker', 'inspect', name] for name in self.names])

    def test_prepared_original_is_used_instead_of_wrapper_declarations(self):
        self.pin('remote_agent.py', "QWEN = 'second-model'\n")
        self.pin('spark_legacy_remote.py', "QWEN = 'first-model'\n")
        assets = self.read()
        self.assertIn('qwen', assets['first-model']['bindings'])
        self.assertNotIn('qwen', assets['second-model']['bindings'])

    def test_changed_or_symlinked_pinned_source_is_rejected_before_docker(self):
        path = self.pin('remote_agent.py', "QWEN = 'first-model'\n")
        path.write_text("QWEN = 'second-model'\n")
        with self.assertRaises(ValueError): self.read()
        path.unlink(); target = self.root / 'other.py'; target.write_text("QWEN = 'first-model'\n"); path.symlink_to(target)
        with self.assertRaises(ValueError): self.read()
        self.assertEqual(self.calls, [])

    def test_dynamic_conditional_and_reassigned_names_are_not_guessed(self):
        for source in ("QWEN = choose()\n", "if True:\n QWEN = 'first-model'\n",
                       "QWEN = 'first-model'\nQWEN = 'second-model'\n", "QWEN = 'first-model'\nQWEN += '-suffix'\n",
                       "QWEN = ALIAS = 'first-model'\n", "QWEN = 'first-model'\ndef change():\n global QWEN\n QWEN = 'second-model'\n"):
            with self.subTest(source=source):
                self.pin('remote_agent.py', source)
                self.assertEqual(self.read()['first-model']['bindings'], ['container.first-model'])

    def test_import_definition_exception_and_dynamic_namespace_rebindings_are_not_guessed(self):
        for suffix in ("from config import QWEN\n", "import config as QWEN\n", "def QWEN():\n pass\n",
                       "class QWEN:\n pass\n", "try:\n pass\nexcept Exception as QWEN:\n pass\n",
                       "from config import *\n", "globals()['QWEN'] = 'second-model'\n", "exec('QWEN = other')\n"):
            with self.subTest(suffix=suffix):
                self.pin('remote_agent.py', "QWEN = 'first-model'\n" + suffix)
                self.assertEqual(self.read()['first-model']['bindings'], ['container.first-model'])

    def test_unpinned_source_and_unregistered_container_never_add_logical_binding(self):
        self.root.joinpath('remote_agent.py').write_text("QWEN = 'first-model'\n")
        self.assertEqual(self.read()['first-model']['bindings'], ['container.first-model'])
        self.pin('remote_agent.py', "QWEN = 'unregistered-model'\n")
        assets = self.read()
        self.assertNotIn('unregistered-model', assets)
        self.assertNotIn('qwen', str(assets))

    def test_conflicting_logical_or_observer_binding_is_rejected(self):
        self.pin('remote_agent.py', "QWEN = 'first-model'\nDEEP = 'first-model'\n")
        with self.assertRaises(ValueError): self.read()
        self.pin('remote_agent.py', "QWEN = 'first-model'\n")
        self.policy['observers'] = {'qwen': {'container': 'second-model', 'identity': self.expected}}
        with self.assertRaises(ValueError): self.read()
        self.assertEqual(self.calls, [])

    def test_unverified_observation_keeps_registration_without_claiming_verified_source(self):
        self.pin('remote_agent.py', "QWEN = 'first-model'\n")
        self.item['Id'] = 'd'*64
        asset = self.read()['first-model']
        self.assertIn('qwen', asset['bindings']); self.assertFalse(asset['identity_matches'])
        self.assertNotIn('managed', asset)

    def test_verified_deployment_freezes_registered_container_configuration(self):
        self.assertEqual(self.read()['first-model']['container_config_sha256'], self.expected['config_sha256'])
        self.item['Config']['Cmd'] = ['changed']
        self.assertIsNone(self.read()['first-model']['container_config_sha256'])

    def test_invalid_or_oversized_source_is_rejected_without_execution(self):
        for source in ("QWEN = (\n", '#' * (256*1024+1)):
            with self.subTest(size=len(source)):
                self.pin('remote_agent.py', source)
                with self.assertRaises(ValueError): self.read()
        self.assertEqual(self.calls, [])
