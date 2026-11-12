"""把已登记服务解析为可引用的来源快照；不授予部署或权重已验证状态。"""
import hashlib
import math
import re
import time
from pathlib import PurePosixPath
from urllib.parse import urlsplit

from .database import canonical


def digest(value, prefix=''):
    return isinstance(value, str) and re.fullmatch(re.escape(prefix) + r'[0-9a-f]{64}', value) is not None


def absolute_path(value):
    return isinstance(value, str) and len(value) <= 4096 and value.startswith('/') and '..' not in PurePosixPath(value).parts and not any(ord(c) < 32 for c in value)


def source_parameters(values):
    if not isinstance(values, dict): raise ValueError('来源模型启动参数无效')
    result = {}
    for key in ('model', 'served_model_name', 'revision', 'max_model_len', 'gpu_memory_utilization', 'tensor_parallel_size', 'pipeline_parallel_size', 'dtype', 'quantization'):
        if key not in values: continue
        value = values[key]
        if key in ('model', 'served_model_name', 'revision'):
            if not isinstance(value, str) or not re.fullmatch(r'/?[A-Za-z0-9_][A-Za-z0-9_.:/@+-]{0,1023}', value) or '..' in PurePosixPath(value).parts: raise ValueError('来源模型标识无效')
            if '://' in value and (urlsplit(value).username is not None or urlsplit(value).password is not None): raise ValueError('来源模型标识含凭据')
        elif key == 'gpu_memory_utilization':
            if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= 1: raise ValueError('来源内存比例无效')
        elif key in ('max_model_len', 'tensor_parallel_size', 'pipeline_parallel_size'):
            if type(value) is not int or not 0 < value <= (100000000 if key == 'max_model_len' else 64): raise ValueError('来源数值参数无效')
        elif key == 'dtype':
            if value not in ('auto', 'half', 'float16', 'bfloat16', 'float', 'float32'): raise ValueError('来源数据类型无效')
        elif not isinstance(value, str) or not re.fullmatch(r'[a-z][a-z0-9_-]{0,63}', value): raise ValueError('来源量化参数无效')
        result[key] = value
    if 'model' not in result: raise ValueError('来源没有明确模型标识')
    return result


def resolve_model_source(registry, nodes, service_id, now=None):
    """固定目录修订、部署和配置身份；普通清单读取不校验大体积权重。"""
    revision = registry.get('revision')
    if type(revision) is not int or revision < 1: raise ValueError('来源登记目录修订无效')
    service = registry['services'].get(service_id)
    if not service or service['driver'] != 'legacy_engine': raise ValueError('来源服务未登记为支持的模型引擎')
    now = time.time() if now is None else now
    members = {}; observations = {}
    for node_id, binding in service['members'].items():
        node = nodes.get(node_id, {})
        if node.get('node_id') != node_id or node.get('online') is not True or node.get('supported') is not True:
            raise ValueError('来源参与节点离线、身份不符或未提供资产清单：' + node_id)
        sampled = node.get('observed_at')
        if type(sampled) not in (int, float) or not math.isfinite(sampled) or not -5 <= now - sampled <= 30:
            raise ValueError('来源参与节点采样已过期或无效：' + node_id)
        assets = node.get('assets')
        if not isinstance(assets, dict): raise ValueError('来源参与节点资产格式无效')
        candidates = [(name, value) for name, value in assets.items() if isinstance(value, dict) and isinstance(value.get('bindings'), list) and binding in value['bindings']]
        if len(candidates) != 1: raise ValueError('来源服务绑定缺失或存在多个资产：' + node_id)
        name, asset = candidates[0]
        if asset.get('exists') is not True or asset.get('identity_matches') is not True or asset.get('state') not in ('running', 'stopped'):
            raise ValueError('来源部署身份或实际状态未通过核对：' + node_id)
        if not digest(asset.get('container_id')) or not digest(asset.get('image_id'), 'sha256:') or not digest(asset.get('container_config_sha256')):
            raise ValueError('来源容器、镜像或配置身份不完整')
        files = asset.get('model_files')
        if not isinstance(files, dict) or files.get('status') != 'read' or files.get('origin') != 'host_model_config' or not digest(files.get('config_sha256')) or not absolute_path(files.get('resolved_model_path')):
            raise ValueError('来源主机模型配置尚未核对')
        identity = files.get('file_identity')
        if not isinstance(identity, dict) or not all(type(identity.get(key)) is int and identity[key] >= 0 for key in ('device', 'inode', 'size', 'mtime_ns')) or not 0 < identity['size'] <= 1024*1024:
            raise ValueError('来源主机模型配置文件身份无效')
        mount = asset.get('model_mount')
        if not absolute_path(asset.get('source_model_path')) or not isinstance(mount, dict) or not absolute_path(mount.get('source')) or not absolute_path(mount.get('destination')) or type(mount.get('read_only')) is not bool:
            raise ValueError('来源模型路径或登记挂载不完整')
        members[node_id] = {'binding': binding, 'container': name, 'container_id': asset['container_id'],
            'image_id': asset['image_id'], 'container_config_sha256': asset['container_config_sha256'],
            'parameters': source_parameters(asset.get('parameters')),
            'model': {'source_model_path': asset['source_model_path'], 'resolved_model_path': files['resolved_model_path'],
                      'mount': {key: mount[key] for key in ('source', 'destination', 'read_only')},
                      'config_sha256': files['config_sha256'], 'file_identity': {key: identity[key] for key in ('device', 'inode', 'size', 'mtime_ns')}}}
        observations[node_id] = sampled
    source = {'version': 1, 'registry_revision': revision, 'service_id': service_id, 'driver': service['driver'],
              'protected': service['protected'], 'actions': sorted(service['actions']), 'members': members}
    return dict(source, fingerprint=hashlib.sha256(canonical(source).encode()).hexdigest(), observations=observations,
                weights_verified=False, deployable=False)
