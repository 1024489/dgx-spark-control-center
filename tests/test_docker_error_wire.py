"""使用真实HTTPResponse和本地socket验证错误响应的消息边界。"""
import hashlib
import http.client
import socket
import unittest

from agents.runtime_sandbox import _DockerAPI
from test_runtime_sandbox import ACTION


class DockerErrorWireTests(unittest.TestCase):
    def api(self,wire):
        client,server=socket.socketpair()
        self.addCleanup(client.close);self.addCleanup(server.close)
        server.sendall(wire);server.shutdown(socket.SHUT_WR)
        connection=http.client.HTTPConnection('localhost');connection.sock=client
        return _DockerAPI(connection_factory=lambda **kwargs:connection)

    def check_error(self,wire):
        with self.assertRaises(Exception) as caught:
            self.api(wire).request('POST','/containers/create?name=spark-manager-runtime-'+ACTION,{})
        return getattr(caught.exception,'evidence',None)

    def test_content_length_chunked_and_close_delimited_complete_responses(self):
        raw=b'{"message":"private body"}'
        wires=[b'HTTP/1.1 400 Bad Request\r\nContent-Length: '+str(len(raw)).encode()+b'\r\n\r\n'+raw,
            b'HTTP/1.1 400 Bad Request\r\nTransfer-Encoding: chunked\r\n\r\n'+format(len(raw),'x').encode()+b'\r\n'+raw+b'\r\n0\r\n\r\n',
            b'HTTP/1.0 400 Bad Request\r\n\r\n'+raw]
        for wire in wires:
            with self.subTest(wire=wire[:50]):
                evidence=self.check_error(wire)
                self.assertIsInstance(evidence,dict);self.assertEqual(evidence['body_sha256'],hashlib.sha256(raw).hexdigest())

    def test_truncated_length_or_chunk_framing_has_no_complete_evidence(self):
        raw=b'{"message":"valid JSON but incomplete HTTP"}'
        wires=[b'HTTP/1.1 400 Bad Request\r\nContent-Length: '+str(len(raw)+10).encode()+b'\r\n\r\n'+raw,
            b'HTTP/1.1 400 Bad Request\r\nTransfer-Encoding: chunked\r\n\r\n'+format(len(raw),'x').encode()+b'\r\n'+raw+b'\r\n',
            b'HTTP/1.1 400 Bad Request\r\nTransfer-Encoding: chunked\r\n\r\n'+format(len(raw)+10,'x').encode()+b'\r\n'+raw]
        for wire in wires:
            with self.subTest(wire=wire[:50]):self.assertIsNone(self.check_error(wire))


if __name__=='__main__':unittest.main()
