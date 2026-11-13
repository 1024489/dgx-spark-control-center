"""容器停止时也能只读固定运行时版本；归档不落盘、不执行包代码。"""
import base64
import hashlib
import io
import http.client
import json
import socket
import subprocess
import sys
import tarfile
import time
import unittest
from unittest.mock import patch

from agents import model_runtime as runtime


ROOT = '/opt/venv/lib/python3.12/site-packages'
CONTAINER = 'c' * 64
IMAGE = 'sha256:' + 'a' * 64
BOOT = '11111111-2222-3333-4444-555555555555'


def archive(name, content=b"__version__ = '0.31.0'\n", kind=tarfile.REGTYPE):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode='w') as value:
        item = tarfile.TarInfo(name); item.type = kind
        item.size = len(content) if kind == tarfile.REGTYPE else 0
        if kind != tarfile.REGTYPE: item.linkname = '/private/secret'
        value.addfile(item, io.BytesIO(content) if kind == tarfile.REGTYPE else None)
    return stream.getvalue()


def file_stat(**changes):
    return dict({'name': '_version.py', 'size': 22, 'mode': 0o644, 'mtime': '2026-11-12T10:00:00Z', 'linkTarget': ''}, **changes)


class Response:
    def __init__(self, body=b'', status=200, info=None):
        self.status = status; self.body = io.BytesIO(body); self.info = info or file_stat(); self.reads = 0;self.length=None
    def getheader(self, name):
        if name == 'X-Docker-Container-Path-Stat': return base64.b64encode(json.dumps(self.info).encode()).decode()
        return None
    def read1(self, size):
        self.reads += 1; return self.body.read(size)
    def isclosed(self):return self.body.closed
    def close(self): pass


class Connection:
    def __init__(self, response):
        self.response = response; self.requests = []; self.closed = False; self.sock = self
    def request(self, method, path): self.requests.append((method, path))
    def getresponse(self): return self.response
    def settimeout(self, value): pass
    def close(self): self.closed = True


