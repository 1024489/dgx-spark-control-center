"""独立Nginx真实HTTP验收；显式指定测试二进制，不接设备或正式端口。"""
import hashlib
import http.client
import http.server
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time
import unittest

from core.ingress_gates import prepare_gate_config


def port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0));return sock.getsockname()[1]


class Upstream(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers.get('Content-Length','0')))
        self.send_response(204);self.send_header('Content-Length','0');self.end_headers()
    def log_message(self,*args):pass


class RealNginxIngressTests(unittest.TestCase):
    def setUp(self):
        self.binary=Path(os.environ['SPARK_NGINX_TEST_BINARY']).resolve(strict=True)
        self.temp=tempfile.TemporaryDirectory(prefix='sm-ingress-http-',dir='/private/tmp');self.root=Path(self.temp.name)
        self.addCleanup(self.temp.cleanup);self.process=None;self.output=None;self.records=[]
        self.upstream=http.server.ThreadingHTTPServer(('127.0.0.1',0),Upstream)
        self.thread=threading.Thread(target=self.upstream.serve_forever);self.thread.start();self.addCleanup(self.close_upstream)
        self.addCleanup(self.stop)

    def close_upstream(self):
        self.upstream.shutdown();self.upstream.server_close();self.thread.join(timeout=3);self.assertFalse(self.thread.is_alive())

    def config(self,service):
        self.service=service;self.public=port();self.internal=port()
        prefix='/tmp' if service=='embedding' else '/var/run';name='spark-usage-embedding-maintenance' if service=='embedding' else 'spark-maintenance'
        state=self.root/'volatile';state.mkdir(exist_ok=True);alias=self.root/'runtime-alias'
        if not alias.is_symlink():alias.symlink_to(state,target_is_directory=True)
        self.fixed_prefix=prefix;self.alias=alias;self.block=alias/name;self.permit=alias/'spark-manager-ingress-allow-v1'
        upstream='http://127.0.0.1:'+str(self.upstream.server_address[1])
        guard='  if (-f '+prefix+'/'+name+') { return 503; }\n'
        location=lambda path:'  location = '+path+' { proxy_pass '+upstream+'; }\n'
        if service=='embedding':
            body=guard+location('/v1/embeddings')+location('/v1/chat/embeddings')
        else:
            body='  location = /v1/chat/completions {\n  '+guard+'    proxy_pass '+upstream+';\n  }\n'
        source=('server {\n  listen 127.0.0.1:'+str(self.public)+';\n'+body+'}\n'
                'server {\n  listen 127.0.0.1:'+str(self.internal)+';\n'+location('/internal')+'}\n').encode()
        self.source=source;return prepare_gate_config(service,source,hashlib.sha256(source).hexdigest())

    def start(self,text):
        self.stop();config=self.root/'nginx.conf'
        # 只在测试副本中把固定目录和端口映射到本轮私有目录/回环端口。
        snippet=text.replace(self.fixed_prefix,str(self.alias))
        full='daemon off;\nmaster_process off;\npid '+str(self.root/'nginx.pid')+';\nerror_log '+str(self.root/'error.log')+' notice;\nevents { worker_connections 64; }\nhttp { access_log off;\n'+snippet+'}\n'
        config.write_text(full);self.output=(self.root/'process.log').open('ab')
        self.process=subprocess.Popen([str(self.binary),'-p',str(self.root)+'/', '-c',str(config),'-e',str(self.root/'error.log')],stdout=self.output,stderr=self.output,start_new_session=True)
        deadline=time.monotonic()+4
        while time.monotonic()<deadline:
            if self.process.poll() is not None:raise AssertionError((self.root/'error.log').read_text())
            with socket.socket() as sock:
                if sock.connect_ex(('127.0.0.1',self.public))==0:return
            time.sleep(.01)
        raise AssertionError('本轮Nginx未就绪')

    def request(self,path=None,internal=False):
        path=path or ('/v1/embeddings' if self.service=='embedding' else '/v1/chat/completions')
        connection=http.client.HTTPConnection('127.0.0.1',self.internal if internal else self.public,timeout=2)
        try:
            connection.request('POST',path,body=b'{}',headers={'Content-Type':'application/json'});response=connection.getresponse();status=response.status;response.read();return status
        finally:connection.close()

    def stop(self):
        if self.process is not None:
            self.process.terminate()
            try:self.process.wait(timeout=4)
            except subprocess.TimeoutExpired:self.process.kill();self.process.wait(timeout=4);raise AssertionError('本轮Nginx未及时退出')
            self.process=None
        if self.output is not None:self.output.close();self.output=None

    def wipe(self):
        for item in (self.root/'volatile').iterdir():
            if item.is_dir() and not item.is_symlink():item.rmdir()
            else:item.unlink()

    def test_missing_permission_blocks_after_restart_and_revoke_without_reload(self):
        for service in ('qwen','deepseek','embedding'):
            with self.subTest(service=service):
                self.wipe() if (self.root/'volatile').exists() else None
                plan=self.config(service);self.start(plan['after']);self.assertEqual(self.request(),503)
                self.assertEqual(self.request('/internal',internal=True),204)
                self.permit.write_text('fixture-explicit-permission');self.assertEqual(self.request(),204)
                self.block.touch();self.assertEqual(self.request(),503);self.block.unlink();self.assertEqual(self.request(),204)
                self.permit.unlink();self.assertEqual(self.request(),503)
                self.permit.write_text('fixture-explicit-permission');self.assertEqual(self.request(),204)
                self.stop();self.wipe();self.start(plan['after']);self.assertEqual(self.request(),503)
                if service=='embedding':self.assertEqual(self.request('/v1/chat/embeddings'),503)
                self.stop()

    def test_ordinary_permission_never_weakens_old_symlink_block(self):
        plan=self.config('qwen');self.permit.write_text('fixture-explicit-permission');target=self.root/'block-target';target.touch();self.block.symlink_to(target)
        self.start(plan['before']);self.assertEqual(self.request(),503);self.stop()
        self.start(plan['after']);self.assertEqual(self.request(),503)

    def test_permission_is_only_file_presence_not_identity_or_authorization(self):
        plan=self.config('embedding');target=self.root/'permit-target';target.touch();self.permit.symlink_to(target)
        self.start(plan['after']);self.assertEqual(self.request(),204)
        self.permit.unlink();self.assertEqual(self.request(),503)
        self.permit.mkdir();self.assertEqual(self.request(),503)

    def test_actual_legacy_guard_opens_when_volatile_marker_is_lost(self):
        plan=self.config('qwen');self.block.touch();self.start(plan['before']);self.assertEqual(self.request(),503)
        self.stop();self.wipe();self.start(plan['before']);self.assertEqual(self.request(),204)


if __name__=='__main__':unittest.main()
