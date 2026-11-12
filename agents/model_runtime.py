"""只读已登记容器的固定运行时文件；不启动容器或导入模型包。"""
import ast
import base64
import csv
import hashlib
import http.client
import io
import json
import math
import platform
import re
import socket
import subprocess
import tarfile
import time
from pathlib import Path, PurePosixPath
from urllib.parse import quote

FILE_LIMIT = 256 * 1024
ARCHIVE_LIMIT = FILE_LIMIT + 20 * 1024
ROOTS = tuple(prefix + '/lib/python' + version + '/' + packages
              for version in ('3.12', '3.11', '3.10', '3.13', '3.14')
              for prefix, packages in (('/opt/venv', 'site-packages'), ('/usr/local', 'dist-packages'),
                                       ('/usr/local', 'site-packages'), ('/venv', 'site-packages')))
SUFFIXES = ('vllm/_version.py', 'vllm/version.py', 'torch/version.py', 'transformers/__init__.py', 'ray/_version.py')
VERSION = r'[0-9][A-Za-z0-9.!+_-]{0,95}'


class DockerConnection(http.client.HTTPConnection):
    def __init__(self, timeout):
        super().__init__('localhost', timeout=timeout)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect('/var/run/docker.sock')


def remaining(deadline, clock):
    seconds = deadline - clock()
    if not math.isfinite(seconds) or seconds <= 0: raise ValueError('运行时元数据读取超时')
    return seconds


def archive_stat(response, name):
    header = response.getheader('X-Docker-Container-Path-Stat')
    if not isinstance(header, str) or len(header) > 8192: raise ValueError('固定文件身份头缺失或超限')
    value = json.loads(base64.b64decode(header, validate=True))
    if not isinstance(value, dict): raise ValueError('固定文件身份无效')
    info = {key: value.get(key) for key in ('name', 'size', 'mode', 'mtime', 'linkTarget')}
    if info['name'] != name or type(info['size']) is not int or not 0 < info['size'] <= FILE_LIMIT or type(info['mode']) is not int or info['mode'] & ~0o777 or info['linkTarget'] != '' or not isinstance(info['mtime'], str) or not 1 <= len(info['mtime']) <= 64:
        raise ValueError('运行时文件不是有界的普通文件')
    return info


def read_archive(container, path, *, deadline, clock=time.monotonic, connection_factory=DockerConnection):
    if not isinstance(container, str) or not re.fullmatch(r'[0-9a-f]{64}', container) or path not in {root+'/'+suffix for root in ROOTS for suffix in SUFFIXES}:
        raise ValueError('只允许登记容器ID及固定运行时文件')
    target = '/containers/' + container + '/archive?path=' + quote(path, safe='')
    before = None; raw = bytearray()
    for method in ('GET', 'HEAD'):
        connection = connection_factory(timeout=remaining(deadline, clock))
        try:
            connection.request(method, target); response = connection.getresponse()
            if response.status == 404 and method == 'GET': return None
            if response.status != 200: raise ValueError('固定运行时文件请求未通过，不跟随其他入口')
            info = archive_stat(response, PurePosixPath(path).name)
            if method == 'GET':
                before = info
                while True:
                    connection.sock.settimeout(remaining(deadline, clock))
                    data = response.read1(min(32768, ARCHIVE_LIMIT+1-len(raw)))
                    if not data: break
                    raw.extend(data)
                    if len(raw) > ARCHIVE_LIMIT: raise ValueError('运行时归档超过读取上限')
            elif info != before: raise ValueError('运行时文件读取期间身份变化')
        finally:
            connection.close()
    try:
        with tarfile.open(fileobj=io.BytesIO(raw), mode='r:') as archive:
            members = archive.getmembers()
            if len(members) != 1: raise ValueError('运行时归档必须只有一个文件')
            member = members[0]
            if not member.isreg() or member.linkname or PurePosixPath(member.name).parts != (PurePosixPath(path).name,) or member.size != before['size']:
                raise ValueError('运行时归档包含非预期文件或链接')
            with archive.extractfile(member) as stream: data = stream.read(FILE_LIMIT+1)
            if len(data) != before['size']: raise ValueError('运行时文件读取长度不符')
            return data
    except tarfile.TarError as error:
        raise ValueError('运行时归档格式无效') from error


