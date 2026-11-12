"""引导本应用节点组件及独立受限身份；安装控制组件时强制保持关闭。"""
import base64
import fcntl
import hashlib
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
from contextlib import contextmanager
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
    stream = open(temporary, 'x', opener=lambda p, flags: os.open(p, flags, 0o600))
    try:
        with stream: stream.write(text)
        os.replace(temporary, path)
    finally: temporary.unlink(missing_ok=True)


@contextmanager
def setup_lock(directory, name):
    private_dir(directory)
    path = directory / name
    if path.is_symlink(): raise ValueError('引导锁不能为符号链接')
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        if os.fstat(descriptor).st_uid != os.geteuid(): raise ValueError('引导锁身份无效')
        try: fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc: raise ValueError('同一组件已有引导任务，稍后重试') from exc
        yield
    finally: os.close(descriptor)


def check_pending(paths):
    for path in paths:
        pending = path.with_name(path.name + '.next')
        if pending.exists() or pending.is_symlink(): raise ValueError('存在未完成引导文件，请先核对')


def switch_current(base, target):
    temporary = base / 'current.next'
    if temporary.exists() or temporary.is_symlink(): raise ValueError('存在未完成的节点安装入口')
    temporary.symlink_to(target)
    os.replace(temporary, base / 'current')


def install_node(bundle, home, run=subprocess.run):
    home = Path(home).resolve()
    with setup_lock(home / '.local/share/sparkmanager-node', 'install.lock'):
        return _install_node(bundle, home, run)


def install_control(bundle, home, run=subprocess.run):
    if not isinstance(bundle, dict) or not isinstance(bundle.get('policy'), dict) or bundle['policy'].get('enabled') is not False:
        raise ValueError('控制组件只能安装关闭状态的策略')
    home = Path(home).resolve(); base = home / '.local/share/sparkmanager-control'; state = home / '.local/state/sparkmanager-control'
    with setup_lock(base, 'install.lock'), setup_lock(state, 'operation.lock'):
        policy = state / 'policy.json'
        if policy.is_symlink(): raise ValueError('控制策略不能为符号链接')
        if policy.exists():
            current = json.loads(policy.read_text())
            if current.get('enabled') is not False or any(current.get(field) != bundle['policy'].get(field) for field in ('generation', 'node_id', 'role')):
                raise ValueError('现有控制仍启用或控制身份不同，拒绝替换')
        database = state / 'actions.sqlite'
        if database.exists() or database.is_symlink():
            if database.is_symlink(): raise ValueError('节点动作数据库不能为符号链接')
            try:
                with sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True) as db:
                    if db.execute("SELECT 1 FROM node_actions WHERE status IS NOT 'succeeded' LIMIT 1").fetchone():
                        raise ValueError('节点存在中断、活动或未确认动作，拒绝更换组件')
            except sqlite3.Error as exc:
                raise ValueError('无法核对节点动作记录，拒绝更换组件') from exc
        return _install_node(bundle, home, run, control=True)


