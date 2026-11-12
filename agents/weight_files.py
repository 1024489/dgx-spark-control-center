"""已登记模型的safetensors清单和本地摘要；不加载权重或执行模型代码。"""
import fcntl
import hashlib
import json
import os
import re
import stat
import time
from contextlib import contextmanager
from pathlib import Path

from .model_inventory import model_files, open_model_config

INDEX = 'model.safetensors.index.json'
RATE = 64*1024*1024
HASH_SECONDS = 180


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def identity(info):
    return {key: getattr(info, attribute) for key, attribute in
            (('device', 'st_dev'), ('inode', 'st_ino'), ('size', 'st_size'), ('mtime_ns', 'st_mtime_ns'), ('ctime_ns', 'st_ctime_ns'))}


def weight_name(name):
    return isinstance(name, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,190}\.safetensors', name) is not None


def anchor(asset):
    current = model_files(asset); prior = asset.get('model_files', {})
    if current.get('status') != 'read' or any(current.get(key) != prior.get(key) for key in ('config_sha256', 'file_identity', 'resolved_model_path')):
        raise ValueError('登记模型配置身份已变化或尚未核对')
    for key, pattern in (('container_id', r'[0-9a-f]{64}'), ('image_id', r'sha256:[0-9a-f]{64}'), ('container_config_sha256', r'[0-9a-f]{64}')):
        if not isinstance(asset.get(key), str) or not re.fullmatch(pattern, asset[key]): raise ValueError('登记容器身份不完整')
    root = Path(asset['model_mount']['source']).resolve(strict=True); model = Path(current['resolved_model_path'])
    source = {key: asset[key] for key in ('container_id', 'image_id', 'container_config_sha256')}
    source.update(model_config_sha256=current['config_sha256'], model_config_file_identity=current['file_identity'])
    return root, model, source


@contextmanager
def opened(root, model, name):
    candidate = (model/name).resolve(strict=True)
    if not candidate.is_relative_to(root): raise ValueError('权重文件超出登记挂载')
    descriptor = open_model_config(root, candidate)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 2**63-1: raise ValueError('权重或索引不是有效普通文件')
        yield descriptor, identity(info), candidate
        if identity(os.fstat(descriptor)) != identity(info) or (model/name).resolve(strict=True) != candidate or identity(candidate.stat()) != identity(info):
            raise ValueError('权重或索引路径身份发生变化')
    finally: os.close(descriptor)


def names_in_directory(root, model):
    model.relative_to(root)
    directory = os.open(model.anchor, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in model.parts[1:]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory); directory = child
        with os.scandir(directory) as entries:
            names = []
            for entry in entries:
                names.append(entry.name)
                if len(names) > 8192: raise ValueError('登记模型目录对象过多')
        return names
    finally: os.close(directory)


def build_manifest(asset):
    """清单身份包含文件元信息；内容摘要必须由单独的读取任务生成。"""
    try:
        root, model, source = anchor(asset); names = names_in_directory(root, model)
        weights = {name for name in names if name.endswith('.safetensors')}; index = None
        if not weights or len(weights) > 4096 or not all(weight_name(name) for name in weights): raise ValueError('权重格式或文件名未支持')
        if INDEX in names:
            with opened(root, model, INDEX) as (descriptor, before, candidate):
                if before['size'] > 16*1024*1024: raise ValueError('模型索引过大')
                with os.fdopen(os.dup(descriptor), 'rb') as stream: raw = stream.read(16*1024*1024+1)
                if before != identity(os.fstat(descriptor)) or len(raw) != before['size'] or (model/INDEX).resolve(strict=True) != candidate:
                    raise ValueError('模型索引读取期间发生变化')
            def invalid_number(value): raise ValueError('模型索引含非有限数')
            document = json.loads(raw, parse_constant=invalid_number); mapping = document.get('weight_map') if isinstance(document, dict) else None
            if not isinstance(mapping, dict) or not 1 <= len(mapping) <= 1000000 or not all(weight_name(name) for name in mapping.values()) or set(mapping.values()) != weights:
                raise ValueError('模型索引与实际权重分片不一致')
            index = {'name': INDEX, 'sha256': hashlib.sha256(raw).hexdigest(), 'identity': before, 'tensor_count': len(mapping)}
        elif len(weights) != 1: raise ValueError('多个权重分片必须提供受支持索引')
        files = []
        for name in sorted(weights):
            with opened(root, model, name) as (_, info, _): files.append({'name': name, 'size': info['size'], 'identity': info})
        if anchor(asset) != (root, model, source): raise ValueError('清单采集期间登记配置变化')
        latest = names_in_directory(root, model)
        if {name for name in latest if name.endswith('.safetensors')} != weights or (INDEX in latest) != (index is not None):
            raise ValueError('清单采集期间目录成员变化')
        for member in ([index] if index else []) + files:
            with opened(root, model, member['name']) as (_, info, _):
                if info != member['identity']: raise ValueError('清单采集期间索引或分片身份变化')
        result = {'version': 1, 'format': 'safetensors_sharded' if index else 'safetensors_single', 'source': source,
                  'index': index, 'files': files, 'total_bytes': sum(item['size'] for item in files), 'weights_verified': False, 'trusted_source': False}
        return dict(result, manifest_sha256=hashlib.sha256(canonical(result).encode()).hexdigest())
    except (OSError, RuntimeError, TypeError, KeyError) as error:
        raise ValueError('登记权重清单未通过文件身份检查') from error


