"""原生下载验收超时必须回收本次后代并保留输出，不能影响旁路进程。"""
import importlib.util
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch


class NativeDownloadRunnerTests(unittest.TestCase):
    def test_timeout_reaps_fixture_child_preserves_output_and_unrelated_process(self):
        path=Path(__file__).resolve().parents[1]/'scripts/check-native-download.py'
        spec=importlib.util.spec_from_file_location('native_download_runner',path);runner=importlib.util.module_from_spec(spec);spec.loader.exec_module(runner)
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);pidfile=root/'child.pid';binary=root/'fake-checks'
            binary.write_text('#!'+sys.executable+'\nimport os,subprocess,sys,time\nfrom pathlib import Path\nchild=subprocess.Popen([sys.executable,"-c","import time;time.sleep(120)"],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,preexec_fn=lambda:os.setpgid(0,0))\nPath('+repr(str(pidfile))+').write_text(str(child.pid))\nprint("fixture-started",flush=True)\ntime.sleep(120)\n');binary.chmod(0o700)
            unrelated=subprocess.Popen([sys.executable,'-c','import time;time.sleep(120)'],start_new_session=True)
            original=subprocess.Popen.communicate
            def bounded(process,input=None,timeout=None):return original(process,input,timeout=min(timeout,2.) if timeout is not None else None)
            argv=['check','--checks-binary',str(binary),'--repository',str(root),'--python',sys.executable,'--output',str(root/'output')]
            try:
                with patch.object(sys,'argv',argv),patch.object(subprocess.Popen,'communicate',new=bounded):
                    with self.assertRaises(subprocess.TimeoutExpired):runner.main()
                self.assertTrue(pidfile.exists());pid=int(pidfile.read_text());deadline=time.monotonic()+2
                def alive():
                    try:os.kill(pid,0);return True
                    except ProcessLookupError:return False
                while alive() and time.monotonic()<deadline:time.sleep(.03)
                self.assertFalse(alive(),'超时后Python后代仍在运行')
                self.assertIsNone(unrelated.poll(),'本次超时不能终止旁路进程')
                logs=list((root/'output').glob('native-download-proof-*/*.log'));self.assertTrue(logs,'超时也要保存已有输出');self.assertIn('fixture-started',logs[0].read_text())
            finally:
                if pidfile.exists():
                    try:os.kill(int(pidfile.read_text()),signal.SIGKILL)
                    except ProcessLookupError:pass
                unrelated.kill();unrelated.wait(timeout=3)