def _install_node(bundle, home, run, control=False):
    if not isinstance(bundle, dict) or set(bundle) != {'version', 'files', 'digest', 'policy'} or not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', bundle.get('version', '')):
        raise ValueError('节点组件包字段无效')
    files = bundle['files']
    allowed = {'agents/__init__.py', 'agents/control_rpc.py', 'agents/writer_guard.py', 'core/__init__.py', 'core/database.py'} if control else {'agents/node_rpc.py', 'agents/readonly_probe.py'}
    if not isinstance(files, dict) or set(files) != allowed or not all(isinstance(v, str) and len(v.encode()) <= 200000 for v in files.values()):
        raise ValueError('节点组件包路径或内容无效')
    encoded = json.dumps(files, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()
    if hashlib.sha256(encoded).hexdigest() != bundle['digest'] or not isinstance(bundle['policy'], dict) or not isinstance(bundle['policy'].get('node_id'), str):
        raise ValueError('节点组件身份无效')
    component = 'sparkmanager-control' if control else 'sparkmanager-node'
    home = Path(home).resolve(); base = home / '.local/share' / component; private_dir(base)
    releases = base / 'releases'; private_dir(releases)
    current = base / 'current'
    if current.is_symlink():
        if not current.resolve().is_relative_to(releases.resolve()): raise ValueError('原节点入口超出本应用版本目录')
    elif current.exists(): raise ValueError('原节点入口不是本应用符号链接')
    previous = current.readlink() if current.is_symlink() else None
    state = home / '.local/state' / component; private_dir(state)
    policy = state / 'policy.json'
    if policy.is_symlink(): raise ValueError('策略文件不能为符号链接')
    old_policy = policy.read_text() if policy.exists() else None
    check_pending((current, policy))
    release = releases / (bundle['version'] + '-' + bundle['digest'][:16])
    entry = 'spark_control.py' if control else 'spark_node.py'
    module = 'agents.control_rpc' if control else 'agents.node_rpc'
    expected = dict(files, **{entry: 'from ' + module + ' import main\nmain()\n', 'release.json': json.dumps({'version': bundle['version'], 'digest': bundle['digest']})})
    if release.exists() or release.is_symlink():
        if release.is_symlink() or any(p.is_symlink() for p in release.rglob('*')): raise ValueError('节点组件包含符号链接')
        if any(not (release / name).is_file() or (release / name).read_text() != content for name, content in expected.items()):
            raise ValueError('已有节点组件完整性不符')
    else:
        private_dir(release)
        for name, content in expected.items():
            path = release / name; private_dir(path.parent); write_private(path, content)
    switched = False
    try:
        write_private(policy, json.dumps(bundle['policy'], ensure_ascii=False, sort_keys=True))
        switch_current(base, release.relative_to(base))
        switched = True
        request = {'version': 1, 'method': 'capabilities' if control else 'status', 'params': {}}
        if control: request['id'] = 'node-installation-check'
        response = run([sys.executable, '-B', str(current / entry)], input=json.dumps(request), capture_output=True, text=True, timeout=35)
        result = json.loads(response.stdout)
        caps = result.get('result', {})
        if control:
            expected_caps = {'enabled': False, 'role': bundle['policy']['role'], 'generation': bundle['policy']['generation'],
                             'component_digest': bundle['digest'], 'component_version': bundle['version']}
            valid = result.get('id') == request['id'] and caps.get('enabled') is False and all(caps.get(key) == value for key, value in expected_caps.items())
        else:
            valid = caps.get('online') is True
        if response.returncode or result.get('version') != 1 or result.get('ok') is not True or caps.get('node_id') != bundle['policy']['node_id'] or not valid:
            raise ValueError('节点入口身份或关闭保护验证未通过')
    except Exception as exc:
        failures = []
        if switched:
            try:
                if previous is None: current.unlink(missing_ok=True)
                else: switch_current(base, previous)
            except (OSError, ValueError): failures.append('组件入口恢复未确认')
        try:
            if old_policy is None: policy.unlink(missing_ok=True)
            else: write_private(policy, old_policy)
        except (OSError, ValueError): failures.append('节点策略恢复未确认')
        raise RuntimeError('节点安装未通过验证；' + ('；'.join(failures) if failures else '已恢复原入口和策略')) from exc
    return dict(node_id=bundle['policy']['node_id'], digest=bundle['digest'], version=bundle['version'], **({'control_enabled': False} if control else {'readonly': True}))


def public_parts(public):
    if not isinstance(public, str) or '\n' in public or '\r' in public: raise ValueError('只读公钥格式无效')
    parts = public.split()
    if len(parts) not in (2, 3) or parts[0] != 'ssh-ed25519': raise ValueError('只读身份必须为 Ed25519 公钥')
    base64.b64decode(parts[1], validate=True)
    return ' '.join(parts[:2])


def authorize_reader(public, home): return _authorize(public, home, control=False)


def authorize_control(public, home): return _authorize(public, home, control=True)


def _authorize(public, home, control):
    public = public_parts(public)
    home = Path(home).resolve(); ssh = home / '.ssh'
    if any(path.is_symlink() for path in (ssh, *ssh.parents)): raise ValueError('SSH 目录不能经过符号链接')
    ssh.mkdir(mode=0o700, exist_ok=True)
    if ssh.stat().st_uid != os.geteuid(): raise ValueError('SSH 目录须归当前账号所有')
    previous_mode = ssh.stat().st_mode & 0o777
    ssh.chmod(0o700)
    keys = ssh / 'authorized_keys'
    if keys.is_symlink() or (keys.exists() and not keys.is_file()): raise ValueError('拒绝改写非普通授权文件')
    entry = '.local/share/sparkmanager-control/current/spark_control.py' if control else '.local/share/sparkmanager-node/current/spark_node.py'
    command = shlex.join([sys.executable, '-B', str(home / entry)])
    command = command.replace('\\', '\\\\').replace('"', '\\"')
    line = 'restrict,command="' + command + '" ' + public + (' sparkmanager-control' if control else ' sparkmanager-readonly')
    def matching(content):
        return [value for value in content.splitlines()
                if any(match.group(1) == public.split()[1] for match in re.finditer(r'(?<!\S)ssh-ed25519[ \t]+([A-Za-z0-9+/=]+)(?=\s|$)', value))]
    descriptor = os.open(keys, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        identity = os.fstat(descriptor)
        if identity.st_uid != os.geteuid() or identity.st_nlink != 1: raise ValueError('授权文件身份无效')
        os.fchmod(descriptor, 0o600)
        content = os.read(descriptor, 4 * 1024 * 1024 + 1).decode()
        if len(content.encode()) > 4 * 1024 * 1024: raise ValueError('授权文件超限')
        existing = matching(content)
        if existing and existing != [line]: raise ValueError('同一公钥已有其他授权范围，拒绝自动扩大或改写')
        if not existing:
            addition = (('' if not content or content.endswith('\n') else '\n') + line + '\n').encode()
            if os.write(descriptor, addition) != len(addition): raise OSError('只读授权未完整写入')
            os.fsync(descriptor)
        os.lseek(descriptor, 0, os.SEEK_SET)
        actual = os.read(descriptor, 4 * 1024 * 1024 + 1).decode()
        path_stat = keys.stat()
        if matching(actual) != [line] or keys.is_symlink() or (path_stat.st_dev, path_stat.st_ino) != (identity.st_dev, identity.st_ino):
            raise ValueError('授权文件发生并发替换或公钥范围未确认')
    finally: os.close(descriptor)
    return {'restricted': True, 'authorized_keys': str(keys), 'directory_mode_before': previous_mode}


def prepare_reader(home, run=subprocess.run):
    return _prepare_identity(home, 'readonly_ed25519', 'sparkmanager-readonly', run)


def prepare_control(home, run=subprocess.run):
    result = _prepare_identity(home, 'control_ed25519', 'sparkmanager-control', run)
    readonly = Path(home).resolve() / '.local/state/sparkmanager/ssh/readonly_ed25519.pub'
    if readonly.exists() and public_parts(readonly.read_text().strip()) == public_parts(result['public_key']):
        raise ValueError('控制身份不能复用只读身份')
    return result


def _prepare_identity(home, filename, label, run):
    state = Path(home).resolve() / '.local/state/sparkmanager'; private_dir(state)
    ssh = state / 'ssh'; private_dir(ssh)
    key = ssh / filename; public = key.with_suffix('.pub')
    if key.is_symlink() or public.is_symlink() or key.exists() != public.exists(): raise ValueError('只读身份文件状态不完整')
    if not key.exists():
        run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-C', label, '-f', str(key)], check=True, capture_output=True, text=True, timeout=10)
    if key.stat().st_uid != os.geteuid() or key.stat().st_mode & 0o077: raise ValueError('只读私钥权限无效')
    result = run(['ssh-keygen', '-y', '-f', str(key)], check=True, capture_output=True, text=True, timeout=10)
    if public_parts(result.stdout.strip()) != public_parts(public.read_text().strip()): raise ValueError('只读公私钥不匹配')
    public.chmod(0o600)
    return {'public_key': public.read_text().strip()}


def configure_control(control, home):
    valid_id = lambda value: isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', value)
    if not isinstance(control, dict) or set(control) != {'version', 'enabled', 'generation', 'roles'} or type(control['version']) is not int or control['version'] != 1 or control['enabled'] is not False or not valid_id(control['generation']):
        raise ValueError('控制引导配置必须明确关闭')
    roles = control['roles']
    if not isinstance(roles, dict) or set(roles) != {'head', 'worker', 'business'} or not all(valid_id(value) for value in roles.values()) or len(set(roles.values())) != 3:
        raise ValueError('控制引导角色无效')
    state = Path(home).resolve() / '.local/state/sparkmanager'
    with setup_lock(state, 'control-setup.lock'):
        fleet = json.loads((state / 'fleet.json').read_text())
        if roles['head'] != fleet['local_node'] or not set(roles.values()) <= {fleet['local_node'], *fleet['peers']}:
            raise ValueError('控制角色不在已验证的节点连接中')
        path = state / 'control.json'
        if path.is_symlink(): raise ValueError('控制连接不能为符号链接')
        if path.exists():
            previous = json.loads(path.read_text())
            if previous.get('enabled') is not False or any(previous.get(field) != control[field] for field in ('generation', 'roles')):
                raise ValueError('已有控制身份或角色映射不能被初始引导覆盖')
        write_private(path, json.dumps(control, sort_keys=True))
    return {'configured': True, 'enabled': False}


def control_preflight(home, run=subprocess.run):
    home = Path(home).resolve(); state = home / '.local/state/sparkmanager'; database = state / 'control.sqlite'; fleet_path = state / 'fleet.json'
    for path in (state, database, fleet_path):
        stat = path.stat()
        if path.is_symlink() or stat.st_uid != os.geteuid() or stat.st_mode & 0o077:
            raise ValueError('协调服务数据身份或权限无效')
    request = {'version': 1, 'id': 'control-bootstrap-check', 'method': 'system.capabilities', 'params': {}}
    response = run([sys.executable, '-B', str(home / '.local/share/sparkmanager/current/spark_rpc.py')], input=json.dumps(request), capture_output=True, text=True, timeout=20)
    if response.returncode or len(response.stdout.encode()) > 4 * 1024 * 1024: raise ValueError('协调服务未返回有效能力')
    value = json.loads(response.stdout); caps = value.get('result', {})
    if value.get('version') != 1 or value.get('id') != request['id'] or value.get('ok') is not True or caps.get('execute_modes') is not False or caps.get('worker', {}).get('alive') is not True:
        raise ValueError('协调服务执行能力未关闭或工作线程未就绪')
    try:
        with sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=1) as db:
            count = db.execute("SELECT COUNT(*) FROM tasks WHERE status NOT IN ('succeeded','failed','cancelled','rolled_back')").fetchone()[0]
    except sqlite3.Error as exc:
        raise ValueError('无法核对全部任务，拒绝安装控制组件') from exc
    if count: raise ValueError('仍有未完成或待核查任务，拒绝安装控制组件')
    fleet = json.loads(fleet_path.read_text())
    if not isinstance(fleet, dict) or set(fleet) != {'version', 'local_node', 'peers'} or type(fleet['version']) is not int or fleet['version'] != 1 or not isinstance(fleet['peers'], dict):
        raise ValueError('协调端连接目录格式无效')
    return {'execute_modes': False, 'nonterminal_tasks': count, 'worker_alive': True, 'fleet': fleet,
            'component_digest': caps.get('component_digest'), 'server_version': caps.get('server_version')}


def discover_control(home, node_id, role, generation):
    if role not in ('head', 'worker', 'business') or not isinstance(generation, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', generation):
        raise ValueError('控制发现角色或版本无效')
    found = discover(home, node_id, 'dify' if role == 'business' else 'spark', {})
    source = found['policy']; path = Path(source['legacy_root']) / 'manifest.json'
    manifest = path.read_bytes()
    if role != 'business' and json.loads(manifest).get('role') != role: raise ValueError('实际部署角色与控制角色不匹配')
    return {'node_id': node_id, 'policy': {'version': 1, 'node_id': node_id, 'role': role, 'legacy_root': source['legacy_root'], 'files': source['files'],
                                         'manifest_sha256': hashlib.sha256(manifest).hexdigest(), 'generation': generation, 'enabled': False}}


def configure_reader(fleet, host_lines, home):
    identifier = lambda value: isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', value)
    if not isinstance(fleet, dict) or set(fleet) != {'version', 'local_node', 'peers'} or type(fleet['version']) is not int or fleet['version'] != 1 or not identifier(fleet['local_node']) or not isinstance(fleet['peers'], dict) or len(fleet['peers']) > 31 or fleet['local_node'] in fleet['peers']:
        raise ValueError('节点连接目录格式无效')
    endpoints = set(); hosts = set()
    for node, peer in fleet['peers'].items():
        if not identifier(node) or not isinstance(peer, dict) or set(peer) != {'host', 'user', 'port'}:
            raise ValueError('节点连接字段无效')
        if not isinstance(peer['host'], str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.:-]{0,252}', peer['host']) or not isinstance(peer['user'], str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_-]{0,63}', peer['user']) or type(peer['port']) is not int or not 1 <= peer['port'] <= 65535:
            raise ValueError('节点主机、用户或端口无效')
        endpoint = (peer['host'], peer['port'], peer['user'])
        if endpoint in endpoints: raise ValueError('同一节点连接不能重复登记')
        endpoints.add(endpoint); hosts.add(peer['host'] if peer['port'] == 22 else '[' + peer['host'] + ']:' + str(peer['port']))
    if not isinstance(host_lines, list): raise ValueError('受信主机公钥格式无效')
    trusted = {}
    for line in host_lines:
        if not isinstance(line, str) or len(line.split()) != 3: raise ValueError('受信主机公钥格式无效')
        host, public = line.split(' ', 1); public_parts(public)
        if host in trusted and trusted[host] != public: raise ValueError('同一主机公钥不一致')
        trusted[host] = public
    if set(trusted) != hosts: raise ValueError('主机公钥与节点连接不匹配')
    state = Path(home).resolve() / '.local/state/sparkmanager'; private_dir(state)
    ssh = state / 'ssh'; private_dir(ssh)
    with setup_lock(state, 'reader-setup.lock'):
        paths = (ssh / 'known_hosts', state / 'fleet.json'); check_pending(paths)
        if any(path.is_symlink() for path in paths): raise ValueError('连接配置不能为符号链接')
        before = {path: path.read_text() if path.exists() else None for path in paths}
        try:
            write_private(paths[0], '\n'.join(host_lines) + ('\n' if host_lines else ''))
            write_private(paths[1], json.dumps(fleet, sort_keys=True))
        except (OSError, ValueError) as exc:
            failures = []
            for path, content in before.items():
                try:
                    if content is None: path.unlink(missing_ok=True)
                    else: write_private(path, content)
                except (OSError, ValueError): failures.append(path.name)
            if failures: raise RuntimeError('连接配置恢复未确认：' + '、'.join(failures)) from exc
            raise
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
    fields = {'install': {'bundle'}, 'authorize': {'public_key'}, 'reader_key': set(), 'configure': {'fleet', 'host_lines'}, 'discover': {'node_id', 'kind', 'observers'},
              'install_control': {'bundle'}, 'authorize_control': {'public_key'}, 'control_key': set(), 'configure_control': {'control'}, 'discover_control': {'node_id', 'role', 'generation'}, 'control_preflight': set()}
    if action not in fields or set(request) != fields[action]: raise ValueError('不支持的固定引导操作')
    if action == 'install': result = install_node(request['bundle'], home)
    elif action == 'authorize': result = authorize_reader(request['public_key'], home)
    elif action == 'reader_key': result = prepare_reader(home)
    elif action == 'configure': result = configure_reader(request['fleet'], request['host_lines'], home)
    elif action == 'install_control': result = install_control(request['bundle'], home)
    elif action == 'authorize_control': result = authorize_control(request['public_key'], home)
    elif action == 'control_key': result = prepare_control(home)
    elif action == 'configure_control': result = configure_control(request['control'], home)
    elif action == 'control_preflight': result = control_preflight(home)
    elif action == 'discover_control': result = discover_control(home, request['node_id'], request['role'], request['generation'])
    else: result = discover(home, request['node_id'], request['kind'], request['observers'])
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    try: main()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(json.dumps({'error': str(exc)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