class ModelRuntimeTests(unittest.TestCase):
    def connections(self, responses):
        values = [Connection(value) for value in responses]; pending = list(values)
        def factory(**kwargs): return pending.pop(0)
        return factory, values

    def test_fixed_archive_is_bounded_regular_and_stat_stable_without_extracting(self):
        content = b"__version__ = '0.31.0'\n"; info = file_stat(size=len(content))
        factory, values = self.connections([Response(archive('_version.py', content), info=info), Response(info=info)])
        raw = runtime.read_archive(CONTAINER, ROOT+'/vllm/_version.py', deadline=10, clock=lambda: 0, connection_factory=factory)
        self.assertEqual(raw, content)
        self.assertEqual([value.requests[0][0] for value in values], ['GET', 'HEAD'])
        self.assertTrue(all(value.closed for value in values))
        self.assertIn('/containers/'+CONTAINER+'/archive?path=', values[0].requests[0][1])

    def test_arbitrary_path_or_container_never_opens_socket(self):
        for identity, path in [(CONTAINER, '/run/secrets/token'), ('--other', ROOT+'/vllm/_version.py')]:
            with self.assertRaises(ValueError):
                runtime.read_archive(identity, path, deadline=10, clock=lambda: 0, connection_factory=lambda **kwargs: self.fail('不得连接'))

    def test_missing_file_is_unknown_and_redirect_is_not_followed(self):
        for status in (404, 302):
            factory, values = self.connections([Response(status=status)])
            if status == 404:
                self.assertIsNone(runtime.read_archive(CONTAINER, ROOT+'/vllm/_version.py', deadline=10, clock=lambda: 0, connection_factory=factory))
            else:
                with self.assertRaises(ValueError): runtime.read_archive(CONTAINER, ROOT+'/vllm/_version.py', deadline=10, clock=lambda: 0, connection_factory=factory)
            self.assertTrue(values[0].closed); self.assertEqual(values[0].response.reads, 0)

    def test_oversize_or_symlink_stat_is_rejected_before_body_read(self):
        for info in (file_stat(size=runtime.FILE_LIMIT+1), file_stat(mode=0x08000000, linkTarget='/private/secret')):
            factory, values = self.connections([Response(info=info)])
            with self.assertRaises(ValueError): runtime.read_archive(CONTAINER, ROOT+'/vllm/_version.py', deadline=10, clock=lambda: 0, connection_factory=factory)
            self.assertEqual(values[0].response.reads, 0); self.assertTrue(values[0].closed)

    def test_tar_symlink_traversal_extra_members_and_changed_stat_are_rejected(self):
        content=b"__version__ = '0.31.0'\n"; info=file_stat(size=len(content))
        for body in (archive('_version.py', kind=tarfile.SYMTYPE), archive('../_version.py', content), b'x'*(runtime.ARCHIVE_LIMIT+1)):
            factory, _ = self.connections([Response(body, info=info), Response(info=info)])
            with self.assertRaises(ValueError): runtime.read_archive(CONTAINER, ROOT+'/vllm/_version.py', deadline=10, clock=lambda: 0, connection_factory=factory)
        factory, _ = self.connections([Response(archive('_version.py', content), info=info), Response(info=file_stat(size=len(content), mtime='changed'))])
        with self.assertRaises(ValueError): runtime.read_archive(CONTAINER, ROOT+'/vllm/_version.py', deadline=10, clock=lambda: 0, connection_factory=factory)

    def test_expired_budget_never_opens_socket(self):
        with self.assertRaises(ValueError):
            runtime.read_archive(CONTAINER, ROOT+'/vllm/_version.py', deadline=1, clock=lambda: 2, connection_factory=lambda **kwargs: self.fail('超时后不得连接'))

    def test_connection_close_response_keeps_body_readable_and_releases_response(self):
        content = b"__version__ = '0.31.0'\n"; info = file_stat(size=len(content))
        peers = []; responses = []
        def factory(**kwargs):
            client, server = socket.socketpair(); peers.append(server)
            server.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 65536); server.settimeout(1)
            body = archive('_version.py', content) if len(peers) == 1 else b''
            header = base64.b64encode(json.dumps(info).encode())
            server.sendall(b'HTTP/1.1 200 OK\r\nConnection: close\r\nX-Docker-Container-Path-Stat: '+header+b'\r\nContent-Length: '+str(len(body)).encode()+b'\r\n\r\n'+body)
            connection = http.client.HTTPConnection('localhost'); connection.sock = client
            original = connection.getresponse
            def response():
                value = original(); responses.append(value); return value
            connection.getresponse = response
            return connection
        try:
            self.assertEqual(runtime.read_archive(CONTAINER, ROOT+'/vllm/_version.py', deadline=time.monotonic()+2, connection_factory=factory), content)
            self.assertTrue(all(value.isclosed() for value in responses))
        finally:
            for peer in peers: peer.close()

    def test_success_json_and_archive_with_truncated_content_length_are_rejected(self):
        content=b"__version__ = '0.31.0'\n";info=file_stat(size=len(content))
        for kind in ['json','archive']:
            with self.subTest(kind=kind):
                peers=[]
                def factory(**kwargs):
                    client,server=socket.socketpair();peers.append(server)
                    server.setsockopt(socket.SOL_SOCKET,socket.SO_SNDBUF,65536);server.settimeout(1)
                    body=b'{}' if kind=='json' else archive('_version.py',content)
                    header=base64.b64encode(json.dumps(info).encode())
                    server.sendall(b'HTTP/1.1 200 OK\r\nConnection: close\r\nX-Docker-Container-Path-Stat: '+header+b'\r\nContent-Length: '+str(len(body)+10).encode()+b'\r\n\r\n'+body)
                    server.shutdown(socket.SHUT_WR)
                    connection=http.client.HTTPConnection('localhost');connection.sock=client;return connection
                try:
                    with self.assertRaises(ValueError):
                        if kind=='json':runtime.read_docker_json('image',IMAGE,deadline=time.monotonic()+2,connection_factory=factory)
                        else:runtime.read_archive(CONTAINER,ROOT+'/vllm/_version.py',deadline=time.monotonic()+2,connection_factory=factory)
                finally:
                    for peer in peers:peer.close()

    def test_already_closed_body_still_checks_total_deadline(self):
        response=type('ClosedResponse',(),{'isclosed':lambda _:True,'length':0})()
        transport=type('ClosedTransport',(),{'settimeout':lambda *_:self.fail('已关闭fd不能设置timeout')})()
        with self.assertRaises(ValueError):runtime.bounded_body(response,transport,100,1,lambda:2)

    def test_head_headers_arriving_after_total_budget_reject_and_release(self):
        content=b"__version__ = '0.31.0'\n";info=file_stat(size=len(content));now=[0]
        factory,values=self.connections([Response(archive('_version.py',content),info=info),Response(info=info)])
        original=values[1].getresponse
        def delayed():now[0]=2;return original()
        values[1].getresponse=delayed
        with self.assertRaises(ValueError):runtime.read_archive(CONTAINER,ROOT+'/vllm/_version.py',deadline=1,clock=lambda:now[0],connection_factory=factory)
        self.assertTrue(all(value.closed for value in values))

    def test_fixed_docker_json_endpoint_ignores_context_and_bounds_stream(self):
        for kind, identity, target in (('image', IMAGE, '/images/'+IMAGE+'/json'), ('container', 'registered-engine', '/containers/registered-engine/json')):
            factory, values = self.connections([Response(json.dumps({'Id': identity}).encode())])
            with patch.dict('os.environ', {'DOCKER_HOST': 'tcp://other:2375', 'DOCKER_CONTEXT': 'other'}):
                self.assertEqual(runtime.read_docker_json(kind, identity, deadline=10, clock=lambda: 0, connection_factory=factory), {'Id': identity})
            self.assertEqual(values[0].requests, [('GET', target)]); self.assertTrue(values[0].closed)
        for body, status in ((b'x'*(4*1024*1024+1), 200), (b'[]', 200), (b'{}', 302)):
            factory, values = self.connections([Response(body, status=status)])
            with self.assertRaises(ValueError): runtime.read_docker_json('image', IMAGE, deadline=10, clock=lambda: 0, connection_factory=factory)
            self.assertTrue(values[0].closed)
        for kind, identity in (('volume', 'other'), ('image', 'latest'), ('container', '../other')):
            with self.assertRaises(ValueError): runtime.read_docker_json(kind, identity, deadline=10, clock=lambda: 0, connection_factory=lambda **kwargs: self.fail('不得连接'))

    def test_query_output_is_limited_during_read_and_child_is_reaped(self):
        value = runtime.run_query([sys.executable, '-c', "import sys; sys.stderr.write('x'*1000000); sys.stdout.write('ok')"], capture_output=True, text=True, timeout=2)
        self.assertEqual(value.stdout, 'ok'); self.assertEqual(value.stderr, '')
        processes = []; original = subprocess.Popen
        def start(*args, **kwargs):
            value = original(*args, **kwargs); processes.append(value); return value
        with patch.object(runtime.subprocess, 'Popen', side_effect=start):
            with self.assertRaises(ValueError): runtime.run_query([sys.executable, '-c', "import sys,time; sys.stdout.write('x'*1000000); sys.stdout.flush(); time.sleep(10)"], capture_output=True, text=True, timeout=2)
            with self.assertRaises((ValueError, subprocess.TimeoutExpired)): runtime.run_query([sys.executable, '-c', 'import time; time.sleep(10)'], capture_output=True, text=True, timeout=0.1)
        self.assertTrue(all(value.poll() is not None for value in processes))

    def test_version_literals_are_not_executed_or_inferred_from_dynamic_code(self):
        values = runtime.version_literals(b"__version__: str = '2.12.0+cu130'\ncuda = '13.0'\nprivate = 'must-not-return'\n")
        self.assertEqual(values, {'version': '2.12.0+cu130', 'cuda': '13.0'})
        self.assertEqual(runtime.version_literals(b"__version__ = __import__('os').getenv('TOKEN')\n"), {})
        self.assertEqual(runtime.version_literals(b"__version__ = '1.0'\n__version__ = build_version()\n"), {})
        self.assertEqual(runtime.version_literals(b"__version__='must-not-return; command'\n"), {})
        self.assertEqual(runtime.version_literals(b"__version__='1.0'\nversion='2.0'\n"), {})
        self.assertEqual(runtime.version_literals(b"__version__='1.0'\nfrom other import __version__\n"), {})

    def test_global_definition_exception_or_star_import_invalidates_literals(self):
        for source in (b"__version__='1.0'\ndef __version__(): pass\n",
                       b"__version__='1.0'\nclass __version__: pass\n",
                       b"__version__='1.0'\ntry: pass\nexcept RuntimeError as __version__: pass\n",
                       b"__version__='1.0'\nfrom another import *\n",
                       b"cuda='13.0'\ndef cuda(): pass\n"):
            with self.subTest(source=source): self.assertEqual(runtime.version_literals(source), {})

    def test_annotations_and_local_names_do_not_hide_real_module_literal(self):
        self.assertEqual(runtime.version_literals(b"__version__: str\nversion: str\n__version__=version='0.31.0'\n"), {'version': '0.31.0'})
        self.assertEqual(runtime.version_literals(b"__version__='5.0.0'\ndef other():\n version='local'\n version='other'\n"), {'version': '5.0.0'})

    def test_global_writes_and_dynamic_class_namespace_never_preserve_old_literal(self):
        for source in (b"__version__='1.0'\ndef change():\n global __version__\n __version__='2.0'\nchange()\n",
                       b"cuda='12.0'\ndef change():\n global cuda\n cuda='13.0'\nchange()\n",
                       b"__version__='1.0'\nclass Patch:\n globals()['__version__']='2.0'\n"):
            with self.subTest(source=source): self.assertEqual(runtime.version_literals(source), {})

    def test_lambda_dynamic_namespace_invalidates_literal_but_local_binding_does_not(self):
        for source in (b"__version__='1.0'\n(lambda: globals().__setitem__('__version__','2.0'))()\n",
                       b"cuda='12.0'\nchange=lambda: globals().__setitem__('cuda','13.0')\nchange()\n"):
            with self.subTest(source=source): self.assertEqual(runtime.version_literals(source), {})
        self.assertEqual(runtime.version_literals(b"__version__='1.0'\n(lambda: (version := 'local'))()\n"), {'version':'1.0'})

    def asset(self):
        return {'exists': True, 'identity_matches': True, 'state': 'stopped', 'container_id': CONTAINER, 'image_id': IMAGE,
                'container_config_sha256': 'b'*64, 'model_files': {'config_sha256': 'd'*64, 'file_identity': {'device': 1, 'inode': 2, 'size': 100, 'mtime_ns': 1}, 'model_type': 'qwen3_5', 'architectures': ['Qwen3_5ForConditionalGeneration'], 'dtype': 'bfloat16', 'private': 'must-not-return'}}

    def runner(self, args, **kwargs):
        self.assertEqual(args[0], 'nvidia-smi')
        return subprocess.CompletedProcess(args, 0, 'NVIDIA GB10, 580.178.04, 12.1\n', '')

    def docker_json(self, kind, identity, **kwargs):
        self.assertEqual((kind, identity), ('image', IMAGE))
        return {'Id': IMAGE, 'Architecture': 'arm64', 'Os': 'linux', 'RepoDigests': ['example/engine@sha256:'+'e'*64], 'Config': {'Labels': {'org.opencontainers.image.version': '9.0'}, 'Env': ['TOKEN=must-not-return']}}

    def files(self, identity, path, **kwargs):
        self.assertEqual(identity, CONTAINER)
        values = {'vllm/_version.py': b"__version__='0.31.0+local'\n",
                  'torch/version.py': b"__version__='2.12.0'\ncuda='13.0'\n",
                  'transformers/__init__.py': b"__version__='4.99.0'\n",
                  'ray/_version.py': b"version='2.50.0'\n"}
        return values.get(path[len(ROOT)+1:]) if path.startswith(ROOT+'/') else None

    def collect(self, archive_reader=None):
        with patch.object(runtime, 'read_boot_id', return_value=BOOT), patch.object(runtime.platform, 'system', return_value='Linux'), patch.object(runtime.platform, 'machine', return_value='aarch64'), patch.object(runtime.platform, 'release', return_value='6.11.0-test'):
            return runtime.collect(self.asset(), runner=self.runner, archive_reader=archive_reader or self.files, docker_reader=self.docker_json)

    def test_stopped_container_versions_are_files_not_base_image_labels(self):
        value = self.collect()
        self.assertTrue(value['complete']); self.assertFalse(value['deployment_verified'])
        self.assertEqual(value['components']['vllm']['version'], '0.31.0+local')
        self.assertEqual(value['components']['torch']['cuda'], '13.0')
        self.assertEqual(value['image']['architecture'], 'arm64'); self.assertEqual(value['host']['gpus'][0]['compute_capability'], '12.1')
        self.assertNotIn('must-not-return', json.dumps(value)); self.assertEqual(set(value['image']), {'id', 'architecture', 'os', 'repo_digests'})
        component = value['components']['torch']
        self.assertEqual(component['sha256'], hashlib.sha256(self.files(CONTAINER, component['path'])).hexdigest())

    def test_missing_runtime_file_remains_incomplete_without_guessing(self):
        value = self.collect(lambda *args, **kwargs: None)
        self.assertFalse(value['complete'])
        self.assertEqual(value['components']['vllm']['status'], 'unavailable')
        self.assertNotIn('version', value['components']['vllm'])

    def test_deep_version_expression_is_unknown_instead_of_breaking_query(self):
        value=self.collect(lambda identity,path,**kwargs: b"__version__="+b'+'*8000+b"'1.0'\n" if path == ROOT+'/vllm/_version.py' else None)
        self.assertFalse(value['complete']); self.assertFalse(value['deployment_verified'])
        self.assertEqual(value['components']['read_error']['status'],'unavailable')

    def test_reboot_during_read_never_returns_a_stable_runtime_evidence(self):
        with patch.object(runtime, 'read_boot_id', side_effect=[BOOT, 'aaaaaaaa-2222-3333-4444-555555555555']):
            with self.assertRaises(ValueError): runtime.collect(self.asset(), runner=self.runner, archive_reader=self.files, docker_reader=self.docker_json)
