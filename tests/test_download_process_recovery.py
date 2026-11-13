"""两个独立节点进程验证真实os._exit、SQLite热日志与不重复发布。"""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


PROGRAM='''import hashlib,json,os,sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from agents import download_staging as m
config=json.loads(Path(sys.argv[2]).read_text());phase=sys.argv[3]
def reply(offset):
 return dict(data=b'abcd' if offset==0 else b'efgh',offset=offset,total_size=8,source_host='models.example.org',etag='"v1"',resume_supported=True)
if phase=='recover':
 with m.DownloadStaging(**config) as session:
  prior=session.progress();before=session.recover_file(0)['committed_bytes']
  if before<8:session.append(0,reply(before))
  receipt=session.publish();again=session.publish()
  print(json.dumps(dict(before=before,prior_published=prior['published'],receipt=receipt,same_receipt=receipt==again,content_sha256=hashlib.sha256(Path(receipt['payload_path'],'weights.bin').read_bytes()).hexdigest())))
else:
 with m.DownloadStaging(**dict(config,create=True)) as session:session.recover_file(0);session.append(0,reply(0))
 def checkpoint(point):
  if point==phase:os._exit(17)
 with m.DownloadStaging(**dict(config,checkpoint=checkpoint)) as session:
  session.recover_file(0)
  if phase=='partial_write':
   original=os.pwrite
   def partial(fd,data,offset):original(fd,data[:2],offset);os._exit(17)
   m.os.pwrite=partial
  if phase=='sqlite_transaction':
   session.db.set_trace_callback(lambda sql:os._exit(17) if sql.startswith('UPDATE files SET identity=') else None)
  session.append(0,reply(4));session.publish()
 raise RuntimeError('预定中断没有执行')
'''


class DownloadProcessRecoveryTests(unittest.TestCase):
    def test_real_process_exit_phases_recover_same_task_and_exact_file(self):
        for phase in ['intent_synced','partial_write','data_synced','sqlite_transaction','committed','published']:
            with self.subTest(phase=phase),tempfile.TemporaryDirectory() as temporary:
                root=Path(temporary).resolve();downloads=root/'downloads';downloads.mkdir(mode=0o700);info=downloads.stat()
                config=dict(spec=dict(path=str(downloads),identity=dict(device=info.st_dev,inode=info.st_ino)),task_id='1'*32,manifest=dict(schema_version=1,source_revision='a'*40,files=[dict(path='weights.bin',url='https://models.example.org/weights',size=8,sha256=hashlib.sha256(b'abcdefgh').hexdigest())]),allowed_hosts=['models.example.org'],binding=dict(node_id='worker',generation='generation1',registry_sha256='b'*64,actor_key_sha256='c'*64),block_size=4,rate=0)
                source=root/'node.py';source.write_text(PROGRAM);request=root/'request.json';request.write_text(json.dumps(config))
                command=[sys.executable,'-I',str(source),str(Path(__file__).resolve().parent.parent),str(request)]
                exited=subprocess.run(command+[phase],capture_output=True,text=True,timeout=5)
                self.assertEqual(exited.returncode,17,exited.stderr);self.assertEqual(exited.stdout,'')
                folder=downloads/('download-'+config['task_id']);original_identity=(folder.stat().st_dev,folder.stat().st_ino)
                recovered=subprocess.run(command+['recover'],capture_output=True,text=True,timeout=5)
                self.assertEqual(recovered.returncode,0,recovered.stderr);value=json.loads(recovered.stdout)
                self.assertEqual(value['before'],8 if phase in ('committed','published') else 4)
                self.assertEqual(value['prior_published'],phase=='published');self.assertTrue(value['same_receipt']);self.assertEqual(value['receipt']['task_id'],config['task_id'])
                self.assertEqual(value['content_sha256'],hashlib.sha256(b'abcdefgh').hexdigest());self.assertFalse(value['receipt']['deployable'])
                self.assertEqual((folder.stat().st_dev,folder.stat().st_ino),original_identity)
                self.assertEqual([entry.name for entry in downloads.iterdir() if entry.is_dir()],[folder.name])
