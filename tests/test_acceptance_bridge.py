"""隔离GUI通道只能传固定管理协议，不能执行采样脚本或设备动作。"""
import json
import unittest
import os
import signal
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from acceptance_bridge import checked_request, control_command


class AcceptanceBridgeTests(unittest.TestCase):
    def encoded(self, method='system.capabilities', params=None):
        return json.dumps(dict(version=1, id='acceptance', method=method, params=params or {})).encode()

    def test_exact_control_command_and_read(self):
        request = checked_request(control_command, self.encoded())
        self.assertEqual(request['method'], 'system.capabilities')

    def test_other_shell_commands_and_sampler_scripts_are_rejected(self):
        for command in ['true', 'python3 -B -', control_command+'; id', control_command+' ', '']:
            with self.subTest(command=command), self.assertRaises(ValueError): checked_request(command, self.encoded())

    def test_device_operations_are_rejected_even_with_valid_json(self):
        for action in ['apply_mode', 'verify_recipe_model', 'verify_recipe_runtime', 'recipe_save']:
            with self.subTest(action=action), self.assertRaises(ValueError):
                checked_request(control_command, self.encoded('tasks.submit', dict(key='key', action=action, payload={})))

    def test_schedule_and_inspection_submissions_are_allowed(self):
        for action in ['schedule_save', 'schedule_archive', 'inspect']:
            self.assertEqual(checked_request(control_command, self.encoded('tasks.submit', dict(key='key', action=action, payload={})))['params']['action'], action)

    def test_unknown_methods_and_wrong_envelopes_are_rejected(self):
        for raw in [self.encoded('nodes.power'), b'[]', b'null', b'{}', b'not json', b'x'*1048577]:
            with self.subTest(raw=raw[:20]), self.assertRaises(ValueError): checked_request(control_command, raw)

    def test_withdrawal_cannot_target_device_actions(self):
        with self.assertRaises(ValueError): checked_request(control_command, self.encoded('tasks.withdraw', dict(action='apply_mode')))

    def test_schedule_reads_pass_original_cursor_and_revision(self):
        payload = dict(schedule_id='schedule-1', revision=2)
        self.assertEqual(checked_request(control_command, self.encoded('schedules.get', payload))['params'], payload)

    def test_maintenance_recovery_preflight_is_read_only(self):
        payload = dict(task_id='a'*32)
        self.assertEqual(checked_request(control_command, self.encoded('maintenance.recovery.preflight', payload))['params'], payload)
        with self.assertRaises(ValueError): checked_request(control_command, self.encoded('maintenance.recovery.submit', payload))

    def test_malformed_action_type_is_a_clean_protocol_rejection(self):
        for action in [[], {}, True, None]:
            with self.subTest(action=action), self.assertRaises(ValueError):
                checked_request(control_command, self.encoded('tasks.submit', dict(action=action)))

    @unittest.skipUnless(os.environ.get('SPARK_ACCEPTANCE_REPOSITORY'), '须显式指定隔离候选源码')
    def test_real_daemon_exits_after_signal_and_releases_socket(self):
        with tempfile.TemporaryDirectory(prefix='bridge-exit-', dir='/private/tmp') as temporary:
            root = Path(temporary)
            (root/'.sparkmanager-fixture').write_text('sparkmanager.gui-fixture.v1\n')
            command = [sys.executable]
            if os.environ.get('SPARK_ACCEPTANCE_COVERAGE_CONFIG'):
                command += ['-m','coverage','run','--rcfile',os.environ['SPARK_ACCEPTANCE_COVERAGE_CONFIG']]
            command += [str(Path(__file__).with_name('acceptance_bridge.py')), 'serve', os.environ['SPARK_ACCEPTANCE_REPOSITORY'], str(root)]
            process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                deadline = time.monotonic()+5
                while not (root/'backend/control.sock').exists() and process.poll() is None and time.monotonic()<deadline: time.sleep(.02)
                self.assertTrue((root/'backend/control.sock').exists())
                process.send_signal(signal.SIGTERM)
                try: _, errors = process.communicate(timeout=5)
                except subprocess.TimeoutExpired: self.fail('终止信号后候选守护进程未退出')
                self.assertEqual(process.returncode, 0, errors.decode())
                self.assertFalse((root/'backend/control.sock').exists())
            finally:
                if process.poll() is None: process.kill()
                process.communicate(timeout=5)

    def test_backend_symlink_is_rejected_without_touching_target(self):
        from acceptance_bridge import validate_fixture_root
        with tempfile.TemporaryDirectory(dir='/private/tmp') as temporary:
            root = Path(temporary); (root/'.sparkmanager-fixture').write_text('sparkmanager.gui-fixture.v1\n')
            sentinel = root/'sentinel'; sentinel.mkdir(); (sentinel/'keep').write_text('unchanged')
            (root/'backend').symlink_to(sentinel, target_is_directory=True)
            with self.assertRaises(ValueError): validate_fixture_root(root)
            self.assertEqual(sorted(p.name for p in sentinel.iterdir()), ['keep'])

    def test_unmarked_root_is_rejected(self):
        from acceptance_bridge import validate_fixture_root
        with tempfile.TemporaryDirectory(dir='/private/tmp') as temporary:
            with self.assertRaises(ValueError): validate_fixture_root(Path(temporary))

    def test_failed_or_mismatched_save_does_not_consume_fault_marker(self):
        from acceptance_bridge import should_suppress
        with tempfile.TemporaryDirectory(dir='/private/tmp') as temporary:
            root = Path(temporary); marker = root/'suppress-next-save'; marker.touch()
            request = checked_request(control_command, self.encoded('tasks.submit', dict(action='schedule_save',key='k',payload={})))
            for response in [dict(ok=False), dict(version=1,id='wrong',ok=True,result={})]:
                self.assertFalse(should_suppress(root, request, response)); self.assertTrue(marker.exists())

    def test_only_one_concurrent_successful_save_consumes_fault_marker(self):
        from acceptance_bridge import should_suppress
        with tempfile.TemporaryDirectory(dir='/private/tmp') as temporary:
            root=Path(temporary); (root/'suppress-next-save').touch()
            request=checked_request(control_command,self.encoded('tasks.submit',dict(action='schedule_save',key='k',payload={})))
            response=dict(version=1,id='acceptance',ok=True,result=dict(id='task',actor='uid:'+str(os.geteuid()),action='schedule_save',idem_key='k',payload={},status='succeeded'))
            with ThreadPoolExecutor(max_workers=8) as pool: results=list(pool.map(lambda _:should_suppress(root,request,response),range(32)))
            self.assertEqual(sum(results),1)

    def test_backup_fixed_methods_and_tasks_are_allowed(self):
        for method in ['backups.list','backups.get','backups.chunk','backups.access']:
            self.assertEqual(checked_request(control_command,self.encoded(method))['method'],method)
        for action in ['create_backup','verify_backup']:
            self.assertEqual(checked_request(control_command,self.encoded('tasks.submit',dict(key='backup',action=action,payload={})))['params']['action'],action)

    def test_private_backup_and_restore_products_are_accepted_but_unknown_members_reject(self):
        from acceptance_bridge import validate_fixture_root
        with tempfile.TemporaryDirectory(dir='/private/tmp') as temporary:
            root=Path(temporary);(root/'.sparkmanager-fixture').write_text('sparkmanager.gui-fixture.v1\n')
            backend=root/'backend';backend.mkdir(mode=0o700);archives=backend/'backups';archives.mkdir(mode=0o700)
            archive=archives/('a'*32+'.sparkbackup');archive.write_bytes(b'archive');archive.chmod(0o600)
            stage=archives/'.backup-transient';stage.mkdir(mode=0o700);(stage/'control.sqlite').write_bytes(b'db');(stage/'control.sqlite').chmod(0o600)
            parent=backend/'restore-checks';parent.mkdir(mode=0o700);target=parent/('b'*32);target.mkdir(mode=0o700)
            for name in ['RESTORE_OFFLINE.json','control.sqlite','restore-report.json']:
                p=target/name;p.write_bytes(b'{}');p.chmod(0o600)
            self.assertEqual(validate_fixture_root(root),root)
            (target/'control.json').write_bytes(b'{}')
            with self.assertRaises(ValueError):validate_fixture_root(root)

    def test_backup_symlink_hardlink_and_public_permissions_are_rejected(self):
        from acceptance_bridge import validate_fixture_root
        for defect in ['symlink','hardlink','permissions']:
            with self.subTest(defect=defect),tempfile.TemporaryDirectory(dir='/private/tmp') as temporary:
                root=Path(temporary);(root/'.sparkmanager-fixture').write_text('sparkmanager.gui-fixture.v1\n')
                backend=root/'backend';backend.mkdir(mode=0o700);archives=backend/'backups';archives.mkdir(mode=0o700)
                outside=root/'outside';outside.write_bytes(b'unchanged');outside.chmod(0o600);p=archives/('a'*32+'.sparkbackup')
                if defect=='symlink':p.symlink_to(outside)
                elif defect=='hardlink':os.link(outside,p)
                else:p.write_bytes(b'archive');p.chmod(0o644)
                with self.assertRaises(ValueError):validate_fixture_root(root)
                self.assertEqual(outside.read_bytes(),b'unchanged')

    def test_queued_backup_response_suppression_is_once_and_exact(self):
        from acceptance_bridge import should_suppress
        with tempfile.TemporaryDirectory(dir='/private/tmp') as temporary:
            root=Path(temporary);marker=root/'suppress-next-backup';marker.touch()
            request=checked_request(control_command,self.encoded('tasks.submit',dict(action='create_backup',key='backup-key',payload={})))
            task=dict(id='a'*32,actor='uid:'+str(os.geteuid()),action='create_backup',idem_key='backup-key',payload={},status='failed')
            response=dict(version=1,id='acceptance',ok=True,result=task)
            self.assertFalse(should_suppress(root,request,response));self.assertTrue(marker.exists())
            task['status']='queued';self.assertTrue(should_suppress(root,request,response));self.assertFalse(marker.exists());self.assertFalse(should_suppress(root,request,response))

    def test_delay_is_only_for_successful_backup_chunks(self):
        from acceptance_bridge import response_delay
        with tempfile.TemporaryDirectory(dir='/private/tmp') as temporary:
            root=Path(temporary);(root/'delay-backup-chunks').touch()
            chunk=dict(method='backups.chunk');self.assertEqual(response_delay(root,chunk,dict(ok=True)),3)
            self.assertEqual(response_delay(root,chunk,dict(ok=False)),0)
            self.assertEqual(response_delay(root,dict(method='system.capabilities'),dict(ok=True)),0)

    def test_completed_backup_stage_disappearing_during_scan_is_not_protocol_failure(self):
        from acceptance_bridge import validate_fixture_root
        with tempfile.TemporaryDirectory(dir='/private/tmp') as temporary:
            root=Path(temporary);(root/'.sparkmanager-fixture').write_text('sparkmanager.gui-fixture.v1\n')
            backend=root/'backend';backend.mkdir(mode=0o700);archives=backend/'backups';archives.mkdir(mode=0o700)
            stage=archives/'.backup-completed';stage.mkdir(mode=0o700);original=Path.lstat
            def remove_after_read(path,*args,**kwargs):
                result=original(path,*args,**kwargs)
                if path==stage:stage.rmdir()
                return result
            with patch.object(Path,'lstat',remove_after_read):self.assertEqual(validate_fixture_root(root),root)

    def test_storage_fixed_queries_and_cleanup_action_are_allowed(self):
        for method in ['storage.summary','storage.list','storage.cleanup.preview']:
            self.assertEqual(checked_request(control_command,self.encoded(method))['method'],method)
        for method in ['tasks.submit','tasks.withdraw']:
            self.assertEqual(checked_request(control_command,self.encoded(method,dict(key='storage',action='cleanup_backup',payload={})))['params']['action'],'cleanup_backup')

    def test_only_exact_private_cleanup_quarantine_name_is_accepted(self):
        from acceptance_bridge import validate_fixture_root
        with tempfile.TemporaryDirectory(dir='/private/tmp') as temporary:
            root=Path(temporary);(root/'.sparkmanager-fixture').write_text('sparkmanager.gui-fixture.v1\n')
            backend=root/'backend';backend.mkdir(mode=0o700);archives=backend/'backups';archives.mkdir(mode=0o700)
            stage=archives/('.retiring-'+'a'*32+'.sparkbackup');stage.write_bytes(b'archive');stage.chmod(0o600)
            self.assertEqual(validate_fixture_root(root),root)
            stage.rename(archives/'.retiring-invalid.sparkbackup')
            with self.assertRaises(ValueError):validate_fixture_root(root)

    def test_cleanup_receipt_suppression_and_preview_delay_are_exact(self):
        from acceptance_bridge import should_suppress,response_delay
        with tempfile.TemporaryDirectory(dir='/private/tmp') as temporary:
            root=Path(temporary);marker=root/'suppress-next-cleanup';marker.touch();(root/'delay-storage-preview').touch()
            request=checked_request(control_command,self.encoded('tasks.submit',dict(action='cleanup_backup',key='cleanup-key',payload={})))
            task=dict(id='a'*32,actor='uid:'+str(os.geteuid()),action='cleanup_backup',idem_key='cleanup-key',payload={},status='failed')
            response=dict(version=1,id='acceptance',ok=True,result=task)
            self.assertFalse(should_suppress(root,request,response));self.assertTrue(marker.exists())
            task['status']='queued';self.assertTrue(should_suppress(root,request,response));self.assertFalse(marker.exists())
            self.assertEqual(response_delay(root,dict(method='storage.cleanup.preview'),dict(ok=True)),7)
            self.assertEqual(response_delay(root,dict(method='storage.cleanup.preview'),dict(ok=False)),0)
