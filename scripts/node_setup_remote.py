"""仅引导本应用只读节点入口及专用公钥，不安装控制器或修改模型服务。"""
import base64
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path


def private_dir(path):
    if any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError('私有组件目录不能经过符号链接')
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.stat().st_uid != os.geteuid() or path.stat().st_mode & 0o077:
        raise ValueError('组件目录须归当前账号所有且权限为 0700')


def write_private(path, text):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError('拒绝覆盖非普通文件')
    temporary = path.with_name(path.name + '.next')
    with open(temporary, 'x', opener=lambda p, flags: os.open(p, flags, 0o600)) as stream:
        stream.write(text)
    try: os.replace(temporary, path)
    finally: temporary.unlink(missing_ok=True)


def switch_current(base, target):
    temporary = base / 'current.next'
    if temporary.exists() or temporary.is_symlink(): raise ValueError('存在未完成的节点安装入口')
    temporary.symlink_to(target)
    os.replace(temporary, base / 'current')


def install_node(bundle, home, run=subprocess.run):
    if not isinstance(bundle, dict) or set(bundle) != {'version', 'files', 'digest', 'policy'} or not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', bundle.get('version', '')):
        raise ValueError('节点组件包字段无效')
    files = bundle['files']
    if not isinstance(files, dict) or set(files) != {'agents/node_rpc.py', 'agents/readonly_probe.py'} or not all(isinstance(v, str) and len(v.encode()) <= 200000 for v in files.values()):
        raise ValueError('节点组件包路径或内容无效')
    encoded = json.dumps(files, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()
    if hashlib.sha256(encoded).hexdigest() != bundle['digest'] or not isinstance(bundle['policy'], dict) or not isinstance(bundle['policy'].get('node_id'), str):
        raise ValueError('节点组件身份无效')
    home = Path(home).resolve(); base = home / '.local/share/sparkmanager-node'; private_dir(base)
    releases = base / 'releases'; private_dir(releases)
    current = base / 'current'
    if current.is_symlink():
        if not current.resolve().is_relative_to(releases.resolve()): raise ValueError('原节点入口超出本应用版本目录')
    elif current.exists(): raise ValueError('原节点入口不是本应用符号链接')
    previous = current.readlink() if current.is_symlink() else None
    state = home / '.local/state/sparkmanager-node'; private_dir(state)
    policy = state / 'policy.json'
    if policy.is_symlink(): raise ValueError('策略文件不能为符号链接')
    old_policy = policy.read_text() if policy.exists() else None
    release = releases / (bundle['version'] + '-' + bundle['digest'][:16])
    expected = dict(files, **{'spark_node.py': 'from agents.node_rpc import main\nmain()\n', 'release.json': json.dumps({'version': bundle['version'], 'digest': bundle['digest']})})
    if release.exists() or release.is_symlink():
        if release.is_symlink() or any(p.is_symlink() for p in release.rglob('*')): raise ValueError('节点组件包含符号链接')
        if any(not (release / name).is_file() or (release / name).read_text() != content for name, content in expected.items()):
            raise ValueError('已有节点组件完整性不符')
    else:
        private_dir(release)
        for name, content in expected.items():
            path = release / name; private_dir(path.parent); write_private(path, content)
    try:
        write_private(policy, json.dumps(bundle['policy'], ensure_ascii=False, sort_keys=True))
        switch_current(base, release.relative_to(base))
        request = json.dumps({'version': 1, 'method': 'status', 'params': {}})
        response = run([sys.executable, '-B', str(current / 'spark_node.py')], input=request, capture_output=True, text=True, timeout=35)
        result = json.loads(response.stdout)
        if response.returncode or result.get('version') != 1 or result.get('ok') is not True or result.get('result', {}).get('node_id') != bundle['policy']['node_id'] or result['result'].get('online') is not True:
            raise ValueError('节点入口只读验证未通过')
    except Exception as exc:
        if previous is None: current.unlink(missing_ok=True)
        else: switch_current(base, previous)
        if old_policy is None: policy.unlink(missing_ok=True)
        else: write_private(policy, old_policy)
        raise RuntimeError('节点安装未通过验证，已恢复原入口和策略') from exc
    return {'node_id': bundle['policy']['node_id'], 'digest': bundle['digest'], 'version': bundle['version'], 'readonly': True}


def public_parts(public):
    if not isinstance(public, str) or '\n' in public or '\r' in public: raise ValueError('只读公钥格式无效')
    parts = public.split()
    if len(parts) not in (2, 3) or parts[0] != 'ssh-ed25519': raise ValueError('只读身份必须为 Ed25519 公钥')
    base64.b64decode(parts[1], validate=True)
    return ' '.join(parts[:2])


def authorize_reader(public, home):
    public = public_parts(public)
    home = Path(home).resolve(); ssh = home / '.ssh'; private_dir(ssh)
    keys = ssh / 'authorized_keys'
    if keys.is_symlink() or (keys.exists() and not keys.is_file()): raise ValueError('拒绝改写非普通授权文件')
    content = keys.read_text() if keys.exists() else ''
    command = shlex.join([sys.executable, '-B', str(home / '.local/share/sparkmanager-node/current/spark_node.py')])
    command = command.replace('\\', '\\\\').replace('"', '\\"')
    line = 'restrict,command="' + command + '" ' + public + ' sparkmanager-readonly'
    existing = [value for value in content.splitlines() if re.search(r'(?<!\S)' + re.escape(public) + r'(?:\s|$)', value)]
    if existing:
        if existing != [line]: raise ValueError('同一公钥已有其他授权范围，拒绝自动扩大或改写')
    else:
        write_private(keys, content + ('' if not content or content.endswith('\n') else '\n') + line + '\n')
    return {'restricted': True, 'authorized_keys': str(keys)}


def prepare_reader(home, run=subprocess.run):
    state = Path(home).resolve() / '.local/state/sparkmanager'; private_dir(state)
    ssh = state / 'ssh'; private_dir(ssh)
    key = ssh / 'readonly_ed25519'; public = key.with_suffix('.pub')
    if key.is_symlink() or public.is_symlink() or key.exists() != public.exists(): raise ValueError('只读身份文件状态不完整')
    if not key.exists():
        run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-C', 'sparkmanager-readonly', '-f', str(key)], check=True, capture_output=True, text=True, timeout=10)
    if key.stat().st_uid != os.geteuid() or key.stat().st_mode & 0o077: raise ValueError('只读私钥权限无效')
    result = run(['ssh-keygen', '-y', '-f', str(key)], check=True, capture_output=True, text=True, timeout=10)
    if public_parts(result.stdout.strip()) != public_parts(public.read_text().strip()): raise ValueError('只读公私钥不匹配')
    public.chmod(0o600)
    return {'public_key': public.read_text().strip()}


def configure_reader(fleet, host_lines, home):
    if not isinstance(fleet, dict) or set(fleet) != {'version', 'local_node', 'peers'} or fleet['version'] != 1 or not isinstance(fleet['peers'], dict):
        raise ValueError('节点连接目录格式无效')
    if not isinstance(host_lines, list) or not host_lines or not all(isinstance(line, str) and re.fullmatch(r'[A-Za-z0-9.:[\]-]+ ssh-ed25519 [A-Za-z0-9+/=]+', line) for line in host_lines):
        raise ValueError('受信主机公钥格式无效')
    state = Path(home).resolve() / '.local/state/sparkmanager'; private_dir(state)
    ssh = state / 'ssh'; private_dir(ssh)
    write_private(ssh / 'known_hosts', '\n'.join(host_lines) + '\n')
    write_private(state / 'fleet.json', json.dumps(fleet, sort_keys=True))
    return {'configured': True}


def discover(home, node_id, kind, observers, run=subprocess.run):
    if kind not in ('spark', 'dify') or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', node_id) or not isinstance(observers, dict):
        raise ValueError('发现请求字段无效')
    root = Path(home) / ('spark-mode' if kind == 'spark' else 'spark-mode-dify')
    names = ('remote_agent.py', 'resources.py', 'production_routes.py', 'power_control.py') if kind == 'spark' else ('dify_agent.py',)
    files = {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in names}
    registered = {}; parameters = {}
    for binding, observer in observers.items():
        if not isinstance(observer, dict) or set(observer) != {'container', 'probe'} or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', observer['container']):
            raise ValueError('观察容器字段无效')
        response = run(['docker', 'inspect', observer['container']], capture_output=True, text=True, check=True, timeout=10)
        item = json.loads(response.stdout)[0]
        identity = {'id': item['Id'], 'image': item['Image'], 'config_sha256': hashlib.sha256(json.dumps([item['Config'], item['HostConfig']], sort_keys=True).encode()).hexdigest()}
        registered[binding] = dict(observer, identity=identity)
        argv = item['Config'].get('Cmd') or []
        allowed = ('--gpu-memory-utilization', '--max-model-len', '--tensor-parallel-size')
        parameters[binding] = {flag: argv[i + 1] for i, flag in enumerate(argv[:-1]) if flag in allowed}
    host_key = Path('/etc/ssh/ssh_host_ed25519_key.pub').read_text().strip()
    return {'home': str(home), 'host_key': public_parts(host_key),
            'policy': {'version': 1, 'node_id': node_id, 'kind': kind, 'legacy_root': str(root), 'files': files, 'observers': registered},
            'parameters': parameters}


def main():
    raw = sys.stdin.buffer.read(4 * 1024 * 1024 + 1)
    if len(raw) > 4 * 1024 * 1024: raise ValueError('节点引导请求超限')
    request = json.loads(raw); action = request.pop('action'); home = Path.home()
    fields = {'install': {'bundle'}, 'authorize': {'public_key'}, 'reader_key': set(), 'configure': {'fleet', 'host_lines'}, 'discover': {'node_id', 'kind', 'observers'}}
    if action not in fields or set(request) != fields[action]: raise ValueError('不支持的固定引导操作')
    if action == 'install': result = install_node(request['bundle'], home)
    elif action == 'authorize': result = authorize_reader(request['public_key'], home)
    elif action == 'reader_key': result = prepare_reader(home)
    elif action == 'configure': result = configure_reader(request['fleet'], request['host_lines'], home)
    else: result = discover(home, request['node_id'], request['kind'], request['observers'])
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    try: main()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(json.dumps({'error': str(exc)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
