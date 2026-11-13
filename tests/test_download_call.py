"""本次调用的中断仅回收自建进程，不能据此宣称远端下载已停止。"""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from controller.fleet import run_isolated


class DownloadCallTests(unittest.TestCase):
    def test_cancelled_before_launch_never_starts_local_control_process(self):
        stop=threading.Event();stop.set()
        with tempfile.TemporaryDirectory() as temporary:
            marker=Path(temporary)/'launched';program='from pathlib import Path;Path('+repr(str(marker))+').write_text("launched")'
            with self.assertRaises(subprocess.TimeoutExpired):run_isolated([sys.executable,'-I','-c',program],input='',timeout=2,cancel_event=stop)
            self.assertFalse(marker.exists())

    def test_cancellation_reaps_only_own_call_and_keeps_unrelated_process_alive(self):
        stop=threading.Event();launched=threading.Event();outcome=[];handles=[];popen=subprocess.Popen
        unrelated=popen([sys.executable,'-I','-c','import time;time.sleep(10)'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        def create(*args,**kwargs):
            process=popen(*args,**kwargs);handles.append(process);launched.set();return process
        def invoke():
            try:outcome.append(run_isolated([sys.executable,'-I','-c','import sys,time;sys.stdin.read();time.sleep(10)'],input='fixed',timeout=4,cancel_event=stop))
            except subprocess.TimeoutExpired:outcome.append('unconfirmed')
        started=time.monotonic()
        try:
            with patch('controller.fleet.subprocess.Popen',side_effect=create):
                thread=threading.Thread(target=invoke);thread.start();self.assertTrue(launched.wait(timeout=2));stop.set();thread.join(timeout=5)
            self.assertFalse(thread.is_alive());self.assertEqual(outcome,['unconfirmed']);self.assertLess(time.monotonic()-started,2)
            self.assertEqual(len(handles),1);self.assertIsNotNone(handles[0].poll());self.assertIsNone(unrelated.poll())
        finally:
            stop.set();unrelated.terminate();unrelated.wait(timeout=3)

    def test_non_cancelled_call_keeps_exact_input_output_and_return_code(self):
        value=run_isolated([sys.executable,'-I','-c','import sys;data=sys.stdin.read();print(data);sys.exit(7)'],input='fixed',timeout=2,cancel_event=threading.Event())
        self.assertEqual(value.returncode,7);self.assertEqual(value.stdout,'fixed\n')
