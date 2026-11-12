"""通过固定本机入口或独立受限 SSH 身份并发读取节点，不执行控制动作。"""
import json
import os
import re
import signal
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from core.modes import identifier

REQUEST = json.dumps({'version': 1, 'method': 'status', 'params': {}})


def run_probe(command, **kwargs):
    timeout = kwargs.pop('timeout')
    payload = kwargs.pop('input')
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, start_new_session=True) as process:
        try:
            stdout, stderr = process.communicate(payload, timeout=timeout)
        except subprocess.TimeoutExpired:
            # 仅结束本次创建的只读进程组，包含本机代理尚未结束的只读子进程。
            try: os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError: pass
            process.communicate()
            raise
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def private_file(path):
    stat = path.stat()
    if path.is_symlink() or not path.is_file() or stat.st_uid != os.geteuid() or stat.st_mode & 0o077:
        raise ValueError('节点连接文件身份或权限无效')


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
    def __init__(self, root, home=None, runner=run_probe):
        self.root = Path(root)
        self.home = Path.home() if home is None else Path(home)
        self.runner = runner

    def collect(self, node_ids):
        node_ids = list(node_ids)
        if not node_ids: return {}
        try:
            path = self.root / 'fleet.json'; private_file(path)
            config = json.loads(path.read_text()); validate_fleet(config)
        except (OSError, ValueError):
            return {node: {'online': False, 'error': '节点采样连接尚未配置或未通过校验'} for node in node_ids}
        with ThreadPoolExecutor(max_workers=min(32, len(node_ids))) as pool:
            return dict(zip(node_ids, pool.map(lambda node: self.read(node, config), node_ids)))

    def read(self, node, config):
        try:
            if node == config['local_node']:
                command = [sys.executable, '-B', str(self.home / '.local/share/sparkmanager-node/current/spark_node.py')]
            else:
                if node not in config['peers']: raise ValueError('未配置该节点连接')
                peer = config['peers'][node]
                key = self.root / 'ssh/readonly_ed25519'; hosts = self.root / 'ssh/known_hosts'
                private_file(key); private_file(hosts)
                command = ['ssh', '-F', '/dev/null', '-T', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
                           '-o', 'IdentitiesOnly=yes', '-o', 'ForwardAgent=no', '-o', 'ClearAllForwardings=yes',
                           '-o', 'ConnectTimeout=5', '-o', 'ServerAliveInterval=3', '-o', 'ServerAliveCountMax=1',
                           '-o', 'UserKnownHostsFile=' + str(hosts), '-o', 'GlobalKnownHostsFile=/dev/null',
                           '-i', str(key), '-p', str(peer['port']), '-l', peer['user'], peer['host'],
                           'python3 -B .local/share/sparkmanager-node/current/spark_node.py']
            response = self.runner(command, input=REQUEST, capture_output=True, text=True, timeout=10)
            if response.returncode or len(response.stdout.encode()) > 4 * 1024 * 1024:
                raise ValueError('节点采样失败或响应超限')
            envelope = json.loads(response.stdout)
            if not isinstance(envelope, dict) or type(envelope.get('version')) is not int or envelope['version'] != 1 or envelope.get('ok') is not True:
                raise ValueError('节点只读协议未通过')
            value = envelope.get('result')
            if not isinstance(value, dict) or value.get('node_id') != node or value.get('online') is not True:
                raise ValueError('节点身份与登记不匹配')
            return value
        except (OSError, ValueError, subprocess.SubprocessError):
            return {'online': False, 'error': '节点只读采样、主机或节点身份未通过校验'}
