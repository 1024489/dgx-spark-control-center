"""真实TLS合成文件验收；连接替身仅改目的端口，保留证书及主机名验证。"""
import http.server
import hashlib
import json
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agents.download_network import PinnedHTTPSConnection, fetch_block
from agents import download_worker
from agents.download_staging import DownloadStaging


class DownloadTLSTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp=tempfile.TemporaryDirectory();cls.addClassCleanup(cls.temp.cleanup)
        root=Path(cls.temp.name);cls.cert=root/'certificate.pem';key=root/'key.pem'
        config=root/'openssl.cnf'
        config.write_text('[req]\nprompt=no\ndistinguished_name=dn\nx509_extensions=extensions\n[dn]\nCN=models.example.org\n[extensions]\nsubjectAltName=DNS:models.example.org\nbasicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign,digitalSignature,keyEncipherment\n')
        subprocess.run(['/usr/bin/openssl','req','-x509','-newkey','rsa:2048','-nodes','-days','1','-keyout',str(key),'-out',str(cls.cert),'-config',str(config)],stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,timeout=15,check=True)
        cls.server_context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER);cls.server_context.load_cert_chain(str(cls.cert),str(key))

    def setUp(self):
        self.requests=[];self.dials=[];self.mode='normal';owner=self
        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version='HTTP/1.1'
            def do_GET(self):
                owner.requests.append(dict(self.headers));start,end=map(int,self.headers['Range'][6:].split('-'));body=b'abcdefgh'[start:end+1]
                self.send_response(206);self.send_header('Content-Range','bytes '+str(start)+'-'+str(end)+'/8')
                self.send_header('Content-Length',str(len(body)));self.send_header('ETag','"changed"' if owner.mode=='changed' else '"original"')
                self.send_header('Connection','close');self.end_headers()
                try:
                    if owner.mode=='trickle':
                        for value in body:self.wfile.write(bytes([value]));self.wfile.flush();time.sleep(.2)
                    else:self.wfile.write(body[:2] if owner.mode=='truncated' else body);self.wfile.flush()
                except OSError:pass
                self.close_connection=True
            def log_message(self,*args):pass
        self.server=http.server.ThreadingHTTPServer(('127.0.0.1',0),Handler)
        self.server.socket=self.server_context.wrap_socket(self.server.socket,server_side=True)
        self.thread=threading.Thread(target=lambda:self.server.serve_forever(poll_interval=.05));self.thread.start()
        self.addCleanup(self.close_server)

    def close_server(self):
        self.server.shutdown();self.server.server_close();self.thread.join(timeout=3);self.assertFalse(self.thread.is_alive())

    def factory(self,host,timeout,*,trust=True):
        context=ssl.create_default_context(cafile=str(self.cert)) if trust else ssl.create_default_context()
        context.set_alpn_protocols(['http/1.1'])
        def connect(address,**options):
            self.dials.append(address);self.assertEqual(address,('93.184.216.34',443))
            return socket.create_connection(self.server.server_address,**options)
        return PinnedHTTPSConnection(host,timeout=timeout,context=context,resolver=lambda *a,**kw:[(socket.AF_INET,socket.SOCK_STREAM,6,'',('93.184.216.34',443))],connector=connect)

    def fetch(self,*,host='models.example.org',offset=0,etag=None,factory=None):
        return fetch_block('https://'+host+'/file',total_size=8,offset=offset,length=4,etag=etag,allowed_hosts=['models.example.org','cdn.example.org'],connection_factory=self.factory if factory is None else factory)

    def test_real_tls_two_ranges_keep_strong_validator(self):
        first=self.fetch();second=self.fetch(offset=4,etag=first['etag'])
        self.assertEqual(first['data']+second['data'],b'abcdefgh');self.assertTrue(first['resume_supported'])
        self.assertEqual(self.requests[0]['Range'],'bytes=0-3');self.assertEqual(self.requests[1]['Range'],'bytes=4-7')
        self.assertNotIn('If-Range',self.requests[0]);self.assertEqual(self.requests[1]['If-Range'],'"original"')
        self.assertEqual(self.requests[0]['Host'],'models.example.org');self.assertEqual(len(self.dials),2)

    def test_real_tls_untrusted_certificate_and_hostname_mismatch_fail(self):
        for host,trust in [('models.example.org',False),('cdn.example.org',True)]:
            with self.subTest(host=host,trust=trust),self.assertRaises(ValueError):
                self.fetch(host=host,factory=lambda host,timeout:self.factory(host,timeout,trust=trust))
        self.assertEqual(self.requests,[])

    def test_real_tls_disconnect_and_changed_validator_fail(self):
        first=self.fetch()
        for mode in ['truncated','changed']:
            self.mode=mode
            with self.subTest(mode=mode),self.assertRaises(ValueError):self.fetch(offset=4,etag=first['etag'])

    def isolated(self,*,offset=0,etag=None,timeout=2):
        # 子进程只在测试中固定拨本机端口并信任临时CA，TLS仍校验原DNS主机名。
        code='''import sys,ssl,socket,functools
sys.path.insert(0,ROOT)
from agents import download_worker as m,download_network as n
def factory(host,timeout):
 context=ssl.create_default_context(cafile=CERT)
 context.set_alpn_protocols(['http/1.1'])
 return n.PinnedHTTPSConnection(host,timeout=timeout,context=context,resolver=lambda *a,**kw:[(socket.AF_INET,socket.SOCK_STREAM,6,'',('93.184.216.34',443))],connector=lambda address,**kw:socket.create_connection(ADDRESS,**kw))
m.fetch_block=functools.partial(n.fetch_block,connection_factory=factory)
m.worker_main()
'''
        code=code.replace('ROOT',repr(str(Path(download_worker.__file__).resolve().parent.parent))).replace('CERT',repr(str(self.cert))).replace('ADDRESS',repr(self.server.server_address))
        with patch.object(download_worker,'worker_command',return_value=[sys.executable,'-I','-c',code]):
            return download_worker.fetch_block_isolated('https://models.example.org/file',total_size=8,offset=offset,length=4,allowed_hosts=['models.example.org'],etag=etag,timeout=timeout)

    def test_real_tls_cross_process_two_ranges_and_trickle_total_deadline(self):
        first=self.isolated();second=self.isolated(offset=4,etag=first['etag'])
        self.assertEqual(first['data']+second['data'],b'abcdefgh')
        self.mode='trickle';started=time.monotonic()
        with self.assertRaises(ValueError):self.isolated(timeout=.4)
        self.assertLess(time.monotonic()-started,2);self.assertEqual(len(self.requests),3)

    def test_real_tls_to_durable_files_replays_only_uncommitted_range(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary).resolve();os.chmod(root,0o700);info=root.stat()
            config=dict(spec=dict(path=str(root),identity=dict(device=info.st_dev,inode=info.st_ino)),task_id='1'*32,manifest=dict(schema_version=1,source_revision='a'*40,files=[dict(path='weights.bin',url='https://models.example.org/file',size=8,sha256=hashlib.sha256(b'abcdefgh').hexdigest())]),allowed_hosts=['models.example.org'],binding=dict(node_id='worker',generation='generation1',registry_sha256='b'*64,actor_key_sha256='c'*64),block_size=4,rate=0)
            with DownloadStaging(**dict(config,create=True)) as session:
                session.recover_file(0);session.append(0,self.isolated())
            def interrupt(phase):
                if phase=='data_synced':raise RuntimeError('合成落盘后丢失提交')
            with DownloadStaging(**dict(config,checkpoint=interrupt)) as session:
                progress=session.recover_file(0)
                with self.assertRaises(RuntimeError):session.append(0,self.isolated(offset=progress['committed_bytes'],etag=progress['etag']))
            with DownloadStaging(**config) as session:
                progress=session.recover_file(0);self.assertEqual(progress['committed_bytes'],4)
                session.append(0,self.isolated(offset=4,etag=progress['etag']));receipt=session.publish()
                self.assertIsNone(session.db.execute('SELECT intent FROM files').fetchone()[0])
                self.assertEqual(session.db.execute('SELECT COUNT(*),SUM(size) FROM chunks').fetchone()[:],(2,8))
                published=json.loads(session.db.execute("SELECT value FROM metadata WHERE name='published'").fetchone()[0]);self.assertEqual(published,receipt)
            self.assertEqual(Path(receipt['payload_path'],'weights.bin').read_bytes(),b'abcdefgh');self.assertFalse(receipt['deployable'])
            self.assertEqual([request['Range'] for request in self.requests],['bytes=0-3','bytes=4-7','bytes=4-7'])
