"""已登记容器的模型资产投影，只返回明确允许的元数据。"""
import ast
import hashlib
import json
import math
import os
import re
import shlex
import stat
import subprocess
import time
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit


def model_name(value):
    if not isinstance(value, str) or not re.fullmatch(r'/?[A-Za-z0-9_][A-Za-z0-9_.:/@+-]{0,1023}', value) or '..' in PurePosixPath(value).parts: return False
    if '://' in value:
        parsed = urlsplit(value)
        if parsed.username is not None or parsed.password is not None: return False
    return True


def parameters(config):
    if not all(config.get(key) is None or isinstance(config[key], list) for key in ('Entrypoint', 'Cmd')): raise ValueError('容器启动参数不是列表')
    parts = list(config.get('Entrypoint') or []) + list(config.get('Cmd') or [])
    if len(parts) > 512 or not all(isinstance(value, str) and len(value) <= 65536 for value in parts): raise ValueError('容器参数超限或格式无效')
    if len(parts) >= 3 and Path(parts[0]).name in ('sh', 'bash') and parts[1] in ('-c', '-lc'):
        parts = shlex.split(parts[2])
    if len(parts) > 512: raise ValueError('容器参数数量超限')
    result = {}; index = 0
    while index < len(parts):
        token = parts[index]; key, equal, value = token.partition('=')
        if token == 'serve' and index > 0 and Path(parts[index - 1]).name == 'vllm' and index + 1 < len(parts) and model_name(parts[index + 1]):
            result['model'] = parts[index + 1]; index += 2; continue
        if not key.startswith('--'): index += 1; continue
        if not equal and index + 1 < len(parts) and not parts[index + 1].startswith('--'):
            value = parts[index + 1]; index += 1
        name = key[2:].replace('-', '_')
        if name in ('model', 'served_model_name', 'revision') and model_name(value): result[name] = value
        elif name in ('max_model_len', 'tensor_parallel_size', 'pipeline_parallel_size') and re.fullmatch(r'[0-9]{1,9}', value):
            number = int(value)
            if 0 < number <= (100000000 if name == 'max_model_len' else 64): result[name] = number
        elif name == 'gpu_memory_utilization':
            try: number = float(value)
            except ValueError: number = math.nan
            if math.isfinite(number) and 0 < number <= 1: result[name] = number
        elif name == 'dtype' and value in ('auto', 'half', 'float16', 'bfloat16', 'float', 'float32'): result[name] = value
        elif name == 'quantization' and re.fullmatch(r'[a-z][a-z0-9_-]{0,63}', value): result[name] = value
        index += 1
    return result


def matches(item, expected):
    if not isinstance(expected, dict) or item['Id'] != expected.get('id') or item['Image'] != expected.get('image'): return False
    hosts = [item['HostConfig']]
    for key, empty in (('OomKillDisable', False), ('Dns', []), ('DnsOptions', []), ('DnsSearch', [])):
        value = item['HostConfig'].get(key)
        if key in item['HostConfig'] and (value is None or (value is False if key == 'OomKillDisable' else isinstance(value, list) and not value)):
            hosts = [dict(host, **{key: alternative}) for host in hosts for alternative in (None, empty)]
    return any(hashlib.sha256(json.dumps([item['Config'], host], sort_keys=True).encode()).hexdigest() == expected.get('config_sha256') for host in hosts)


