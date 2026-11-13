"""root安装器的私有前缀验收；NSS/systemd/visudo均为夹具。"""
import copy
import hashlib
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from agents.power_worker import PowerQueue, canonical

PROJECT = Path(__file__).parents[1]


class PowerHelperInstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='power-install-'); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve() / 'root'; self.calls = []; self.fail_visudo = False
        self.identity = dict(account='sparkctl', node_id='worker', generation='install-1')
    def module(self):
        spec = importlib.util.spec_from_file_location('power_helper_install_fixture', PROJECT/'scripts/power_helper_install.py')
        module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module); return module
    def run_command(self, args, **kwargs):
        self.calls.append(args)
        if args[0] == '/usr/sbin/visudo': return subprocess.CompletedProcess(args, 1 if self.fail_visudo else 0, '', '')
        if args[:2] == ['/usr/bin/systemctl', 'show']:
            fields = 'Id=' + args[-1] + '\nLoadState=not-found\nActiveState=inactive\nTransient=no\n'
            if args[-1].endswith('.service'): fields += 'MainPID=0\n'
            return subprocess.CompletedProcess(args, 4, fields, '')
        if args[:2] == ['/usr/bin/systemctl', 'stop']: return subprocess.CompletedProcess(args, 0, '', '')
        raise AssertionError('安装测试禁止未声明命令：' + str(args))
    def installer(self):
        module = self.module()
        return module.PowerInstallation(self.root, runner=self.run_command, lookup=lambda name: types.SimpleNamespace(pw_name=name, pw_uid=501),boot_id=lambda:'11111111-1111-4111-8111-111111111111')
    def bundle(self, version='0.1.0'):
        source = (PROJECT/'agents/power_worker.py').read_text() + ('\n# 安装夹具的下一修订\n' if version != '0.1.0' else '')
        return self.module().make_bundle(source, version)
    def install(self, bundle=None, **kwargs):
        bundle = self.bundle() if bundle is None else bundle
        return self.installer().install(bundle, expected_digest=bundle['digest'], **dict(self.identity, **kwargs))
    def paths(self):
        return dict(helper=self.root/'usr/local/libexec/sparkmanager-power.py', policy=self.root/'etc/sparkmanager-power.json', sudoers=self.root/'etc/sudoers.d/sparkmanager-power', manifest=self.root/'var/lib/sparkmanager-power/installation.json')
    def snapshot(self): return {key: path.read_bytes() if path.exists() else None for key, path in self.paths().items()}
    def seed(self, phase='cancelled', stopped=True):
        params = dict(node_id='worker', generation='window-1', task_id='task-1', action_id='action-1', action='reboot', expected_boot='11111111-1111-4111-8111-111111111111')
        state = self.root/'var/lib/sparkmanager-power'
        queue = PowerQueue(state, lambda: {})
        unit = 'spark-maint-' + hashlib.sha256(b'worker:action-1').hexdigest()
        with queue.journal() as db:
            db.execute('INSERT INTO power_actions VALUES (?,?,?,?,?,?,?,?,?)', ('action-1', canonical(params), 501, phase, 1000., 200., params['expected_boot'], unit, int(stopped))); db.commit()
        return state/'power.sqlite'
    def test_first_install_is_closed_private_and_pins_only_argument_free_helper(self):
        result = self.install(); paths = self.paths(); policy = json.loads(paths['policy'].read_text())
        self.assertTrue(result['installed']); self.assertEqual(result['version'], '0.1.0')
        self.assertFalse(policy['enabled']); self.assertEqual(policy['actions'], []); self.assertEqual(policy['expires_at'], 0); self.assertEqual(policy['allowed_uid'], 501)
        self.assertEqual(paths['helper'].stat().st_mode & 0o777, 0o755)
        self.assertEqual(paths['policy'].stat().st_mode & 0o777, 0o600); self.assertEqual(paths['sudoers'].stat().st_mode & 0o777, 0o440)
        grant = paths['sudoers'].read_text(); self.assertIn('NOPASSWD: NOSETENV:', grant)
        self.assertIn('sha256:' + self.bundle()['sha256'], grant); self.assertTrue(grant.endswith('/usr/local/libexec/sparkmanager-power.py ""\n'))
        self.assertNotIn('shutdown', grant); self.assertNotIn('systemctl', grant)
        self.assertEqual(self.installer().verify()['digest'], self.bundle()['digest'])
    def test_upgrade_preserves_exact_policy_and_database_and_archives_old_bundle(self):
        self.install(); policy = self.paths()['policy']; data = json.loads(policy.read_text()); data.update(generation='approved-closed-window', actions=['reboot'], expires_at=2000)
        policy.write_text(json.dumps(data, indent=3)); original = policy.read_bytes(); database = self.seed(); before = database.read_bytes()
        upgraded = self.install(self.bundle('0.1.1')); self.assertEqual(upgraded['version'], '0.1.1')
        self.assertEqual(policy.read_bytes(), original); self.assertEqual(database.read_bytes(), before)
        archive = self.root/'var/lib/sparkmanager-power/releases'/(self.bundle()['digest'] + '.json')
        self.assertEqual(json.loads(archive.read_text()), self.bundle())
    def test_explicit_rollback_preserves_policy_history_and_restores_old_code(self):
        self.install(); database = self.seed(); before = database.read_bytes(); self.install(self.bundle('0.1.1'))
        with self.assertRaises(ValueError): self.install(self.bundle())
        result = self.installer().install(self.bundle(), expected_digest=self.bundle()['digest'], rollback=True, **self.identity)
        self.assertEqual(result['version'], '0.1.0'); self.assertEqual(database.read_bytes(), before)
    def test_uninstall_revokes_only_component_and_preserves_configuration_and_history(self):
        self.install(); database = self.seed(); before = database.read_bytes(); policy = self.paths()['policy'].read_bytes()
        result = self.installer().uninstall(); self.assertFalse(result['installed'])
        self.assertFalse(self.paths()['helper'].exists()); self.assertFalse(self.paths()['sudoers'].exists())
        self.assertEqual(self.paths()['policy'].read_bytes(), policy); self.assertEqual(database.read_bytes(), before)
        self.assertFalse(self.installer().verify()['installed']); self.assertTrue(self.install()['installed'])
    def test_modified_bundle_wrong_digest_and_bad_identity_do_not_create_installation(self):
        bundle = self.bundle(); forged = copy.deepcopy(bundle); forged['source'] += '\n# 被改写\n'
        with self.assertRaises(ValueError): self.install(forged)
        with self.assertRaises(ValueError): self.installer().install(bundle, expected_digest='0'*64, **self.identity)
        for identity in [dict(self.identity, account='ALL'), dict(self.identity, account='x\nroot'), dict(self.identity, node_id='../worker'), dict(self.identity, generation='')]:
            with self.subTest(identity=identity), self.assertRaises(ValueError): self.installer().install(bundle, expected_digest=bundle['digest'], **identity)
        self.assertFalse(self.root.exists())
    def test_foreign_file_without_manifest_and_modified_registered_source_are_preserved(self):
        path = self.paths()['helper']; path.parent.mkdir(mode=0o755, parents=True); path.write_text('其他程序'); path.chmod(0o755)
        with self.assertRaises(ValueError): self.install()
        self.assertEqual(path.read_text(), '其他程序')
        path.unlink(); self.install(); path.write_text('管理员已修改')
        with self.assertRaises(ValueError): self.install(self.bundle('0.1.1'))
        self.assertEqual(path.read_text(), '管理员已修改')
    def test_active_window_and_pending_receipts_refuse_upgrade_and_uninstall(self):
        for phase in ('prepared', 'arranged', 'firing', 'sent', 'unconfirmed'):
            self.root = Path(self.tmp.name).resolve()/phase; self.install(); database = self.seed(phase); before = self.snapshot(); original = database.read_bytes()
            with self.subTest(phase=phase), self.assertRaises(ValueError): self.install(self.bundle('0.1.1'))
            with self.assertRaises(ValueError): self.installer().uninstall()
            self.assertEqual(self.snapshot(), before); self.assertEqual(database.read_bytes(), original)
        self.root = Path(self.tmp.name).resolve()/'active'; self.install(); policy = self.paths()['policy']; value = json.loads(policy.read_text()); value['enabled'] = True; policy.write_text(json.dumps(value))
        before = self.snapshot()
        with self.assertRaises(ValueError): self.install(self.bundle('0.1.1'))
        self.assertEqual(self.snapshot(), before)
    def test_cancelled_but_unconfirmed_timer_and_unknown_database_are_not_idle(self):
        self.install(); self.seed(stopped=False); before = self.snapshot()
        with self.assertRaises(ValueError): self.installer().uninstall()
        self.assertEqual(self.snapshot(), before)
        database = self.root/'var/lib/sparkmanager-power/power.sqlite'; database.unlink(); database.write_text('不是数据库'); database.chmod(0o600)
        with self.assertRaises(ValueError): self.install(self.bundle('0.1.1'))
    def test_busy_shared_power_lock_refuses_changes(self):
        self.install(); before = self.snapshot()
        with PowerQueue(self.root/'var/lib/sparkmanager-power', lambda: {}).journal():
            with self.assertRaises(ValueError): self.install(self.bundle('0.1.1'))
        self.assertEqual(self.snapshot(), before)
    def test_symlink_or_hardlink_targets_and_public_parent_are_not_overwritten(self):
        for case in ('symlink', 'hardlink', 'parent'):
            self.root = Path(self.tmp.name).resolve()/case; self.install(); path = self.paths()['helper']; target = Path(self.tmp.name)/(case + '-outside'); target.write_text('不可改写')
            if case == 'symlink': path.unlink(); path.symlink_to(target)
            elif case == 'hardlink': path.unlink(); os.link(target, path)
            else: path.parent.chmod(0o777)
            with self.subTest(case=case), self.assertRaises(ValueError): self.install(self.bundle('0.1.1'))
            self.assertEqual(target.read_text(), '不可改写')
    def test_visudo_rejection_does_not_publish_helper_or_grant(self):
        self.fail_visudo = True
        with self.assertRaises(ValueError): self.install()
        self.assertTrue(all(value is None for value in self.snapshot().values()))
    def test_failure_after_helper_replace_restores_prior_files(self):
        self.install(); before = self.snapshot(); installer = self.installer(); original = installer.write; failed = [False]
        def write(path, content, mode):
            original(path, content, mode)
            if path == self.paths()['helper'] and not failed[0]: failed[0] = True; raise OSError('合成发布失败')
        with patch.object(installer, 'write', side_effect=write), self.assertRaises(ValueError):
            installer.install(self.bundle('0.1.1'), expected_digest=self.bundle('0.1.1')['digest'], **self.identity)
        self.assertEqual(self.snapshot(), before); self.assertFalse((installer.state/'pending-install.json').exists())
    def test_crash_preserves_transaction_and_new_process_recovery_does_not_enable_power(self):
        self.install(); before = self.snapshot(); installer = self.installer(); original = installer.write
        def write(path, content, mode):
            original(path, content, mode)
            if path == self.paths()['helper']: raise SystemExit(42)
        with patch.object(installer, 'write', side_effect=write), self.assertRaises(SystemExit):
            installer.install(self.bundle('0.1.1'), expected_digest=self.bundle('0.1.1')['digest'], **self.identity)
        self.assertTrue((installer.state/'pending-install.json').exists())
        with self.assertRaises(ValueError): self.install(self.bundle('0.1.1'))
        self.installer().recover(); self.assertEqual(self.snapshot(), before)
        self.assertFalse(json.loads(self.paths()['policy'].read_text())['enabled'])
    def test_external_change_during_failed_install_is_not_overwritten_by_recovery(self):
        self.install(); installer = self.installer(); original = installer.write; changed = [False]
        def write(path, content, mode):
            original(path, content, mode)
            if path == self.paths()['helper'] and not changed[0]:
                changed[0] = True; self.paths()['policy'].write_text('管理员另行改动'); raise OSError('合成失败')
        with patch.object(installer, 'write', side_effect=write), self.assertRaises(ValueError):
            installer.install(self.bundle('0.1.1'), expected_digest=self.bundle('0.1.1')['digest'], **self.identity)
        with self.assertRaises(ValueError): self.installer().recover()
        self.assertEqual(self.paths()['policy'].read_text(), '管理员另行改动'); self.assertTrue((installer.state/'pending-install.json').exists())
    def test_policy_change_while_visudo_is_running_is_rechecked(self):
        self.install(); before = self.paths()['helper'].read_bytes(); installer = self.installer(); original = installer.runner
        def run(args, **kwargs):
            if args[0] == '/usr/sbin/visudo':
                value = json.loads(self.paths()['policy'].read_text()); value['enabled'] = True; self.paths()['policy'].write_text(json.dumps(value))
            return original(args, **kwargs)
        installer.runner = run
        with self.assertRaises(ValueError): installer.install(self.bundle('0.1.1'), expected_digest=self.bundle('0.1.1')['digest'], **self.identity)
        self.assertEqual(self.paths()['helper'].read_bytes(), before)
        self.assertTrue(json.loads(self.paths()['policy'].read_text())['enabled'])
    def test_digest_sudo_rule_preserves_canonical_helper_script_path(self):
        self.install(); text = self.paths()['sudoers'].read_text()
        self.assertIn('Defaults!/usr/local/libexec/sparkmanager-power.py fdexec=never\n', text)
        self.assertNotIn('Defaults fdexec=', text)
        self.assertIn('sha256:' + self.bundle()['sha256'], text)
        self.assertTrue(text.endswith('/usr/local/libexec/sparkmanager-power.py ""\n'))
    def test_pending_unlink_then_directory_sync_failure_never_claims_false_rollback(self):
        for operation in ('install', 'uninstall'):
            with self.subTest(operation=operation):
                self.root = Path(self.tmp.name).resolve()/('finish-' + operation); self.install(); before = self.snapshot()
                installer = self.installer(); pending = installer.state/'pending-install.json'
                original_remove, original_sync = installer.remove, installer.sync; removing, failed = [False], [False]
                def remove(path):
                    removing[0] = path == pending
                    try: original_remove(path)
                    finally: removing[0] = False
                def sync(directory):
                    if removing[0] and directory == installer.state and not failed[0]:
                        failed[0] = True; self.assertFalse(pending.exists()); raise OSError('已unlink后目录同步失败')
                    original_sync(directory)
                with patch.object(installer, 'remove', side_effect=remove), patch.object(installer, 'sync', side_effect=sync), self.assertRaises(ValueError):
                    if operation == 'install': installer.install(self.bundle('0.1.1'), expected_digest=self.bundle('0.1.1')['digest'], **self.identity)
                    else: installer.uninstall()
                self.assertTrue(failed[0]); self.assertEqual(self.snapshot(), before)
                self.assertFalse(pending.exists())
    def test_recovery_reentry_does_not_skip_failed_directory_sync_of_restored_file(self):
        self.install(); before = self.snapshot(); installer = self.installer(); original = installer.write
        def write(path, content, mode):
            original(path, content, mode)
            if path == self.paths()['helper']: raise SystemExit(42)
        with patch.object(installer, 'write', side_effect=write), self.assertRaises(SystemExit):
            installer.install(self.bundle('0.1.1'), expected_digest=self.bundle('0.1.1')['digest'], **self.identity)
        original_sync = installer.sync
        def sync(directory):
            if directory == self.paths()['helper'].parent: raise OSError('原文件已改名恢复但目录仍不可同步')
            original_sync(directory)
        with patch.object(installer, 'sync', side_effect=sync):
            with self.assertRaises(OSError): installer.recover()
            self.assertEqual(self.paths()['helper'].read_bytes(), before['helper'])
            with self.assertRaises(OSError): installer.recover()
            self.assertTrue((installer.state/'pending-install.json').exists())
        installer.recover(); self.assertEqual(self.snapshot(), before)
    def test_archive_reuse_repeats_failed_durability_barrier(self):
        self.install(); installer = self.installer(); original = installer.sync; archive = installer.state/'releases'
        def sync(directory):
            if directory == archive: raise OSError('归档已改名但目录同步失败')
            original(directory)
        with patch.object(installer, 'sync', side_effect=sync):
            with self.assertRaises(OSError): installer.archive(self.bundle('0.1.2'))
            self.assertTrue((archive/(self.bundle('0.1.2')['digest']+'.json')).exists())
            with self.assertRaises(OSError): installer.archive(self.bundle('0.1.2'))
        installer.archive(self.bundle('0.1.2'))
    def test_new_state_and_helper_directories_sync_their_parent_entries(self):
        installer = self.installer(); original = installer.sync; synced = []
        def sync(directory): synced.append(directory); original(directory)
        with patch.object(installer, 'sync', side_effect=sync):
            installer.install(self.bundle(), expected_digest=self.bundle()['digest'], **self.identity)
        self.assertIn(installer.state.parent, synced)
        self.assertIn(self.paths()['helper'].parent.parent, synced)
        self.assertIn(self.root.parent, synced)
    def test_fifo_target_is_rejected_without_waiting_for_a_writer(self):
        self.install(); path = self.paths()['helper']; path.unlink(); os.mkfifo(path, 0o600)
        body = """import importlib.util,sys
from pathlib import Path
spec=importlib.util.spec_from_file_location('fifo_install_probe',sys.argv[1]);module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
try:module.PowerInstallation(Path(sys.argv[2])).verify()
except ValueError:print('rejected');sys.exit(0)
sys.exit(2)
"""
        child = subprocess.Popen([sys.executable, '-I', '-B', '-c', body, str(PROJECT/'scripts/power_helper_install.py'), str(self.root)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        timed_out = False
        try:
            try: out, err = child.communicate(timeout=1)
            except subprocess.TimeoutExpired: timed_out = True; child.kill(); out, err = child.communicate(timeout=3)
        finally:
            if child.poll() is None: child.kill(); child.wait(timeout=3)
        self.assertFalse(timed_out, '无写端FIFO不能卡住安装器或长期持电源锁')
        self.assertEqual(child.returncode, 0, err); self.assertEqual(out.strip(), 'rejected')

