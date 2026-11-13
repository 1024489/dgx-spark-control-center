"""仅用合成systemd与时钟验证受限电源辅助程序，禁止实机电源调用。"""
import copy
import importlib
import json
import os
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

BOOT = '11111111-1111-4111-8111-111111111111'
NEXT_BOOT = '22222222-2222-4222-8222-222222222222'


class SystemFixture:
    def __init__(self):
        self.calls = []; self.foreign = ['', 0]; self.timer = None; self.fail = None; self.hook = lambda _args: None
    def __call__(self, args, **kwargs):
        self.calls.append(list(args)); self.hook(args)
        if self.fail and self.fail in args[0]: raise subprocess.TimeoutExpired(args, 10)
        if args[0] == '/usr/bin/busctl': output = json.dumps(dict(type='(st)', data=self.foreign))
        elif args[0] == '/usr/bin/systemd-run':
            self.timer = next(value.split('=', 1)[1] for value in args if value.startswith('--unit=')) + '.timer'; output = ''
        elif args[0] == '/usr/bin/systemctl' and args[1] == 'show':
            output = 'Id=' + str(self.timer or args[-1]) + ('\nLoadState=loaded\nActiveState=active\nSubState=waiting\nTransient=yes\n' if self.timer else '\nLoadState=not-found\nActiveState=inactive\nSubState=dead\nTransient=no\n')
        elif args[0] == '/usr/bin/systemctl' and args[1] == 'stop': self.timer = None; output = ''
        elif args[0] == '/usr/sbin/shutdown': output = ''
        else: raise AssertionError('测试禁止未声明的命令：' + str(args))
        return subprocess.CompletedProcess(args, 0, output, '')


class PowerWorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='power-worker-'); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve() / 'state'; self.os = SystemFixture(); self.wall = 1000.; self.mono = 200.; self.boot = BOOT
        self.policy = dict(version=1, node_id='worker', generation='window-1', allowed_uid=501, enabled=True, actions=['reboot', 'poweroff'], expires_at=1300)
        self.params = dict(node_id='worker', generation='window-1', task_id='task-1', action_id='action-1', action='reboot', expected_boot=BOOT)
    def queue(self):
        module = importlib.import_module('agents.power_worker')
        return module.PowerQueue(self.root, lambda: copy.deepcopy(self.policy), runner=self.os, boot_id=lambda: self.boot, wall_clock=lambda: self.wall, monotonic=lambda: self.mono)
    def reference(self): return {key: self.params[key] for key in ('node_id', 'generation', 'task_id', 'action_id')}
    def arranged(self): return self.queue().schedule(self.params, caller_uid=501)
    def power_calls(self): return [args for args in self.os.calls if args[0] == '/usr/sbin/shutdown']
    def test_arrangement_is_persistent_and_replay_does_not_resubmit_timer(self):
        value = self.arranged(); self.assertEqual(value['phase'], 'arranged'); count = len(self.os.calls)
        self.assertEqual(self.queue().schedule(self.params, caller_uid=501), value)
        self.assertEqual(len(self.os.calls), count)
        self.assertEqual(self.queue().status(self.reference(), caller_uid=501)['unit'], value['unit'])
        self.assertFalse(value['power_confirmed']); self.assertFalse(value['business_verified'])
        self.assertEqual(self.power_calls(), [])
    def test_fixed_named_timer_runs_only_installed_helper_after_sixty_seconds(self):
        value = self.arranged(); commands = [args for args in self.os.calls if args[0] == '/usr/bin/systemd-run']; self.assertEqual(len(commands), 1)
        args = commands[0]; self.assertIn('--on-active=60s', args); self.assertIn('--expand-environment=no', args)
        self.assertIn('--unit=' + value['unit'], args); self.assertEqual(args[-3:], ['/usr/local/libexec/sparkmanager-power.py', '--fire', 'action-1'])
        self.assertNotIn('--user', args); self.assertNotIn('shutdown', ' '.join(args)); self.assertEqual(len(value['unit'].removeprefix('spark-maint-')), 64)
    def test_same_action_id_different_parameters_or_actor_is_rejected(self):
        self.arranged(); count = len(self.os.calls)
        with self.assertRaises(ValueError): self.queue().schedule(dict(self.params, action='poweroff'), caller_uid=501)
        with self.assertRaises(ValueError): self.queue().schedule(self.params, caller_uid=502)
        self.assertEqual(len(self.os.calls), count)
    def test_disabled_expired_wrong_boot_generation_uid_and_bad_fields_do_not_arrange(self):
        for field, value in [('enabled', False), ('expires_at', 1089), ('generation', 'changed')]:
            saved = copy.deepcopy(self.policy); self.policy[field] = value
            with self.subTest(field=field), self.assertRaises(ValueError): self.arranged()
            self.policy = saved
        for params in [dict(self.params, expected_boot=NEXT_BOOT), dict(self.params, node_id='head'), dict(self.params, action='halt'), dict(self.params, action_id='x; reboot'), dict(self.params, command='any'), dict(self.params, require_blocked=True)]:
            with self.subTest(params=params), self.assertRaises(ValueError): self.queue().schedule(params, caller_uid=501)
        with self.assertRaises(ValueError): self.queue().schedule(self.params, caller_uid=True)
        self.assertEqual(self.os.calls, [])
    def test_existing_global_shutdown_is_never_overwritten_or_cancelled(self):
        self.os.foreign = ['poweroff', 1200000000]
        with self.assertRaises(ValueError): self.arranged()
        self.assertEqual([args[0] for args in self.os.calls], ['/usr/bin/busctl'])
    def test_one_unfinished_action_blocks_another_on_same_boot(self):
        self.arranged()
        with self.assertRaises(ValueError): self.queue().schedule(dict(self.params, action_id='another'), caller_uid=501)
        self.assertEqual(len([args for args in self.os.calls if args[0] == '/usr/bin/systemd-run']), 1)
    def test_timer_timeout_keeps_uncertain_intent_and_never_replays(self):
        self.os.fail = 'systemd-run'; value = self.arranged(); self.assertEqual(value['phase'], 'unconfirmed')
        self.os.fail = None; count = len(self.os.calls)
        self.assertEqual(self.queue().schedule(self.params, caller_uid=501)['phase'], 'unconfirmed'); self.assertEqual(len(self.os.calls), count)
        self.wall += 60; self.mono += 60; self.assertEqual(self.queue().fire('action-1')['phase'], 'unconfirmed'); self.assertEqual(self.power_calls(), [])
    def test_crash_before_timer_receipt_keeps_prepared_and_does_not_run(self):
        def crash(args):
            if args[0] == '/usr/bin/systemd-run': raise SystemExit('合成崩溃')
        self.os.hook = crash
        with self.assertRaises(SystemExit): self.arranged()
        self.os.hook = lambda _: None; count = len(self.os.calls)
        self.assertEqual(self.queue().schedule(self.params, caller_uid=501)['phase'], 'prepared'); self.assertEqual(len(self.os.calls), count)
        self.wall += 60; self.mono += 60; self.assertEqual(self.queue().fire('action-1')['phase'], 'prepared'); self.assertEqual(self.power_calls(), [])
    def test_cancel_revokes_record_before_stopping_only_own_timer(self):
        value = self.arranged(); observed = []
        # 取消持有排他锁，改从独立只读SQLite核对撤销已先提交。
        def inspect(args):
            if args[:2] == ['/usr/bin/systemctl', 'stop']:
                with sqlite3.connect('file:' + str(self.root / 'power.sqlite') + '?mode=ro', uri=True) as db:
                    observed.append(db.execute('SELECT phase FROM power_actions').fetchone()[0])
        self.os.hook = inspect; cancelled = self.queue().cancel(self.reference(), caller_uid=501)
        self.assertEqual(observed, ['cancelled']); self.assertTrue(cancelled['execution_revoked']); self.assertTrue(cancelled['timer_stop_confirmed'])
        self.assertEqual([args for args in self.os.calls if args[:2] == ['/usr/bin/systemctl', 'stop']], [['/usr/bin/systemctl', 'stop', value['unit'] + '.timer']])
        self.wall += 60; self.mono += 60; self.assertEqual(self.queue().fire('action-1')['phase'], 'cancelled'); self.assertEqual(self.power_calls(), [])
    def test_cancel_stop_failure_preserves_revocation_without_claiming_timer_removed(self):
        self.arranged(); self.os.fail = 'systemctl'; value = self.queue().cancel(self.reference(), caller_uid=501)
        self.assertEqual(value['phase'], 'cancelled'); self.assertTrue(value['execution_revoked']); self.assertFalse(value['timer_stop_confirmed'])
        self.os.fail = None; self.wall += 60; self.mono += 60; self.queue().fire('action-1'); self.assertEqual(self.power_calls(), [])
    def test_cancel_after_safe_window_or_dispatch_is_not_accepted(self):
        self.arranged(); self.wall += 55; self.mono += 55
        with self.assertRaises(ValueError): self.queue().cancel(self.reference(), caller_uid=501)
        self.wall += 5; self.mono += 5; self.queue().fire('action-1')
        with self.assertRaises(ValueError): self.queue().cancel(self.reference(), caller_uid=501)
    def test_dispatch_records_once_and_is_never_power_confirmation(self):
        self.arranged(); self.wall += 60; self.mono += 60
        value = self.queue().fire('action-1'); self.assertEqual(value['phase'], 'sent')
        self.assertEqual(self.power_calls(), [['/usr/sbin/shutdown', '-r', 'now']])
        self.assertFalse(value['power_confirmed']); self.assertFalse(value['business_verified'])
        self.queue().fire('action-1'); self.assertEqual(len(self.power_calls()), 1)
        self.boot = NEXT_BOOT; self.assertEqual(self.queue().status(self.reference(), caller_uid=501)['current_boot'], NEXT_BOOT)
        self.assertFalse(self.queue().status(self.reference(), caller_uid=501)['power_confirmed'])
    def test_poweroff_uses_only_fixed_poweroff_command(self):
        self.params['action'] = 'poweroff'; self.arranged(); self.wall += 60; self.mono += 60; self.queue().fire('action-1')
        self.assertEqual(self.power_calls(), [['/usr/sbin/shutdown', '-P', 'now']])
    def test_early_late_boot_change_revocation_and_clock_jump_prevent_dispatch(self):
        cases = ('early', 'late', 'boot', 'revoked', 'expired', 'clock')
        for case in cases:
            with self.subTest(case=case):
                self.root = Path(self.tmp.name).resolve() / case; self.os = SystemFixture(); self.wall = 1000.; self.mono = 200.; self.boot = BOOT
                self.policy.update(enabled=True, expires_at=1300); self.arranged(); self.wall += 60; self.mono += 60
                if case == 'early': self.wall -= 10; self.mono -= 10
                elif case == 'late': self.wall += 31; self.mono += 31
                elif case == 'boot': self.boot = NEXT_BOOT
                elif case == 'revoked': self.policy['enabled'] = False
                elif case == 'expired': self.policy['expires_at'] = self.wall - 1
                elif case == 'clock': self.wall += 10
                self.assertEqual(self.queue().fire('action-1')['phase'], 'rejected'); self.assertEqual(self.power_calls(), [])
    def test_crash_after_dispatch_intent_is_never_reexecuted(self):
        self.arranged(); self.wall += 60; self.mono += 60
        def crash(args):
            if args[0] == '/usr/sbin/shutdown': raise SystemExit('已写发送意图后崩溃')
        self.os.hook = crash
        with self.assertRaises(SystemExit): self.queue().fire('action-1')
        self.os.hook = lambda _: None; self.assertEqual(self.queue().fire('action-1')['phase'], 'firing'); self.assertEqual(len(self.power_calls()), 1)
    def test_policy_or_boot_change_during_global_query_is_rechecked_before_timer(self):
        for case in ('policy', 'boot'):
            self.root = Path(self.tmp.name).resolve() / case; self.boot = BOOT; self.policy['enabled'] = True; self.os = SystemFixture()
            def change(args):
                if args[0] == '/usr/bin/busctl':
                    if case == 'policy': self.policy['enabled'] = False
                    else: self.boot = NEXT_BOOT
            self.os.hook = change
            with self.subTest(case=case), self.assertRaises(ValueError): self.arranged()
            self.assertFalse(any(args[0] == '/usr/bin/systemd-run' for args in self.os.calls))
    def test_global_plan_appearing_before_dispatch_blocks_only_our_action(self):
        self.arranged(); self.wall += 60; self.mono += 60; self.os.foreign = ['reboot', 2000000000]
        self.assertEqual(self.queue().fire('action-1')['phase'], 'rejected'); self.assertEqual(self.power_calls(), [])
        self.assertFalse(any('-c' in args for args in self.os.calls))
    def test_condition_change_after_durable_firing_intent_is_rechecked_before_power(self):
        for case in ('policy', 'boot', 'expired', 'global'):
            with self.subTest(case=case):
                self.root = Path(self.tmp.name).resolve() / ('commit-' + case); self.os = SystemFixture()
                self.wall = 1000.; self.mono = 200.; self.boot = BOOT; self.policy.update(enabled=True, expires_at=1300)
                self.arranged(); self.wall += 60; self.mono += 60; queue = self.queue(); original = queue.phase
                def committed(db, action_id, phase, **kwargs):
                    original(db, action_id, phase, **kwargs)
                    if phase == 'firing':
                        if case == 'policy': self.policy['enabled'] = False
                        elif case == 'boot': self.boot = NEXT_BOOT
                        elif case == 'expired': self.wall += 31; self.mono += 31
                        else: self.os.foreign = ['poweroff', 2000000000]
                with patch.object(queue, 'phase', side_effect=committed): value = queue.fire('action-1')
                self.assertEqual(value['phase'], 'rejected'); self.assertEqual(self.power_calls(), [])
    def test_private_storage_rejects_symlink_database_or_lock_and_public_directory(self):
        for case in ('database', 'lock', 'mode'):
            self.root = Path(self.tmp.name).resolve() / case; self.root.mkdir(mode=0o700)
            if case == 'mode': self.root.chmod(0o755)
            else:
                target = Path(self.tmp.name) / (case + '-target'); target.write_text('不可改动')
                (self.root / ('power.sqlite' if case == 'database' else 'power.lock')).symlink_to(target)
            with self.subTest(case=case), self.assertRaises(ValueError): self.arranged()
        self.assertEqual(self.os.calls, [])
    def test_timer_waits_for_concurrent_reader_then_revalidates_without_resending(self):
        self.arranged(); self.wall += 60; self.mono += 60
        values, failures = [], []; entered = threading.Event()
        def fire():
            entered.set()
            try: values.append(self.queue().fire('action-1'))
            except Exception as error: failures.append(error)
        with self.queue().journal():
            worker = threading.Thread(target=fire); worker.start(); self.assertTrue(entered.wait(2))
            time.sleep(.06)
            self.assertTrue(worker.is_alive(), '唯一触发须等待当前读取释放锁')
        worker.join(3); self.assertFalse(worker.is_alive()); self.assertEqual(failures, [])
        self.assertEqual(values[0]['phase'], 'sent'); self.assertEqual(len(self.power_calls()), 1)
    def test_authority_revoked_during_reader_lock_wait_blocks_dispatch(self):
        self.arranged(); self.wall += 60; self.mono += 60; values, failures = [], []
        def fire():
            try: values.append(self.queue().fire('action-1'))
            except Exception as error: failures.append(error)
        with self.queue().journal():
            worker = threading.Thread(target=fire); worker.start(); time.sleep(.06)
            self.policy['enabled'] = False
        worker.join(3); self.assertFalse(worker.is_alive()); self.assertEqual(failures, [])
        self.assertEqual(values[0]['phase'], 'rejected'); self.assertEqual(self.power_calls(), [])
    def test_global_plan_added_during_real_sqlite_exclusive_wait_is_not_overwritten(self):
        self.arranged(); self.wall += 60; self.mono += 60; queue = self.queue(); original = queue.phase
        ready, proceed, attempting = threading.Event(), threading.Event(), threading.Event()
        values, failures = [], []
        def committed(db, action_id, phase, **kwargs):
            if phase == 'firing':
                ready.set()
                if not proceed.wait(3): raise AssertionError('未释放本轮SQL提交入口')
                attempting.set()
            original(db, action_id, phase, **kwargs)
        def fire():
            try: values.append(queue.fire('action-1'))
            except Exception as error: failures.append(error)
        blocker = None
        with patch.object(queue, 'phase', side_effect=committed):
            worker = threading.Thread(target=fire); worker.start()
            try:
                self.assertTrue(ready.wait(3))
                blocker = sqlite3.connect(self.root / 'power.sqlite', timeout=2); blocker.execute('BEGIN EXCLUSIVE')
                proceed.set(); self.assertTrue(attempting.wait(3)); time.sleep(.06)
                self.assertTrue(worker.is_alive(), '原提交须实际等待另一个SQLite连接')
                self.assertEqual(self.power_calls(), [])
                self.os.foreign = ['reboot', 2000000000]
            finally:
                proceed.set()
                if blocker is not None: blocker.rollback(); blocker.close()
                worker.join(4)
        self.assertFalse(worker.is_alive()); self.assertEqual(failures, [])
        self.assertEqual(values[0]['phase'], 'rejected'); self.assertEqual(self.power_calls(), [])
