"""服务构造必须晚于真实单实例锁，失败不替换原socket。"""
import fcntl
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from controller.daemon import ControllerServer, rpc_exchange
from controller.rpc import RPCService


class DaemonFactoryTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='daemon-factory-',dir='/private/tmp');self.addCleanup(self.temp.cleanup);self.root=Path(self.temp.name)

    def start(self,factory):
        server=ControllerServer(self.root,service_factory=factory);thread=threading.Thread(target=server.serve_forever);thread.start()
        def stop():server.shutdown();thread.join(4);self.assertFalse(thread.is_alive())
        self.addCleanup(stop);return server

    def test_factory_runs_once_with_daemon_lock_already_held(self):
        calls=[]
        def factory():
            self.assertFalse((self.root/'control.sqlite').exists())
            with (self.root/'daemon.lock').open('r') as lock:
                with self.assertRaises(BlockingIOError):fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            calls.append('locked');return RPCService(self.root,inspector=lambda:dict(synthetic=True))
        self.start(factory);self.assertEqual(calls,['locked'])
        value=rpc_exchange(self.root/'control.sock',dict(version=1,id='factory',method='system.capabilities',params={}))
        self.assertTrue(value['ok'])

    def test_second_instance_never_calls_factory_or_replaces_socket(self):
        self.start(lambda:RPCService(self.root));before=(self.root/'control.sock').stat();calls=[]
        def duplicate():calls.append(True);raise AssertionError('第二实例不能执行任何迁移或服务初始化')
        with self.assertRaisesRegex(RuntimeError,'已运行'):ControllerServer(self.root,service_factory=duplicate)
        after=(self.root/'control.sock').stat();self.assertEqual((before.st_dev,before.st_ino),(after.st_dev,after.st_ino));self.assertFalse(calls)

    def test_factory_failure_releases_lock_without_touching_existing_socket_path(self):
        path=self.root/'control.sock';path.write_text('原现场')
        def fail():raise RuntimeError('夹具服务初始化未完成')
        with self.assertRaisesRegex(RuntimeError,'夹具服务初始化'):ControllerServer(self.root,service_factory=fail)
        self.assertEqual(path.read_text(),'原现场')
        with (self.root/'daemon.lock').open('r') as lock:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)

    def test_ambiguous_or_missing_factory_is_rejected_before_creating_state(self):
        for values in ({},dict(service=object(),service_factory=lambda:None),dict(service_factory='invalid')):
            root=self.root/'未创建'
            with self.subTest(values=values),self.assertRaises(ValueError):ControllerServer(root,**values)
            self.assertFalse(root.exists())

    def test_real_main_second_process_cannot_initialize_database_before_lock(self):
        project=Path(__file__).resolve().parents[1]
        setup='import sys\nsys.path.insert(0,'+repr(str(project))+')\nimport controller.daemon as daemon\nsys.argv=["factory-main","--data-dir",'+repr(str(self.root))+']\n'
        first=subprocess.Popen([sys.executable,'-I','-B','-c',setup+'daemon.main()\n'],stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        try:
            deadline=time.monotonic()+5
            while not (self.root/'control.sock').exists() and first.poll() is None and time.monotonic()<deadline:time.sleep(.01)
            self.assertTrue((self.root/'control.sock').exists())
            marker=self.root/'unexpected-service-construction'
            instrument='from pathlib import Path\noriginal=daemon.RPCService\ndef forbidden(*args,**kwargs):\n Path('+repr(str(marker))+').touch()\n return original(*args,**kwargs)\ndaemon.RPCService=forbidden\ndaemon.main()\n'
            second=subprocess.run([sys.executable,'-I','-B','-c',setup+instrument],capture_output=True,text=True,timeout=8)
            self.assertNotEqual(second.returncode,0);self.assertIn('管理服务已运行',second.stderr);self.assertFalse(marker.exists())
            response=rpc_exchange(self.root/'control.sock',dict(version=1,id='still-first',method='system.capabilities',params={}))
            self.assertTrue(response['ok']);self.assertEqual(response['result']['identity'],'uid:'+str(os.geteuid()))
        finally:
            if first.poll() is None:first.send_signal(signal.SIGTERM)
            try:out,err=first.communicate(timeout=8)
            except subprocess.TimeoutExpired:
                first.kill();first.communicate(timeout=5);self.fail('隔离服务在终止信号后未退出')
        self.assertEqual(first.returncode,0,err.decode());self.assertFalse((self.root/'control.sock').exists())
        with (self.root/'daemon.lock').open('r') as lock:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)


if __name__=='__main__':unittest.main()
