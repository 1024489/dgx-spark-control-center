"""独立网络子进程必须限制总耗时和输出，并回收自己创建的进程组。"""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from agents import download_worker


class DownloadWorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.children=[];original=subprocess.Popen
        def start(*args,**kwargs):
            child=original(*args,**kwargs);self.children.append(child);return child
        self.launch=patch.object(download_worker.subprocess,'Popen',side_effect=start);self.launch.start();self.addCleanup(self.launch.stop)
        self.addCleanup(self.assert_reaped)

    def assert_reaped(self):
        for child in self.children:self.assertIsNotNone(child.poll(),'网络子进程必须已回收')

    def script(self,body):
        path=self.root/('worker-'+str(len(list(self.root.iterdir())))+'.py');path.write_text(body)
        return [sys.executable,'-I',str(path)]

    def run_script(self,body,*,timeout=2,**changes):
        request=dict(url='https://models.example.org/file',total_size=8,offset=4,length=4,allowed_hosts=['models.example.org'],etag='"v1"');request.update(changes)
        with patch.object(download_worker,'worker_command',return_value=self.script(body)):
            return download_worker.fetch_block_isolated(timeout=timeout,**request)

    def reply(self,*,data=b'efgh',**changes):
        header=dict(offset=4,total_size=8,source_host='models.example.org',etag='"v1"',resume_supported=True);header.update(changes)
        return 'import sys\nsys.stdin.buffer.read()\nsys.stdout.buffer.write('+repr(json.dumps(header).encode()+b'\n'+data)+')\n'

    def test_complete_binary_reply_preserves_metadata_and_reaps(self):
        result=self.run_script(self.reply(data=b'\x00\xff\n\r'))
        self.assertEqual(result,dict(data=b'\x00\xff\n\r',offset=4,total_size=8,source_host='models.example.org',etag='"v1"',resume_supported=True))

    def test_bad_metadata_lengths_and_extra_bytes_are_rejected(self):
        for body in [self.reply(offset=0),self.reply(total_size=9),self.reply(source_host='other.example.org'),self.reply(etag='"changed"'),self.reply(resume_supported=False),self.reply(data=b'efg'),self.reply(data=b'efghi'),'import sys\nsys.stdout.buffer.write(b"invalid\\nbody")\n',self.reply().replace('sys.stdin.buffer.read()','sys.exit(3)')]:
            with self.subTest(body=body),self.assertRaises(ValueError):self.run_script(body)

    def test_blocked_dns_and_trickled_output_have_total_deadline(self):
        bodies=['import time\ntime.sleep(30)\n','import sys,time\nsys.stdin.buffer.read()\nwhile True:\n sys.stdout.buffer.write(b"x");sys.stdout.buffer.flush();time.sleep(.03)\n']
        for body in bodies:
            started=time.monotonic()
            with self.subTest(body=body),self.assertRaises(ValueError):self.run_script(body,timeout=.2)
            self.assertLess(time.monotonic()-started,2)

    def test_actual_fetcher_blocked_in_resolver_is_killed_by_parent(self):
        marker=self.root/'dns-entered'
        prefix='import sys,time\nsys.path.insert(0,'+repr(str(Path(download_worker.__file__).resolve().parent.parent))+')\nfrom agents import download_worker as m,download_network as n\n'
        body=prefix+'def blocked(*a,**kw):\n open('+repr(str(marker))+',"w").write("entered")\n time.sleep(30)\nn.socket.getaddrinfo=blocked\nm.worker_main()\n'
        started=time.monotonic()
        with self.assertRaises(ValueError):self.run_script(body,timeout=.4)
        self.assertEqual(marker.read_text(),'entered');self.assertLess(time.monotonic()-started,2)

    def test_output_flood_is_bounded_and_process_is_reaped(self):
        with self.assertRaises(ValueError):self.run_script('import sys\nsys.stdout.buffer.write(b"x"*(5*1024*1024))\nsys.stdout.buffer.flush()\n')

    def test_invalid_request_or_timeout_never_starts_process(self):
        for changes in [dict(offset=8),dict(offset=True),dict(etag=None),dict(length=0),dict(allowed_hosts=['127.0.0.1']),dict(timeout=True),dict(timeout=0),dict(timeout=31),dict(timeout=float('nan'))]:
            with self.subTest(changes=changes),self.assertRaises(ValueError):self.run_script(self.reply(),**changes)
        self.assertEqual(self.children,[])

    def test_worker_entry_uses_fetcher_and_keeps_errors_off_stdout(self):
        prefix='import sys\nsys.path.insert(0,'+repr(str(Path(download_worker.__file__).resolve().parent.parent))+')\nfrom agents import download_worker as m\n'
        body=prefix+'m.fetch_block=lambda *a,**kw:dict(data=b"efgh",offset=4,total_size=8,source_host="models.example.org",etag=\'"v1"\',resume_supported=True)\nm.worker_main()\n'
        self.assertEqual(self.run_script(body)['data'],b'efgh')
        with self.assertRaises(ValueError):self.run_script(prefix+'m.fetch_block=lambda *a,**kw:(_ for _ in ()).throw(ValueError("secret-signature"))\nm.worker_main()\n')

    def test_timeout_kills_descendant_in_same_group(self):
        pidfile=self.root/'descendant.pid'
        body='import subprocess,sys,time\np=subprocess.Popen([sys.executable,"-c","import time;time.sleep(30)"])\nopen('+repr(str(pidfile))+',"w").write(str(p.pid))\ntime.sleep(30)\n'
        with self.assertRaises(ValueError):self.run_script(body,timeout=.3)
        pid=int(pidfile.read_text())
        # 子孙由本次专属进程组杀死；macOS可能短暂留给系统回收僵尸元数据。
        check=subprocess.run(['/bin/ps','-o','stat=','-p',str(pid)],capture_output=True,text=True,timeout=2)
        self.assertTrue(check.returncode!=0 or check.stdout.strip().startswith('Z'),check.stdout)

    def test_worker_has_its_own_hard_deadline_after_parent_process_dies(self):
        marker=self.root/'orphan-dns.pid';root=str(Path(download_worker.__file__).resolve().parent.parent)
        child='import sys,time,os\nsys.path.insert(0,'+repr(root)+')\nfrom agents import download_worker as m,download_network as n\nm.NETWORK_HARD_TIMEOUT=.35\ndef blocked(*a,**kw):\n open('+repr(str(marker))+',"w").write(str(os.getpid()))\n time.sleep(30)\nn.socket.getaddrinfo=blocked\nm.worker_main()\n'
        command=self.script(child)
        parent='import sys,time,threading,os\nsys.path.insert(0,'+repr(root)+')\nfrom agents import download_worker as m\nm.worker_command=lambda:'+repr(command)+'\nt=threading.Thread(target=lambda:m.fetch_block_isolated("https://models.example.org/file",total_size=8,offset=0,length=4,allowed_hosts=["models.example.org"],timeout=12))\nt.start()\nlimit=time.monotonic()+3\nwhile not os.path.exists('+repr(str(marker))+') and time.monotonic()<limit:time.sleep(.01)\nos._exit(17 if os.path.exists('+repr(str(marker))+') else 18)\n'
        exited=subprocess.run(self.script(parent),capture_output=True,text=True,timeout=5);self.assertEqual(exited.returncode,17,exited.stderr);pid=int(marker.read_text());active=True;deadline=time.monotonic()+2
        try:
            while time.monotonic()<deadline:
                check=subprocess.run(['/bin/ps','-o','stat=','-p',str(pid)],capture_output=True,text=True,timeout=1)
                active=check.returncode==0 and not check.stdout.strip().startswith('Z')
                if not active:break
                time.sleep(.03)
            self.assertFalse(active,'节点父进程退出后，阻塞DNS的网络子进程仍在运行')
        finally:
            try:os.killpg(pid,signal.SIGKILL)
            except ProcessLookupError:pass