def open_model_config(root, candidate):
    """解析后再逐级锚定目录，不让读取跟随并发替换的目录符号链接。"""
    relative = candidate.relative_to(root)
    directory = os.open(root.anchor, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in (*root.parts[1:], *relative.parent.parts):
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory); directory = child
        return os.open(relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    finally: os.close(directory)


def model_files(asset):
    """读取主机模型配置；不执行模型代码，也不把配置摘要当作权重校验。"""
    def unavailable(reason): return {'status': 'unavailable', 'origin': 'host_model_config', 'reason': reason, 'weights_verified': False}
    if asset.get('identity_matches') is not True: return unavailable('deployment_identity_unverified')
    source = asset.get('source_model_path'); mount = asset.get('model_mount')
    if not isinstance(source, str) or not isinstance(mount, dict) or not isinstance(mount.get('source'), str) or not Path(source).is_absolute() or not Path(mount['source']).is_absolute(): return unavailable('model_path_unknown')
    try:
        root = Path(mount['source']).resolve(strict=True); model = Path(source).resolve(strict=True)
        if root == Path(root.anchor): return unavailable('unregistered_model_mount')
        if not model.is_relative_to(root): return unavailable('outside_model_mount')
        if not model.is_dir(): return unavailable('model_path_not_directory')
        candidate = (model / 'config.json').resolve(strict=True)
        if not candidate.is_relative_to(root): return unavailable('outside_model_mount')
        with os.fdopen(open_model_config(root, candidate), 'rb') as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode): return unavailable('config_not_regular')
            if not 0 < before.st_size <= 1024*1024: return unavailable('config_size_invalid')
            data = stream.read(1024*1024+1); after = os.fstat(stream.fileno())
        identity = lambda value: (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns)
        if identity(before) != identity(after) or len(data) != before.st_size or Path(source).resolve(strict=True) != model or Path(mount['source']).resolve(strict=True) != root or (model/'config.json').resolve(strict=True) != candidate or identity(candidate.stat()) != identity(after):
            return unavailable('config_changed_during_read')
        def invalid_number(value): raise ValueError('配置数值不是有限数')
        document = json.loads(data, parse_constant=invalid_number)
        if not isinstance(document, dict): return unavailable('config_invalid')
        def label(value): return value if isinstance(value, str) and re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]{0,127}', value) else None
        def positive(value, maximum): return value if type(value) is int and 0 < value <= maximum else None
        architectures = document.get('architectures')
        architectures = [value for value in architectures[:16] if label(value)] if isinstance(architectures, list) else []
        quant = document.get('quantization_config'); quantization = {}
        if isinstance(quant, dict):
            for key, source_key in (('method', 'quant_method'), ('algorithm', 'quant_algo')):
                value = label(quant.get(source_key))
                if value is not None: quantization[key] = value
            for key, maximum in (('bits', 32), ('group_size', 1048576)):
                value = positive(quant.get(key), maximum)
                if value is not None: quantization[key] = value
        dtype = document.get('torch_dtype', document.get('dtype'))
        revision = document.get('_commit_hash')
        return {'status': 'read', 'origin': 'host_model_config', 'weights_verified': False,
            'resolved_model_path': str(model), 'config_sha256': hashlib.sha256(data).hexdigest(),
            'file_identity': {'device': after.st_dev, 'inode': after.st_ino, 'size': after.st_size, 'mtime_ns': after.st_mtime_ns},
            'model_type': label(document.get('model_type')), 'architectures': architectures,
            'dtype': dtype if dtype in ('float16', 'bfloat16', 'float32', 'float64', 'float8_e4m3fn', 'float8_e5m2') else None,
            'max_position_embeddings': positive(document.get('max_position_embeddings'), 2**31-1),
            'declared_revision': revision if isinstance(revision, str) and re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', revision) else None,
            'quantization': quantization or None}
    except FileNotFoundError: return unavailable('config_not_found')
    except (OSError, RuntimeError): return unavailable('config_unreadable')
    except (ValueError, TypeError): return unavailable('config_invalid')


def asset(item, expected, registration):
    if not isinstance(item, dict) or not all(isinstance(item.get(key), dict) for key in ('Config', 'HostConfig', 'State')) or not isinstance(item.get('Mounts', []), list) or not all(isinstance(mount, dict) for mount in item.get('Mounts', [])):
        raise ValueError('容器元数据结构无效')
    if not isinstance(item.get('Id'), str) or not re.fullmatch(r'[0-9a-f]{64}', item['Id']) or not isinstance(item.get('Image'), str) or not re.fullmatch(r'sha256:[0-9a-f]{64}', item['Image']):
        raise ValueError('容器或镜像身份无效')
    config = item['Config']; values = parameters(config); model = values.get('model'); mounts = []
    if model and model.startswith('/'):
        for mount in item.get('Mounts', []):
            source, destination = mount.get('Source'), mount.get('Destination')
            if mount.get('Type') not in ('bind', 'volume') or not all(isinstance(value, str) and value.startswith('/') and '..' not in PurePosixPath(value).parts for value in (source, destination)): continue
            try: suffix = PurePosixPath(model).relative_to(destination)
            except ValueError: continue
            mounts.append((len(destination), {'source': source, 'destination': destination, 'read_only': mount.get('RW') is False}, str(PurePosixPath(source) / suffix)))
    selected = max(mounts, key=lambda value: value[0]) if mounts else None
    image = config.get('Image')
    if not isinstance(image, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_./:-]{0,511}(?:@sha256:[0-9a-f]{64})?', image): image = None
    running = item['State'].get('Running'); restarts = item.get('RestartCount')
    verified = matches(item, expected)
    return {'registration': registration, 'exists': True, 'state': 'running' if running is True else 'stopped' if running is False else 'unknown',
        'identity_matches': verified, 'container_id': item['Id'], 'image_id': item['Image'], 'image_ref': image,
        'container_config_sha256': expected.get('config_sha256') if verified else None,
        'parameters': values, 'source_model_path': selected[2] if selected else None, 'model_mount': selected[1] if selected else None,
        'restart_count': restarts if type(restarts) is int and restarts >= 0 else None, 'error': None}


