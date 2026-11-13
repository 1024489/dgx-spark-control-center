"""真实HTTP套接字验证分段语义；默认连接只能使用固定公网地址与TLS。"""
import http.client
import socket
import ssl
import threading
import time
import unittest

from agents.download_network import PinnedHTTPSConnection, fetch_block


class DownloadNetworkTests(unittest.TestCase):
    hosts=['models.example.org','cdn.example.org']
    def factory(self,responses):
        calls=[];requests=[];transports=[];threads=[]
        self.calls=calls;self.requests=requests;self.transports=transports;self.threads=threads
        def create(host,timeout):
            calls.append(host);client,server=socket.socketpair();transports.append(client);response=responses[len(calls)-1]
            def serve():
                try:
                    server.settimeout(3);data=b''
                    while b'\r\n\r\n' not in data:data+=server.recv(4096)
                    requests.append(data);server.sendall(response)
                except OSError:pass
                finally:server.close()
            thread=threading.Thread(target=serve);thread.start();threads.append(thread)
            class Connection(http.client.HTTPConnection):
                def connect(inner):inner.sock=client;client.settimeout(timeout)
            return Connection(host,443,timeout=timeout)
        def cleanup():
            for client in transports:client.close()
            for thread in threads:thread.join(timeout=4);self.assertFalse(thread.is_alive())
        self.addCleanup(cleanup);return create

    def response(self,body=b'4567',*,status=206,headers=None):
        fields={'Content-Length':str(len(body)),'Content-Range':'bytes 4-7/10','ETag':'"v1"','Connection':'close'}
        if headers:fields.update(headers)
        raw='HTTP/1.1 '+str(status)+' response\r\n'+''.join(k+': '+v+'\r\n' for k,v in fields.items())+'\r\n'
        return raw.encode()+body

    def fetch(self,factory,**changes):
        params=dict(total_size=10,offset=4,length=4,allowed_hosts=self.hosts,etag='"v1"',connection_factory=factory);params.update(changes)
        return fetch_block('https://models.example.org/file',**params)

    def test_real_http_range_if_range_and_close_delimited_socket(self):
        value=self.fetch(self.factory([self.response()]))
        self.assertEqual(value['data'],b'4567');self.assertEqual(value['etag'],'"v1"');self.assertTrue(value['resume_supported']);self.assertEqual(value['offset'],4)
        self.assertIn(b'Range: bytes=4-7\r\n',self.requests[0]);self.assertIn(b'If-Range: "v1"\r\n',self.requests[0]);self.assertIn(b'Accept-Encoding: identity\r\n',self.requests[0])
        self.assertTrue(all(s.fileno()==-1 for s in self.transports))

    def test_complete_small_200_is_only_accepted_at_zero(self):
        data=self.response(b'abcd',status=200,headers={'Content-Range':''})
        value=self.fetch(self.factory([data]),offset=0,total_size=4,length=8,etag=None)
        self.assertEqual(value['data'],b'abcd');self.assertFalse(value['resume_supported'])
        for offset,size in [(4,10),(0,10)]:
            with self.subTest(offset=offset),self.assertRaises(ValueError):self.fetch(self.factory([data]),offset=offset,total_size=size,etag=None if offset==0 else '"v1"')

    def test_completed_response_can_close_transport_before_next_iteration(self):
        original=self.factory([self.response()]);owner=self
        class Response(http.client.HTTPResponse):
            def read1(self,*args):
                part=super().read1(*args)
                if self.length==0:
                    if not self.isclosed():self._close_conn()
                    owner.transports[-1].close()
                return part
        def factory(host,timeout):
            connection=original(host,timeout);connection.response_class=Response;return connection
        self.assertEqual(self.fetch(factory)['data'],b'4567')

    def test_wrong_range_total_lengths_encoding_and_validator_are_rejected(self):
        cases=[{'Content-Range':'bytes 3-6/10'},{'Content-Range':'bytes 4-7/11'},{'Content-Range':'bytes 4-7/*'},{'Content-Length':'5'},{'Content-Encoding':'gzip'},{'ETag':'"v2"'},{'ETag':'W/"v1"'},{'ETag':''}]
        for headers in cases:
            with self.subTest(headers=headers),self.assertRaises(ValueError):self.fetch(self.factory([self.response(headers=headers)]))

    def test_range_unit_is_case_insensitive_while_bounds_remain_exact(self):
        for unit in ['Bytes','bYtEs']:
            with self.subTest(unit=unit):self.assertEqual(self.fetch(self.factory([self.response(headers={'Content-Range':unit+' 4-7/10'})]))['data'],b'4567')
        for value in ['items 4-7/10','Bytes 3-7/10','Bytes 4-7/11']:
            with self.subTest(value=value),self.assertRaises(ValueError):self.fetch(self.factory([self.response(headers={'Content-Range':value})]))

    def test_truncated_and_chunked_oversized_bodies_are_rejected(self):
        truncated=self.response(b'45',headers={'Content-Length':'4'})
        with self.assertRaises(ValueError):self.fetch(self.factory([truncated]))
        raw=b'HTTP/1.1 206 Partial\r\nContent-Range: bytes 4-7/10\r\nETag: "v1"\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n5\r\n45678\r\n0\r\n\r\n'
        with self.assertRaises(ValueError):self.fetch(self.factory([raw]))

    def test_duplicate_framing_and_validator_headers_are_rejected(self):
        for duplicate in ['Content-Length: 4','ETag: "v1"','Content-Range: bytes 4-7/10','Transfer-Encoding: chunked']:
            raw=self.response().replace(b'\r\n\r\n',b'\r\n'+duplicate.encode()+b'\r\n\r\n')
            with self.subTest(duplicate=duplicate),self.assertRaises(ValueError):self.fetch(self.factory([raw]))

    def test_benign_repeated_cookies_are_ignored_not_used_as_authority(self):
        raw=self.response().replace(b'\r\n\r\n',b'\r\nSet-Cookie: a=one\r\nSet-Cookie: b=two\r\n\r\n')
        self.assertEqual(self.fetch(self.factory([raw]))['data'],b'4567')

    def test_chunked_token_and_ows_are_case_insensitive(self):
        raw=b'HTTP/1.1 206 Partial\r\nContent-Range: bytes 4-7/10 \r\nETag: "v1" \r\nTransfer-Encoding: Chunked\r\nConnection: close\r\n\r\n4\r\n4567\r\n0\r\n\r\n'
        self.assertEqual(self.fetch(self.factory([raw]))['data'],b'4567')

    def test_redirect_revalidates_each_origin_and_only_returns_host(self):
        redirect=b'HTTP/1.1 302 Found\r\nLocation: https://cdn.example.org/blob?signature=never-return\r\nContent-Length: 0\r\nConnection: close\r\n\r\n'
        result=self.fetch(self.factory([redirect,self.response()]))
        self.assertEqual(self.calls,['models.example.org','cdn.example.org']);self.assertEqual(result['source_host'],'cdn.example.org');self.assertNotIn('never-return',str(result));self.assertIn(b'If-Range: "v1"',self.requests[1])
        for location in ['https://other.example.org/a','http://cdn.example.org/a','https://127.0.0.1/a','https://user:password@cdn.example.org/a']:
            reply=redirect.replace(b'https://cdn.example.org/blob?signature=never-return',location.encode())
            with self.subTest(location=location),self.assertRaises(ValueError):self.fetch(self.factory([reply]))
            self.assertEqual(len(self.calls),1)

    def test_redirect_cycle_stops_without_additional_connections(self):
        reply=b'HTTP/1.1 307 Temporary\r\nLocation: /file\r\nContent-Length: 0\r\nConnection: close\r\n\r\n'
        with self.assertRaises(ValueError):self.fetch(self.factory([reply]))
        self.assertEqual(len(self.calls),1)

    def test_bad_offsets_and_resume_without_strong_etag_do_not_connect(self):
        def forbidden(*a,**kw):self.fail('参数无效时不得建立连接')
        for values in [dict(offset=-1),dict(offset=True),dict(offset=10),dict(length=0),dict(length=4*1024*1024+1),dict(total_size=0),dict(etag=None),dict(etag='W/"v1"')]:
            with self.subTest(values=values),self.assertRaises(ValueError):self.fetch(forbidden,**values)

    def test_deadline_is_checked_before_the_first_request(self):
        with self.assertRaises(ValueError):self.fetch(lambda *a,**kw:self.fail('已超期不得连接'),deadline=5,clock=lambda:5)