def lock_descriptor(state, create, name='weights.hash.lock'):
    state = Path(state)
    if create: state.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not state.exists() and not state.is_symlink(): return None
    info = state.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077: raise ValueError('权重读取状态目录不私有')
    try: descriptor = os.open(state/name, os.O_RDWR | os.O_NOFOLLOW | (os.O_CREAT if create else 0), 0o600)
    except FileNotFoundError: return None
    except OSError as error: raise ValueError('权重读取锁无效') from error
    info = os.fstat(descriptor)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1:
        os.close(descriptor); raise ValueError('权重读取锁身份无效')
    return descriptor


@contextmanager
def reader_lease(home):
    descriptor = lock_descriptor(Path(home)/'.local/share/sparkmanager-node', True, 'install.lock')
    try:
        try: fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError as error: raise ValueError('节点组件正在升级，未开始权重内容读取') from error
        yield
    finally: os.close(descriptor)


def hash_busy(state):
    descriptor = lock_descriptor(state, False)
    if descriptor is None: return False
    try:
        try: fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: return True
        return False
    finally: os.close(descriptor)


@contextmanager
def hash_lock(state):
    descriptor = lock_descriptor(state, True)
    try:
        try: fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error: raise ValueError('该节点已有权重请求') from error
        yield
    finally: os.close(descriptor)


def request_marker(state, request_id, create=False):
    if not isinstance(request_id, str) or re.fullmatch(r'[0-9a-f]{64}', request_id) is None: raise ValueError('权重读取请求编号无效')
    marker = Path(state)/('weights.closed.'+request_id)
    if not create and not marker.exists() and not marker.is_symlink(): return False
    descriptor = lock_descriptor(state, create, marker.name)
    if descriptor is None: return False
    try:
        if create: os.fsync(descriptor)
    finally: os.close(descriptor)
    if create:
        directory = os.open(state, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try: os.fsync(directory)
        finally: os.close(directory)
    return True


@contextmanager
def hash_request(state, request_id):
    with hash_lock(state):
        if request_marker(state, request_id): raise ValueError('该权重请求已关闭，晚到或重复请求不能重新读取')
        try: yield
        finally: request_marker(state, request_id, True)


def settle_request(state, request_id):
    """同一内核锁内关闭请求；空闲也写入标记，阻止尚未到达的调用。"""
    if not isinstance(request_id, str) or re.fullmatch(r'[0-9a-f]{64}', request_id) is None: raise ValueError('权重读取请求编号无效')
    descriptor = lock_descriptor(state, True)
    try:
        try: fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: return True
        request_marker(state, request_id, True)
        return False
    finally: os.close(descriptor)


def hash_weight_file(asset, manifest_sha256, file_index, state, *, clock=time.monotonic, pause=time.sleep):
    with hash_lock(state):
        return _hash_weight_file(asset, manifest_sha256, file_index, clock=clock, pause=pause)


def _hash_weight_file(asset, manifest_sha256, file_index, *, clock=time.monotonic, pause=time.sleep):
    """仅由持有整个请求内核锁的入口调用。"""
    manifest = build_manifest(asset)
    if manifest['manifest_sha256'] != manifest_sha256 or type(file_index) is not int or not 0 <= file_index < len(manifest['files']):
        raise ValueError('权重清单已变化或文件序号无效')
    root, model, _ = anchor(asset); target = manifest['files'][file_index]
    with opened(root, model, target['name']) as (file, before, candidate):
        if before != target['identity']: raise ValueError('权重文件身份变化')
        digest = hashlib.sha256(); count = 0; started = clock(); advice = hasattr(os, 'posix_fadvise')
        while True:
            if clock()-started > HASH_SECONDS: raise ValueError('单文件权重读取超过预算，未生成完整摘要')
            block = os.read(file, 8*1024*1024)
            if not block: break
            digest.update(block); count += len(block)
            if advice:
                try: os.posix_fadvise(file, count-len(block), len(block), os.POSIX_FADV_DONTNEED)
                except OSError: advice = False
            delay = count/RATE-(clock()-started)
            if delay > 0: pause(delay)
        if before != identity(os.fstat(file)) or count != before['size'] or (model/target['name']).resolve(strict=True) != candidate:
            raise ValueError('权重读取期间文件发生变化')
    if build_manifest(asset)['manifest_sha256'] != manifest_sha256: raise ValueError('权重读取期间完整清单发生变化')
    return {'manifest_sha256': manifest_sha256, 'file_index': file_index, 'file': target, 'sha256': digest.hexdigest(),
            'bytes_hashed': count, 'trusted_source': False, 'cache_advice_used': advice}
