"""旧固定入口与新控制节点的写入权隔离，使用真实文件锁和隔离子进程。"""
import hashlib
import importlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class WriterGuardTests(unittest.TestCase):
    def setUp(self):
        self.guard = importlib.import_module('agents.writer_guard')
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name); self.state = self.home / '.local/state/sparkmanager-control'
        self.state.mkdir(parents=True, mode=0o700)
        self.owner = {'version': 1, 'node_id': 'worker', 'generation': 'owner-one', 'owner': 'legacy'}
        self.write_owner()

    def write_owner(self):
        path = self.state / 'writer.json'; path.write_text(json.dumps(self.owner)); path.chmod(0o600)

    def test_only_current_owner_may_write_and_transition_blocks_both(self):
        for owner in ('legacy', 'manager', 'handoff'):
            self.owner['owner'] = owner; self.write_owner()
            for generation in (None, 'owner-one', 'old-owner'):
                permitted = (owner == 'legacy' and generation is None) or (owner == 'manager' and generation == 'owner-one')
                with self.subTest(owner=owner, generation=generation):
                    if permitted:
                        with self.guard.writer_access(self.state, 'worker', generation): pass
                    else:
                        with self.assertRaises(ValueError):
                            with self.guard.writer_access(self.state, 'worker', generation): self.fail('无权写入')

    def test_identity_permissions_missing_or_malformed_owner_fail_closed(self):
        for value in (None, dict(self.owner, node_id='another'), dict(self.owner, version=True), dict(self.owner, owner='unexpected')):
            if value is None: (self.state / 'writer.json').unlink()
            else: (self.state / 'writer.json').write_text(json.dumps(value))
            with self.assertRaises((ValueError, OSError)):
                with self.guard.writer_access(self.state, 'worker', None): self.fail('身份无效')
        self.write_owner(); (self.state / 'writer.json').chmod(0o644)
        with self.assertRaises(ValueError):
            with self.guard.writer_access(self.state, 'worker', None): self.fail('权限过宽')

    def wrapper(self):
        source = Path(self.guard.__file__).read_bytes()
        helper = self.home / '.local/share/sparkmanager-control/current/agents/writer_guard.py'
        helper.parent.mkdir(parents=True); helper.write_bytes(source)
        legacy = self.home / 'spark-mode'; legacy.mkdir()
        implementation = legacy / 'spark_legacy_remote.py'
        implementation.write_text("import json,sys\nfrom pathlib import Path\nif sys.argv[1] != 'status':\n    Path(__file__).with_name('effect').write_text('effect')\nprint(json.dumps({'ok':True,'operation':sys.argv[1]}))\n")
        entry = legacy / 'remote_agent.py'
        entry.write_text(self.guard.render_wrapper('worker', 'worker', hashlib.sha256(implementation.read_bytes()).hexdigest(), hashlib.sha256(source).hexdigest()))
        return entry, implementation, helper

    def invoke(self, entry, op, generation=None):
        env = dict(os.environ, HOME=str(self.home)); env.pop('SPARK_MANAGER_GENERATION', None)
        if generation is not None: env['SPARK_MANAGER_GENERATION'] = generation
        return subprocess.run([sys.executable, '-B', str(entry), op], capture_output=True, text=True, timeout=5, env=env)

    def test_wrapper_keeps_reads_and_rejects_old_writer_after_takeover(self):
        entry, _, _ = self.wrapper(); self.owner['owner'] = 'manager'; self.write_owner()
        self.assertEqual(self.invoke(entry, 'status').returncode, 0)
        denied = self.invoke(entry, 'stop')
        self.assertNotEqual(denied.returncode, 0); self.assertFalse(json.loads(denied.stdout)['ok'])
        self.assertFalse(entry.with_name('effect').exists())
        allowed = self.invoke(entry, 'stop', 'owner-one')
        self.assertEqual(allowed.returncode, 0, allowed.stderr); self.assertTrue(entry.with_name('effect').exists())

    def test_real_writer_lock_prevents_a_second_process_and_symlink_is_rejected(self):
        entry, _, _ = self.wrapper()
        with self.guard.writer_access(self.state, 'worker', None):
            self.assertNotEqual(self.invoke(entry, 'stop').returncode, 0)
            self.assertFalse(entry.with_name('effect').exists())
        self.assertEqual(self.invoke(entry, 'stop').returncode, 0)
        lock = self.state / 'writer.lock'; lock.unlink(); lock.symlink_to(self.state / 'writer.json')
        with self.assertRaises((ValueError, OSError)):
            with self.guard.writer_access(self.state, 'worker', None): self.fail('不能使用符号链接锁')

    def test_modified_implementation_or_guard_never_runs_a_write(self):
        entry, implementation, helper = self.wrapper()
        helper.write_text('# 被替换的保护代码\n')
        self.assertNotEqual(self.invoke(entry, 'stop').returncode, 0)
        self.assertEqual(self.invoke(entry, 'status').returncode, 0)
        implementation.write_text("raise RuntimeError('drift')\n")
        self.assertNotEqual(self.invoke(entry, 'status').returncode, 0)
        self.assertFalse(entry.with_name('effect').exists())

    def test_wrapper_render_rejects_arbitrary_paths_and_roles(self):
        for role, node, impl, helper in (('shell', 'worker', 'a'*64, 'b'*64), ('worker', '../bad', 'a'*64, 'b'*64), ('worker', 'worker', '../bad', 'b'*64)):
            with self.assertRaises(ValueError): self.guard.render_wrapper(role, node, impl, helper)