class PinnedHTTPSConnectionTests(unittest.TestCase):
    def answers(self,*addresses):
        return [(socket.AF_INET6 if ':' in ip else socket.AF_INET,socket.SOCK_STREAM,6,'',(ip,443)) for ip in addresses]

    def test_local_private_multicast_reserved_and_mixed_answers_never_dial(self):
        for addresses in [('127.0.0.1',),('10.1.2.3',),('169.254.169.254',),('100.64.0.1',),('224.0.0.1',),('::1',),('fd00::1',),('::ffff:127.0.0.1',),('93.184.216.34','127.0.0.1')]:
            with self.subTest(addresses=addresses):
                conn=PinnedHTTPSConnection('models.example.org',timeout=1,resolver=lambda *a,**kw:self.answers(*addresses),connector=lambda *a,**kw:self.fail('非公网地址不得连接'))
                with self.assertRaises(ValueError):conn.connect()

    def test_verified_public_address_is_pinned_and_tls_keeps_dns_hostname(self):
        calls=[];client,server=socket.socketpair();self.addCleanup(server.close);self.addCleanup(client.close)
        class Context:
            verify_mode=ssl.CERT_REQUIRED;check_hostname=True
            def wrap_socket(self,sock,*,server_hostname):calls.append(('tls',server_hostname));return sock
        def connect(address,**kw):calls.append(('dial',address));return client
        conn=PinnedHTTPSConnection('models.example.org',timeout=1,resolver=lambda *a,**kw:self.answers('93.184.216.34'),connector=connect,context=Context());conn.connect();conn.close()
        self.assertEqual(calls,[('dial',('93.184.216.34',443)),('tls','models.example.org')]);self.assertEqual(client.fileno(),-1)

    def test_insecure_tls_context_is_rejected_and_failed_tls_closes_socket(self):
        context=ssl._create_unverified_context()
        with self.assertRaises(ValueError):PinnedHTTPSConnection('models.example.org',timeout=1,context=context)
        client,server=socket.socketpair();self.addCleanup(server.close);self.addCleanup(client.close)
        class Context:
            verify_mode=ssl.CERT_REQUIRED;check_hostname=True
            def wrap_socket(self,*a,**kw):raise ssl.SSLCertVerificationError('合成证书校验失败')
        conn=PinnedHTTPSConnection('models.example.org',timeout=1,resolver=lambda *a,**kw:self.answers('93.184.216.34'),connector=lambda *a,**kw:client,context=Context())
        with self.assertRaises(OSError):conn.connect()
        self.assertEqual(client.fileno(),-1)
