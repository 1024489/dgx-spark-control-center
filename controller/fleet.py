"""通过固定本机入口或独立受限 SSH 身份并发读取节点，不执行控制动作。"""
import json
import hashlib
import math
import os
import re
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from core.modes import identifier
from core.database import canonical
from core.node_storage import validate_storage
from core.system_versions import validate_inventory as validate_system_inventory

REQUEST = json.dumps({'version': 1, 'method': 'status', 'params': {}})


def run_isolated(command, **kwargs):
    timeout = kwargs.pop('timeout')
    payload = kwargs.pop('input')
    cancel_event=kwargs.pop('cancel_event',None)
    if cancel_event is not None and cancel_event.is_set():raise subprocess.TimeoutExpired(command,timeout)
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, start_new_session=True) as process:
        try:
            if cancel_event is None:stdout, stderr = process.communicate(payload, timeout=timeout)
            else:
                deadline=time.monotonic()+timeout
                while True:
                    remaining=deadline-time.monotonic()
                    if cancel_event.is_set() or remaining<=0:raise subprocess.TimeoutExpired(command,timeout)
                    try:
                        stdout,stderr=process.communicate(payload,timeout=min(.1,remaining));break
                    except subprocess.TimeoutExpired:payload=None
        except subprocess.TimeoutExpired:
            # 仅结束本次创建的调用进程组；写操作的结果由动作回执另行核对。
            try: os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError: pass
            process.communicate()
            raise
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def private_file(path):
    stat = path.stat()
    if path.is_symlink() or not path.is_file() or stat.st_uid != os.geteuid() or stat.st_mode & 0o077:
        raise ValueError('节点连接文件身份或权限无效')


def ssh_base(peer, key, hosts):
    private_file(key); private_file(hosts)
    return ['ssh', '-F', '/dev/null', '-T', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
            '-o', 'IdentitiesOnly=yes', '-o', 'ForwardAgent=no', '-o', 'ClearAllForwardings=yes',
            '-o', 'ConnectTimeout=5', '-o', 'ServerAliveInterval=3', '-o', 'ServerAliveCountMax=1',
            '-o', 'UserKnownHostsFile=' + str(hosts), '-o', 'GlobalKnownHostsFile=/dev/null',
            '-i', str(key), '-p', str(peer['port']), '-l', peer['user'], peer['host']]


def validate_fleet(data):
    if not isinstance(data, dict) or set(data) != {'version', 'local_node', 'peers'} or type(data['version']) is not int or data['version'] != 1 or not identifier(data['local_node']):
        raise ValueError('节点连接目录格式无效')
    peers = data['peers']
    if not isinstance(peers, dict) or len(peers) > 31 or data['local_node'] in peers:
        raise ValueError('远端节点目录无效')
    targets = set()
    for node, spec in peers.items():
        if not identifier(node) or not isinstance(spec, dict) or set(spec) != {'host', 'user', 'port'}:
            raise ValueError('远端节点字段无效')
        if not isinstance(spec['host'], str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.:-]{0,252}', spec['host']):
            raise ValueError('远端主机无效')
        if not isinstance(spec['user'], str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_-]{0,63}', spec['user']) or type(spec['port']) is not int or not 1 <= spec['port'] <= 65535:
            raise ValueError('远端用户或端口无效')
        target = (spec['host'], spec['port'], spec['user'])
        if target in targets: raise ValueError('同一目标不能登记为多个节点')
        targets.add(target)


