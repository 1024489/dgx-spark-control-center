"""恢复草案提交时固定受控角色与连接配置。"""
import fcntl
import os
import tempfile
import threading
import unittest
from pathlib import Path
from controller.daemon import ControllerServer
from controller.rpc import RPCService


class RecoveryDraftGuardTests(unittest.TestCase):
    def test_completion_guard_holds_both_control_and_reader_setup_locks(self):
        with tempfile.TemporaryDirectory(prefix='completion-guard-',dir='/private/tmp') as folder:
            root=Path(folder);server=ControllerServer(root,RPCService(root))
            try:
                self.assertTrue(callable(server.service.recovery_control_guard))
                with server.recovery_control_guard() as check:
                    for name in ('control-setup.lock','reader-setup.lock'):
                        fd=os.open(root/name,os.O_RDWR|os.O_NOFOLLOW)
                        try:
                            with self.assertRaises(BlockingIOError):fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                        finally:os.close(fd)
                    check()
            finally:server.server.server_close();server.lock.close()

    def test_completion_guard_detects_replaced_control_lock(self):
        with tempfile.TemporaryDirectory(prefix='completion-guard-',dir='/private/tmp') as folder:
            root=Path(folder);server=ControllerServer(root,RPCService(root))
            try:
                with server.recovery_control_guard() as check:
                    (root/'control-setup.lock').rename(root/'old-control-lock');(root/'control-setup.lock').touch(mode=0o600)
                    with self.assertRaises(ValueError):check()
            finally:server.server.server_close();server.lock.close()

    def test_role_update_and_reader_setup_cannot_cross_guard(self):
        with tempfile.TemporaryDirectory(prefix='recovery-guard-',dir='/private/tmp') as folder:
            root=Path(folder);server=ControllerServer(root,RPCService(root));started=threading.Event();finished=threading.Event()
            def revoke():
                started.set();server.roles[os.geteuid()]='viewer';finished.set()
            try:
                with server.recovery_draft_guard():
                    thread=threading.Thread(target=revoke);thread.start();self.assertTrue(started.wait(2));self.assertFalse(finished.wait(.1))
                    fd=os.open(root/'reader-setup.lock',os.O_RDWR|os.O_NOFOLLOW)
                    try:
                        with self.assertRaises(BlockingIOError):fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                    finally:os.close(fd)
                thread.join(2);self.assertTrue(finished.is_set());self.assertEqual(server.roles[os.geteuid()],'viewer')
            finally:server.server.server_close();server.lock.close()


    def test_readonly_change_waits_and_replaced_lock_is_detected(self):
        with tempfile.TemporaryDirectory(prefix='recovery-guard-',dir='/private/tmp') as folder:
            root=Path(folder);service=RPCService(root);server=ControllerServer(root,service);started=threading.Event();finished=threading.Event()
            def restrict():started.set();service.read_only=True;finished.set()
            try:
                with server.recovery_draft_guard() as check:
                    thread=threading.Thread(target=restrict);thread.start();self.assertTrue(started.wait(2));self.assertFalse(finished.wait(.1))
                    (root/'reader-setup.lock').rename(root/'old-lock');(root/'reader-setup.lock').touch(mode=0o600)
                    with self.assertRaises(ValueError):check()
                thread.join(2);self.assertTrue(finished.is_set());self.assertTrue(service.read_only)
            finally:server.server.server_close();server.lock.close()

if __name__=='__main__':unittest.main()