def version_literals(raw):
    tree = ast.parse(raw)
    names = {'__version__': 'version', 'version': 'version', 'cuda': 'cuda', 'hip': 'hip'}
    writes = {name: 0 for name in names}; unsafe = False
    def bind(name):
        if name in writes: writes[name] += 1
    def scan(item):
        nonlocal unsafe
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bind(item.name)
            expressions = list(item.decorator_list)
            if isinstance(item, ast.ClassDef):
                expressions += list(item.bases) + [keyword.value for keyword in item.keywords]
                for child in ast.walk(item):
                    if isinstance(child, ast.Global):
                        for name in child.names:
                            if name in writes: writes[name] += 2
            else:
                expressions += list(item.args.defaults) + list(item.args.kw_defaults) + [item.returns]
            for expression in expressions:
                if expression is not None: scan(expression)
            return
        if isinstance(item, ast.Lambda):
            for expression in (*item.args.defaults, *item.args.kw_defaults):
                if expression is not None: scan(expression)
            return
        if isinstance(item, ast.AnnAssign) and item.value is None:
            scan(item.annotation); return
        if isinstance(item, ast.comprehension):
            scan(item.iter)
            for expression in item.ifs: scan(expression)
            return
        if isinstance(item, ast.Name) and isinstance(item.ctx, (ast.Store, ast.Del)): bind(item.id)
        elif isinstance(item, (ast.Import, ast.ImportFrom)):
            for alias in item.names:
                if alias.name == '*': unsafe = True
                bind(alias.asname or alias.name.split('.')[0])
        elif isinstance(item, ast.ExceptHandler): bind(item.name)
        elif type(item).__name__ in ('MatchAs', 'MatchStar', 'MatchMapping'):
            bind(getattr(item, 'name', None)); bind(getattr(item, 'rest', None))
        elif isinstance(item, ast.Call) and isinstance(item.func, ast.Name) and item.func.id in ('exec', 'eval', 'globals', 'locals', 'vars'): unsafe = True
        for child in ast.iter_child_nodes(item): scan(child)
    scan(tree)
    if unsafe: return {}
    result = {}; conflicts = set()
    for item in tree.body:
        targets = item.targets if isinstance(item, ast.Assign) else [item.target] if isinstance(item, ast.AnnAssign) else []
        value = getattr(item, 'value', None)
        if not isinstance(value, ast.Constant) or not isinstance(value.value, str) or not re.fullmatch(VERSION, value.value): continue
        for target in targets:
            if isinstance(target, ast.Name) and target.id in names and writes[target.id] == 1:
                key = names[target.id]
                if key in result and result[key] != value.value: conflicts.add(key)
                result[key] = value.value
    if any(writes[key] > 1 for key in ('__version__', 'version')): conflicts.add('version')
    for key in conflicts: result.pop(key, None)
    return result


def read_boot_id():
    value = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    if not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', value): raise ValueError('节点启动身份未知')
    return value


