"""通过 Mac 已认证的 SSH 连接引导受限只读节点，不复制现有私钥。"""
import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def ssh_arguments(node):
    for key, value, pattern in [('host', node.get('host'), r'[A-Za-z0-9][A-Za-z0-9.:-]{0,252}'),
                                 ('user', node.get('user'), r'[A-Za-z_][A-Za-z0-9_-]{0,63}'),
                                 ('alias', node.get('ssh_alias') or node.get('host'), r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,252}'),
                                 ('python', node.get('python', 'python3'), r'python3(?:\.[0-9]+)?|(?:/[A-Za-z0-9_.-]+)+')]:
        if not isinstance(value, str) or not re.fullmatch(pattern, value): raise ValueError('连接字段无效：' + key)
    port = node.get('ssh_port', 22)
    if type(port) is not int or not 1 <= port <= 65535: raise ValueError('连接端口无效')
    command = ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes', '-o', 'ForwardAgent=no',
               '-o', 'ClearAllForwardings=yes', '-o', 'ConnectTimeout=8', '-o', 'Hostname=' + node['host'],
               '-p', str(port), '-l', node['user']]
    identity = node.get('identity_file')
    if identity:
        if not isinstance(identity, str) or any(ord(c) < 32 for c in identity): raise ValueError('密钥引用无效')
        command += ['-i', str(Path(identity).expanduser()), '-o', 'IdentitiesOnly=yes']
    return command + [node.get('ssh_alias') or node['host']]


def remote(node, request):
    program = (ROOT / 'scripts/node_setup_remote.py').read_text()
    command = ssh_arguments(node) + [shlex.join([node.get('python', 'python3'), '-B', '-c', program])]
    result = subprocess.run(command, input=json.dumps(request, ensure_ascii=False), capture_output=True, text=True, timeout=60)
    if result.returncode: raise RuntimeError('节点引导未完成：' + node['id'] + ' ' + result.stderr[-1500:])
    if len(result.stdout.encode()) > 4 * 1024 * 1024: raise ValueError('节点引导响应超限')
    response = json.loads(result.stdout)
    if not isinstance(response, dict) or 'error' in response: raise ValueError('节点引导返回无效')
    return response


def provision(config, invoke=remote, discover_only=False):
    if not isinstance(config, dict) or set(config) != {'version', 'coordinator', 'nodes'} or type(config['version']) is not int or config['version'] != 1 or not isinstance(config['nodes'], list) or not 1 <= len(config['nodes']) <= 32:
        raise ValueError('引导配置格式无效')
    nodes = config['nodes']; ids = set(); endpoints = set()
    for node in nodes:
        if not isinstance(node, dict) or not isinstance(node.get('id'), str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', node['id']) or node['id'] in ids or node.get('kind') not in ('spark', 'dify') or not isinstance(node.get('observers'), dict):
            raise ValueError('引导节点重复或字段无效')
        ssh_arguments(node)
        endpoint = (node['host'], node.get('ssh_port', 22), node['user'])
        if endpoint in endpoints: raise ValueError('同一节点不能重复引导')
        ids.add(node['id']); endpoints.add(endpoint)
    if config['coordinator'] not in ids: raise ValueError('协调节点未登记')
    head = next(node for node in nodes if node['id'] == config['coordinator'])
    if head['kind'] != 'spark': raise ValueError('协调节点须为 Spark')
    discovered = {}
    for node in nodes:
        value = invoke(node, {'action': 'discover', 'node_id': node['id'], 'kind': node['kind'], 'observers': node['observers']})
        if value.get('policy', {}).get('node_id') != node['id'] or not isinstance(value.get('host_key'), str) or not value['host_key'].startswith('ssh-ed25519 '):
            raise ValueError('已认证连接返回的节点策略或主机公钥无效')
        discovered[node['id']] = value
    if discover_only: return {'stage': 'discovered', 'discoveries': discovered}
    files = {name: (ROOT / name).read_text() for name in ('agents/node_rpc.py', 'agents/readonly_probe.py')}
    digest = hashlib.sha256(json.dumps(files, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
    for node in nodes:
        bundle = {'version': '0.3.0', 'digest': digest, 'files': files, 'policy': discovered[node['id']]['policy']}
        receipt = invoke(node, {'action': 'install', 'bundle': bundle})
        if receipt.get('node_id') != node['id'] or receipt.get('readonly') is not True or receipt.get('digest') != digest:
            raise ValueError('节点安装身份与只读能力未通过')
    public = invoke(head, {'action': 'reader_key'})['public_key']
    fleet = {'version': 1, 'local_node': head['id'], 'peers': {}}; host_lines = []; authorizations = {}
    for node in nodes:
        if node['id'] == head['id']: continue
        authorization = invoke(node, {'action': 'authorize', 'public_key': public})
        if authorization.get('restricted') is not True: raise ValueError('只读公钥授权未通过')
        authorizations[node['id']] = authorization
        port = node.get('ssh_port', 22)
        fleet['peers'][node['id']] = {'host': node['host'], 'user': node['user'], 'port': port}
        host = node['host'] if port == 22 else '[' + node['host'] + ']:' + str(port)
        host_lines.append(host + ' ' + discovered[node['id']]['host_key'])
    result = invoke(head, {'action': 'configure', 'fleet': fleet, 'host_lines': host_lines})
    if result.get('configured') is not True: raise ValueError('协调节点只读连接配置未完成')
    return {'nodes': [node['id'] for node in nodes], 'digest': digest, 'readonly': True, 'discoveries': discovered, 'authorizations': authorizations}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--receipt', type=Path, required=True)
    parser.add_argument('--discover-only', action='store_true')
    args = parser.parse_args()
    if args.config.is_symlink() or args.config.stat().st_uid != os.geteuid() or args.config.stat().st_mode & 0o077:
        raise ValueError('引导配置须归当前账号所有且权限为 0600')
    receipt = provision(json.loads(args.config.read_text()), discover_only=args.discover_only)
    if args.receipt.is_symlink(): raise ValueError('回执路径不能为符号链接')
    args.receipt.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(args.receipt, 'w', opener=lambda path, flags: os.open(path, flags, 0o600)) as stream:
        json.dump(receipt, stream, ensure_ascii=False, indent=2)
    args.receipt.chmod(0o600)
    print(json.dumps({'stage': 'discovered' if args.discover_only else 'provisioned', 'nodes': len(receipt['discoveries']), 'receipt': str(args.receipt)}, ensure_ascii=False))


if __name__ == '__main__':
    main()