class FleetReader:
    def __init__(self, root, home=None, runner=run_isolated):
        self.root = Path(root)
        self.home = Path.home() if home is None else Path(home)
        self.runner = runner

    def inventory(self, node_ids):
        return self.collect(node_ids, method='inventory')

    def storage_inventory(self,node):
        try:
            pin=self.weight_identity(node)
            value=self.weight_query(node,'storage.inventory',{},'storage',12,pin)
            return validate_storage(value)
        except (OSError,subprocess.SubprocessError) as error:raise ValueError('节点存储连接未取得，容量未知') from error

    def system_inventory(self,node):
        pin=self.weight_identity(node)
        value=self.weight_query(node,'system.inventory',{},'system',12,pin)
        return dict(transport_pin=pin,inventory=validate_system_inventory(value))

    def command(self, node, config):
        if node == config['local_node']:
            return [sys.executable, '-B', str(self.home / '.local/share/sparkmanager-node/current/spark_node.py')]
        if node not in config['peers']: raise ValueError('未配置该节点连接')
        return ssh_base(config['peers'][node], self.root/'ssh/readonly_ed25519', self.root/'ssh/known_hosts') + ['python3 -B .local/share/sparkmanager-node/current/spark_node.py']

    def weight_manifest(self, node, binding, expected, *, transport_pin=None):
        return self.weight_query(node, 'weights.manifest', {'binding': binding, 'expected': expected}, 'manifest', 15, transport_pin)

    def weight_hash(self, node, binding, expected, manifest_sha256, file_index, request_id, *, transport_pin=None):
        return self.weight_query(node, 'weights.hash_file', {'binding': binding, 'expected': expected, 'manifest_sha256': manifest_sha256, 'file_index': file_index, 'request_id': request_id}, 'hash', 210, transport_pin)

    def weight_settle(self, node, request_id, *, transport_pin=None):
        return self.weight_query(node, 'weights.settle', {'request_id': request_id}, 'busy', 10, transport_pin)

    def weight_busy(self, node):
        return self.weight_query(node, 'weights.busy', {}, 'busy', 10)

    def model_runtime(self, node, binding, expected, *, transport_pin=None):
        value=self.weight_query(node,'model.runtime',{'binding':binding,'expected':expected},'runtime',30,transport_pin)
        if value.get('source') != expected or type(value.get('complete')) is not bool or value.get('deployment_verified') is not False:
            raise ValueError('节点运行时来源或元数据边界未确认')
        return value

    def weight_identity(self, node, config=None):
        if config is None:
            path = self.root/'fleet.json'; private_file(path)
            config = json.loads(path.read_text()); validate_fleet(config)
        if node == config['local_node']: target = {'local_home':str(self.home.resolve())}
        elif node in config['peers']:
            key,hosts = self.root/'ssh/readonly_ed25519',self.root/'ssh/known_hosts'
            private_file(key); private_file(hosts); info = key.stat()
            target = {'peer':config['peers'][node], 'key_path':str(key.resolve()),
                      'key_identity':[info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns],
                      'hosts_sha256':hashlib.sha256(hosts.read_bytes()).hexdigest()}
        else: raise ValueError('未配置该节点连接')
        return hashlib.sha256(canonical({'node':node,'target':target}).encode()).hexdigest()

    def weight_query(self, node, method, params, field, timeout, transport_pin=None):
        try:
            path = self.root/'fleet.json'; private_file(path)
            config = json.loads(path.read_text()); validate_fleet(config)
            if transport_pin is not None and self.weight_identity(node,config) != transport_pin:
                raise ValueError('只读查询连接已变化，不能在替换节点核对原请求')
            request = json.dumps({'version': 1, 'method': method, 'params': params}, allow_nan=False)
            response = self.runner(self.command(node, config), input=request, capture_output=True, text=True, timeout=timeout)
            if response.returncode or len(response.stdout.encode()) > 4*1024*1024: raise ValueError('节点只读请求未完成')
            envelope = json.loads(response.stdout)
            if not isinstance(envelope, dict) or type(envelope.get('version')) is not int or envelope['version'] != 1 or envelope.get('ok') is not True:
                raise ValueError('节点只读协议未通过')
            value = envelope.get('result')
            if not isinstance(value, dict) or set(value) != {'node_id', 'online', 'observed_at', field} or value['node_id'] != node or value['online'] is not True or type(value['observed_at']) not in (int, float) or not math.isfinite(value['observed_at']) or value['observed_at'] < 0:
                raise ValueError('节点只读响应身份或结构无效')
            if (field == 'busy' and type(value[field]) is not bool) or (field != 'busy' and not isinstance(value[field], dict)):
                raise ValueError('节点只读结果类型无效')
            if transport_pin is not None and self.weight_identity(node) != transport_pin:
                raise ValueError('只读请求期间连接身份发生变化')
            return value[field]
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            raise ValueError('节点只读查询未确认，不将未知视为空闲或校验成功') from error

    def collect(self, node_ids, *, method='status', config=None):
        if method not in ('status', 'inventory'): raise ValueError('不支持的固定只读查询')
        node_ids = list(node_ids)
        if not node_ids: return {}
        try:
            if config is None:
                path = self.root / 'fleet.json'; private_file(path)
                config = json.loads(path.read_text())
            validate_fleet(config)
        except (OSError, ValueError):
            return {node: {'online': False, 'error': '节点采样连接尚未配置或未通过校验'} for node in node_ids}
        with ThreadPoolExecutor(max_workers=min(32, len(node_ids))) as pool:
            return dict(zip(node_ids, pool.map(lambda node: self.read(node, config, method=method), node_ids)))

    def read(self, node, config, *, method='status'):
        try:
            command = self.command(node, config)
            request = REQUEST if method == 'status' else json.dumps({'version': 1, 'method': 'inventory', 'params': {}})
            response = self.runner(command, input=request, capture_output=True, text=True, timeout=10)
            if response.returncode or len(response.stdout.encode()) > 4 * 1024 * 1024:
                raise ValueError('节点采样失败或响应超限')
            envelope = json.loads(response.stdout)
            if not isinstance(envelope, dict) or type(envelope.get('version')) is not int or envelope['version'] != 1 or envelope.get('ok') is not True:
                raise ValueError('节点只读协议未通过')
            value = envelope.get('result')
            if not isinstance(value, dict) or value.get('node_id') != node or value.get('online') is not True:
                raise ValueError('节点身份与登记不匹配')
            if method == 'inventory' and (set(value) != {'node_id', 'online', 'observed_at', 'supported', 'complete', 'assets'} or type(value['supported']) is not bool or type(value['complete']) is not bool or not isinstance(value['assets'], dict) or len(value['assets']) > 128 or type(value['observed_at']) not in (int, float) or not math.isfinite(value['observed_at']) or value['observed_at'] < 0):
                raise ValueError('节点模型资产结构不完整')
            return value
        except (OSError, ValueError, subprocess.SubprocessError):
            return {'online': False, 'error': '节点只读采样、主机或节点身份未通过校验'}