def collect(asset, runner=subprocess.run, archive_reader=read_archive, clock=time.monotonic):
    if asset.get('exists') is not True or asset.get('identity_matches') is not True or asset.get('state') not in ('running', 'stopped'):
        raise ValueError('运行时来源部署身份尚未核对')
    container, image = asset.get('container_id'), asset.get('image_id')
    model_files = asset.get('model_files') or {}; identity = model_files.get('file_identity')
    if not isinstance(container, str) or not re.fullmatch(r'[0-9a-f]{64}', container) or not isinstance(image, str) or not re.fullmatch(r'sha256:[0-9a-f]{64}', image) or not isinstance(asset.get('container_config_sha256'), str) or not re.fullmatch(r'[0-9a-f]{64}', asset['container_config_sha256']) or not isinstance(model_files.get('config_sha256'), str) or not re.fullmatch(r'[0-9a-f]{64}', model_files['config_sha256']) or not isinstance(identity, dict) or set(identity) != {'device', 'inode', 'size', 'mtime_ns'} or any(type(value) is not int or value < 0 for value in identity.values()) or not 0 < identity['size'] <= 1024*1024:
        raise ValueError('运行时容器或镜像身份无效')
    deadline = clock() + 8; boot = read_boot_id()
    response = runner(['docker', 'image', 'inspect', image], capture_output=True, text=True, timeout=remaining(deadline, clock))
    if response.returncode or len(response.stdout.encode()) > 4*1024*1024: raise ValueError('运行时镜像元数据未读取')
    images = json.loads(response.stdout)
    if not isinstance(images, list) or len(images) != 1 or not isinstance(images[0], dict) or images[0].get('Id') != image: raise ValueError('运行时镜像身份不符')
    record = images[0]
    repo_digests = record.get('RepoDigests') or []
    if not isinstance(repo_digests, list) or len(repo_digests) > 512: raise ValueError('镜像分发摘要列表无效')
    image_info = {'id': image, 'architecture': record.get('Architecture') if record.get('Architecture') in ('arm64', 'amd64', 'aarch64', 'x86_64') else None,
                  'os': record.get('Os') if record.get('Os') in ('linux', 'windows') else None,
                  'repo_digests': sorted(value for value in repo_digests if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_./:-]{0,511}@sha256:[0-9a-f]{64}', value))[:32]}
    host = {'system': platform.system(), 'architecture': platform.machine(), 'kernel': platform.release(), 'boot_id': boot, 'gpus': None}
    try:
        query = runner(['nvidia-smi', '--query-gpu=name,driver_version,compute_cap', '--format=csv,noheader,nounits'], capture_output=True, text=True, timeout=remaining(deadline, clock))
        if query.returncode or len(query.stdout.encode()) > 65536: raise ValueError('GPU查询未通过')
        rows = list(csv.reader(query.stdout.splitlines()))
        if not 1 <= len(rows) <= 8: raise ValueError('GPU数量未知')
        gpus = []
        for row in rows:
            if len(row) != 3: raise ValueError('GPU元数据不完整')
            name, driver, capability = (item.strip() for item in row)
            if not name or len(name) > 128 or any(ord(c) < 32 for c in name) or not re.fullmatch(r'[0-9]+(?:\.[0-9]+){1,3}', driver) or not re.fullmatch(r'[0-9]+\.[0-9]+', capability):
                raise ValueError('GPU元数据格式无效')
            gpus.append({'name': name, 'driver_version': driver, 'compute_capability': capability})
        host['gpus'] = gpus
    except (OSError, ValueError, subprocess.SubprocessError):
        host['gpu_error'] = 'gpu_metadata_unavailable'
    components = {}; root = None
    try:
        for candidate in ROOTS:
            for suffix in ('vllm/_version.py', 'vllm/version.py'):
                raw = archive_reader(container, candidate+'/'+suffix, deadline=deadline, clock=clock)
                if raw is not None:
                    root = candidate
                    components['vllm'] = dict(status='read', path=candidate+'/'+suffix, sha256=hashlib.sha256(raw).hexdigest(), **version_literals(raw))
                    break
            if root is not None: break
        if root is not None:
            for package, suffix in (('torch', 'torch/version.py'), ('transformers', 'transformers/__init__.py'), ('ray', 'ray/_version.py')):
                raw = archive_reader(container, root+'/'+suffix, deadline=deadline, clock=clock)
                if raw is not None: components[package] = dict(status='read', path=root+'/'+suffix, sha256=hashlib.sha256(raw).hexdigest(), **version_literals(raw))
    except (OSError, ValueError, SyntaxError, UnicodeError, http.client.HTTPException):
        components['read_error'] = {'status': 'unavailable', 'reason': 'runtime_metadata_not_confirmed'}
    for package in ('vllm', 'torch', 'transformers', 'ray'):
        components.setdefault(package, {'status': 'unavailable', 'reason': 'fixed_runtime_file_not_found'})
    if read_boot_id() != boot: raise ValueError('运行时读取期间节点发生重启')
    model = {key: asset.get('model_files', {}).get(key) for key in ('config_sha256', 'model_type', 'architectures', 'dtype', 'max_position_embeddings')}
    source = {key: asset.get(key) for key in ('container_id', 'image_id', 'container_config_sha256')}
    source.update(model_config_sha256=model['config_sha256'], model_config_file_identity=asset.get('model_files', {}).get('file_identity'))
    complete = host['system'] == 'Linux' and host['gpus'] is not None and image_info['architecture'] is not None and image_info['os'] is not None and all(components[key].get('version') is not None for key in ('vllm', 'torch', 'transformers')) and components['torch'].get('cuda') is not None
    return {'version': 1, 'origin': 'registered_container_literal_files', 'source': source, 'host': host, 'image': image_info, 'model': model, 'components': components, 'complete': complete, 'deployment_verified': False}
