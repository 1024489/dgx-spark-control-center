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

if __name__=='__main__':unittest.main()