def declared_engine_bindings(policy):
    """仅解析固定源码的明确声明；不执行代码，也不推断动态表达式。"""
    pins = policy.get('files', {})
    name = 'spark_legacy_remote.py' if 'spark_legacy_remote.py' in pins else 'remote_agent.py'
    if name not in pins: return {}
    try:
        path = Path(policy['legacy_root']) / name
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= 256*1024: raise ValueError('绑定来源大小无效')
            data = stream.read(256*1024+1); after = os.fstat(stream.fileno())
        identity = lambda value: (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns)
        if identity(before) != identity(after) or len(data) != before.st_size or hashlib.sha256(data).hexdigest() != pins[name]:
            raise ValueError('绑定来源身份变化')
        tree = ast.parse(data)
    except (OSError, ValueError, SyntaxError, UnicodeError, RecursionError) as error:
        raise ValueError('固定服务绑定源码未通过核对') from error
    aliases = {'QWEN': 'qwen', 'DEEP': 'deepseek', 'EMBED': 'embedding'}
    nodes = list(ast.walk(tree)); shadowed = set()
    for node in nodes:
        if isinstance(node, ast.alias):
            if node.name == '*': return {}
            shadowed.add(node.asname or node.name.split('.')[0])
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.ExceptHandler)):
            shadowed.add(node.name)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ('globals', 'locals', 'vars', 'exec', 'eval'):
            return {}
        elif type(node).__name__ in ('MatchAs', 'MatchStar', 'MatchMapping'):
            shadowed.add(getattr(node, 'name', None)); shadowed.add(getattr(node, 'rest', None))
    stores = {key: [node for node in nodes if isinstance(node, ast.Name) and node.id == key and isinstance(node.ctx, (ast.Store, ast.Del))] for key in aliases}
    bindings = {}
    for statement in tree.body:
        if not isinstance(statement, ast.Assign) or len(statement.targets) != 1: continue
        target = statement.targets[0]; value = statement.value
        if not isinstance(target, ast.Name) or target.id not in aliases or target.id in shadowed or stores[target.id] != [target]: continue
        if not isinstance(value, ast.Constant) or not isinstance(value.value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', value.value): continue
        if value.value in bindings.values(): raise ValueError('多个引擎声明指向同一容器，不能确定服务绑定')
        bindings[aliases[target.id]] = value.value
    return bindings


def registered_bindings(policy, targets):
    """登记关系不代表已验证部署；调用方仍须核对实际资产身份。"""
    bindings = {name: {'container.' + name} for name in targets}
    owners = {'container.' + name: name for name in targets}
    def add(binding, name):
        if name not in targets: return
        if binding in owners and owners[binding] != name: raise ValueError('同一服务绑定指向多个登记容器')
        owners[binding] = name; bindings[name].add(binding)
    for binding, name in declared_engine_bindings(policy).items(): add(binding, name)
    for binding, observer in policy['observers'].items(): add(binding, observer['container'])
    return {name: sorted(values) for name, values in bindings.items()}


def collect(policy, runner=subprocess.run, clock=time.monotonic, binding=None):
    result = {'node_id': policy['node_id'], 'online': True, 'observed_at': time.time(), 'supported': policy['kind'] == 'spark', 'complete': True, 'assets': {}}
    if not result['supported']: return result
    manifest = Path(policy['legacy_root']) / 'manifest.json'
    if manifest.is_symlink() or not manifest.is_file() or manifest.stat().st_size > 1024*1024: raise ValueError('模型清单来源无效')
    document = json.loads(manifest.read_text())
    known = document.get('containers') if isinstance(document, dict) else None
    if not isinstance(known, dict) or len(known) > 128: raise ValueError('模型容器清单格式无效')
    targets = {name: (expected, 'legacy_manifest') for name, expected in known.items()}
    for observer in policy['observers'].values():
        name = observer['container']
        if name in targets and targets[name][0] != observer['identity']: raise ValueError('同一容器登记身份冲突')
        targets.setdefault(name, (observer['identity'], 'observer'))
    if len(targets) > 128 or not all(isinstance(name, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', name) for name in targets): raise ValueError('模型容器绑定无效')
    deadline = clock() + 8
    bindings = registered_bindings(policy, targets)
    if binding is not None:
        selected = [name for name, values in bindings.items() if binding in values]
        if len(selected) != 1: raise ValueError('服务绑定未登记或存在歧义')
        targets = {selected[0]: targets[selected[0]]}
    for name, (expected, registration) in targets.items():
        remaining = deadline - clock()
        if remaining <= 0:
            result['complete'] = False
            result['assets'][name] = {'registration': registration, 'exists': None, 'state': 'unknown', 'identity_matches': None, 'error': 'deadline_exceeded', 'bindings': bindings[name]}
            continue
        try:
            response = runner(['docker', 'inspect', name], capture_output=True, text=True, timeout=remaining)
            if response.returncode or len(response.stdout.encode()) > 4*1024*1024: raise ValueError('容器检查未完成')
            items = json.loads(response.stdout)
            if not isinstance(items, list) or len(items) != 1: raise ValueError('容器检查数量无效')
            result['assets'][name] = asset(items[0], expected, registration)
            observed = result['assets'][name]
            if observed['parameters'].get('model'):
                observed['model_files'] = model_files(observed) if clock() < deadline else {'status': 'unavailable', 'origin': 'host_model_config', 'reason': 'deadline_exceeded', 'weights_verified': False}
                if observed['model_files']['status'] != 'read': result['complete'] = False
            if result['assets'][name]['state'] == 'unknown': result['complete'] = False
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
            result['complete'] = False
            result['assets'][name] = {'registration': registration, 'exists': None, 'state': 'unknown', 'identity_matches': None, 'error': 'inspect_failed'}
        result['assets'][name]['bindings'] = bindings[name]
    return result
