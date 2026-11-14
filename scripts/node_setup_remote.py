"""引导本应用节点组件及独立受限身份；安装控制组件时强制保持关闭。"""
import base64
import fcntl
import hashlib
import importlib.util
import json
import os
import re
import shlex
import sqlite3
import stat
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
        proposed = bundle.get('policy') if isinstance(bundle, dict) else None
        with prepared_reader_policy(home, proposed.get('node_id') if isinstance(proposed, dict) else None) as preserved:
            if preserved is not None and proposed != json.loads(preserved): raise ValueError('只读升级不能覆盖已准备保护的策略和原实现摘要')
            return _install_node(bundle, home, run, preserved_policy=preserved)


@contextmanager
def prepared_reader_policy(home, node_id):
    """只读组件升级保留takeover基线；不因重新发现而纳入外部漂移。"""
    state = Path(home) / '.local/state/sparkmanager-control'; writer = state / 'writer.json'; takeover = state / 'takeover.json'
    indicators = (writer, takeover, state / 'takeover.json.next')
    if not any(path.exists() or path.is_symlink() for path in indicators):
        yield None; return
    with setup_lock(state, 'operation.lock'), setup_lock(state, 'writer.lock'):
        if not writer.exists() and not writer.is_symlink():
            path = takeover if takeover.exists() or takeover.is_symlink() else state / 'takeover.json.next'
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077: raise ValueError('保护记录身份无效')
            value = json.loads(path.read_text())
            if value.get('phase') != 'restored' or value.get('node_id') != node_id: raise ValueError('控制权准备未结束，不能升级只读组件')
            check_pending((takeover,)); yield None; return
        control_path = state / 'policy.json'; info = control_path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077: raise ValueError('控制策略身份无效')
        control = json.loads(control_path.read_text())
        state, control, paths = writer_context(Path(home), node_id, control.get('generation'))
        value = load_takeover(state, control, paths); check_pending((takeover, *paths.values()))
        if value['phase'] != 'prepared' or writer_snapshot(paths) != value['after']: raise ValueError('保护基线有变化，不能重写只读策略')
        yield value['after']['readonly_policy']


def control_files(version):
    if not isinstance(version, str) or not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', version): raise ValueError('控制组件版本无效')
    names = ('agents/__init__.py', 'agents/control_rpc.py', 'agents/writer_guard.py', 'core/__init__.py', 'core/database.py')
    if tuple(map(int, version.split('.'))) >= (0, 6, 0):
        names += ('agents/runtime_control.py', 'agents/runtime_sandbox.py', 'agents/model_runtime.py', 'agents/model_inventory.py')
    if tuple(map(int, version.split('.'))) >= (0, 7, 0):
        names += ('agents/model_control.py', 'agents/model_sandbox.py', 'agents/model_inference.py', 'agents/weight_files.py',
                  'core/model_validation.py', 'core/model_sources.py', 'core/modes.py', 'core/runtime_requirements.py')
    if tuple(map(int,version.split('.'))) >= (0,9,0):
        names+=('agents/download_control.py','agents/download_network.py','agents/download_worker.py','agents/download_staging.py','agents/storage_inventory.py','core/downloads.py')
    if tuple(map(int,version.split('.'))) >= (0,10,0):names+=('agents/power_control.py',)
    if tuple(map(int,version.split('.'))) >= (0,11,0):names+=('agents/maintenance_control.py',)
    if tuple(map(int,version.split('.'))) >= (0,13,0):names+=('agents/ingress_control.py','core/ingress_gates.py')
    if tuple(map(int,version.split('.'))) >= (0,14,0):names+=('core/ingress_legacy.py','agents/ingress_migration.py')
    if tuple(map(int,version.split('.'))) >= (0,16,0):names+=('agents/maintenance_recovery.py',)
    return names


def check_runtime_idle(state):
    folder = state/'runtime'; path = folder/'runtime.sqlite'
    if not folder.exists() and not folder.is_symlink(): return
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077: raise ValueError('隔离动作目录身份无效')
    if not path.exists() and not path.is_symlink(): return
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1: raise ValueError('隔离动作主记录身份无效')
    try:
        with sqlite3.connect(path.as_uri()+'?mode=ro', uri=True) as db:
            for row in db.execute('SELECT result FROM runtime_probes'):
                value = json.loads(row[0]) if row[0] else None
                if not isinstance(value, dict) or value.get('status') not in ('succeeded', 'failed') or value.get('cleanup_confirmed') is not True:
                    raise ValueError('隔离动作或清理尚未确认，拒绝升级或变更控制权')
    except (sqlite3.Error, json.JSONDecodeError, TypeError) as error: raise ValueError('无法核对隔离动作主记录，拒绝变更') from error


def installed_control_files(base):
    meta = json.loads((base/'release.json').read_text())
    return {name: (base/name).read_text() for name in control_files(meta.get('version'))}


def install_control(bundle, home, run=subprocess.run):
    if not isinstance(bundle, dict) or not isinstance(bundle.get('policy'), dict) or bundle['policy'].get('enabled') is not False:
        raise ValueError('控制组件只能安装关闭状态的策略')
    if 'downloads' in bundle['policy'] and bundle['policy']['downloads'].get('enabled') is not False:raise ValueError('下载能力必须独立保持关闭')
    if 'power' in bundle['policy'] and (not isinstance(bundle['policy']['power'],dict) or bundle['policy']['power'].get('enabled') is not False):raise ValueError('电源能力必须独立保持关闭')
    home = Path(home).resolve(); base = home / '.local/share/sparkmanager-control'; state = home / '.local/state/sparkmanager-control'
    with setup_lock(base, 'install.lock'), setup_lock(state, 'operation.lock'):
        check_runtime_idle(state)
        policy = state / 'policy.json'
        if policy.is_symlink(): raise ValueError('控制策略不能为符号链接')
        if policy.exists():
            current = json.loads(policy.read_text())
            if current.get('power',{}).get('enabled',False) is not False:raise ValueError('现有电源能力仍启用，拒绝替换')
            if current.get('enabled') is not False or any(current.get(field) != bundle['policy'].get(field) for field in ('generation', 'node_id', 'role')):
                raise ValueError('现有控制仍启用或控制身份不同，拒绝替换')
        writer = state / 'writer.json'; takeover = state / 'takeover.json'
        if writer.exists() or writer.is_symlink(): raise ValueError('仍有控制权保护，请先按记录撤销，再更换组件')
        check_pending((takeover,))
        if takeover.exists() or takeover.is_symlink():
            info = takeover.lstat()
            if takeover.is_symlink() or info.st_uid != os.geteuid() or info.st_mode & 0o077 or json.loads(takeover.read_text()).get('phase') != 'restored':
                raise ValueError('仍有未恢复的控制权准备记录，拒绝更换组件')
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


def _install_node(bundle, home, run, control=False, preserved_policy=None):
    if not isinstance(bundle, dict) or set(bundle) != {'version', 'files', 'digest', 'policy'} or not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', bundle.get('version', '')):
        raise ValueError('节点组件包字段无效')
    files = bundle['files']
    allowed = set(control_files(bundle['version'])) if control else {'agents/node_rpc.py', 'agents/readonly_probe.py'}
    if not control and tuple(map(int, bundle['version'].split('.'))) >= (0, 4, 0): allowed.add('agents/model_inventory.py')
    if not control and tuple(map(int, bundle['version'].split('.'))) >= (0, 7, 0): allowed.add('agents/weight_files.py')
    if not control and tuple(map(int, bundle['version'].split('.'))) >= (0, 8, 0): allowed.add('agents/model_runtime.py')
    if not control and tuple(map(int, bundle['version'].split('.'))) >= (0, 10, 0): allowed.add('agents/storage_inventory.py')
    if not control and tuple(map(int, bundle['version'].split('.'))) >= (0, 11, 0): allowed.update(('agents/system_inventory.py','core/__init__.py','core/system_versions.py'))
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
        write_private(policy, preserved_policy if preserved_policy is not None else json.dumps(bundle['policy'], ensure_ascii=False, sort_keys=True))
        switch_current(base, release.relative_to(base))
        switched = True
        request = {'version': 1, 'method': 'capabilities' if control else 'status', 'params': {}}
        if control: request['id'] = 'node-installation-check'
        response = run([sys.executable, '-B', str(current / entry)], input=json.dumps(request), capture_output=True, text=True, timeout=35)
        result = json.loads(response.stdout)
        caps = result.get('result', {})
        if control:
            ingress_valid=True
            expected_caps = {'enabled': False, 'role': bundle['policy']['role'], 'generation': bundle['policy']['generation'],
                             'component_digest': bundle['digest'], 'component_version': bundle['version']}
            if tuple(map(int, bundle['version'].split('.'))) >= (0, 6, 0):
                expected_caps.update(runtime_probes=False, runtime_probe_protocol=1 if bundle['policy']['role'] in ('head', 'worker') else None)
            if tuple(map(int, bundle['version'].split('.'))) >= (0, 7, 0):
                worker = bundle['policy']['role'] == 'worker'
                expected_caps.update(model_probes=False, model_probe_protocol=1 if worker else None, model_validation_bindings=['qwen'] if worker else [])
            if tuple(map(int,bundle['version'].split('.'))) >= (0,9,0):
                expected_caps.update(downloads=False,download_protocol=1 if bundle['policy']['role'] in ('head','worker') else None,download_roots=sorted(bundle['policy'].get('downloads',{}).get('roots',{})))
            if tuple(map(int,bundle['version'].split('.'))) >= (0,10,0):
                expected_caps.update(power_maintenance=False,power_protocol=1 if bundle['policy']['role'] in ('head','worker') else None)
            if tuple(map(int,bundle['version'].split('.'))) >= (0,11,0):
                expected_caps.update(maintenance_preparation=False,maintenance_protocol=1 if bundle['policy']['role'] in ('head','worker') else None)
            if tuple(map(int,bundle['version'].split('.'))) >= (0,12,0):
                expected_caps.update(power_completion=False,power_completion_protocol=1 if bundle['policy']['role'] in ('head','worker') else None)
            if tuple(map(int,bundle['version'].split('.'))) >= (0,15,0):
                spark=bundle['policy']['role'] in ('head','worker')
                fence=caps.get('power_completion_cancel_fence')
                if not (type(fence) is int and fence==1 if spark else fence is None):raise ValueError('节点收尾互斥协议能力未通过')
            if tuple(map(int,bundle['version'].split('.'))) >= (0,16,0):
                recovery=caps.get('maintenance_recovery_interlock_protocol')
                if type(recovery) is not int or recovery!=1 or caps.get('maintenance_recovery_interlocks') is not False:raise ValueError('节点恢复联锁协议能力未通过')
            if tuple(map(int,bundle['version'].split('.'))) >= (0,13,0):
                head=bundle['policy']['role']=='head'
                expected_caps.update(ingress_migration=False,ingress_precheck=head,ingress_precheck_protocol=1 if head else None)
                ingress_valid=caps.get('ingress_migration') is False and caps.get('ingress_precheck') is head and (type(caps.get('ingress_precheck_protocol')) is int and caps['ingress_precheck_protocol']==1 if head else caps.get('ingress_precheck_protocol') is None)
            valid = result.get('id') == request['id'] and caps.get('enabled') is False and ingress_valid and all(caps.get(key) == value for key, value in expected_caps.items())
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


def closed_control(control):
    valid_id = lambda value: isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', value)
    if not isinstance(control, dict) or not {'version', 'enabled', 'generation', 'roles'} <= set(control) or set(control) - {'version', 'enabled', 'generation', 'roles', 'runtime_probes','model_probes','downloads','power_maintenance','ingress_migration','completion_recovery'} or type(control['version']) is not int or control['version'] != 1 or control['enabled'] is not False or any(control.get(field,False) is not False for field in ('runtime_probes','model_probes','downloads','power_maintenance','ingress_migration','completion_recovery')) or not valid_id(control['generation']):
        raise ValueError('控制引导配置必须明确关闭')
    roles = control['roles']
    if not isinstance(roles, dict) or set(roles) != {'head', 'worker', 'business'} or not all(valid_id(value) for value in roles.values()) or len(set(roles.values())) != 3:
        raise ValueError('控制引导角色无效')
    return dict(control, runtime_probes=False, model_probes=False,downloads=False,power_maintenance=False,ingress_migration=False,completion_recovery=False)


def configure_control(control, home):
    normalized = closed_control(control); roles = control['roles']
    state = Path(home).resolve() / '.local/state/sparkmanager'
    with setup_lock(state, 'control-setup.lock'):
        fleet = json.loads((state / 'fleet.json').read_text())
        if roles['head'] != fleet['local_node'] or not set(roles.values()) <= {fleet['local_node'], *fleet['peers']}:
            raise ValueError('控制角色不在已验证的节点连接中')
        path = state / 'control.json'
        if path.is_symlink(): raise ValueError('控制连接不能为符号链接')
        if path.exists():
            previous = json.loads(path.read_text())
            if closed_control(previous) != normalized:
                raise ValueError('已有控制身份或角色映射不能被初始引导覆盖')
        write_private(path, json.dumps(control, sort_keys=True))
    return {'configured': True, 'enabled': False}


def control_preflight(home, run=subprocess.run):
    home = Path(home).resolve(); state = home / '.local/state/sparkmanager'; database = state / 'control.sqlite'; fleet_path = state / 'fleet.json'
    for path in (state, database, fleet_path):
        stat = path.stat()
        if path.is_symlink() or stat.st_uid != os.geteuid() or stat.st_mode & 0o077:
            raise ValueError('协调服务数据身份或权限无效')
    control_path = state / 'control.json'
    if control_path.is_symlink(): raise ValueError('控制连接不能为符号链接')
    if control_path.exists(): closed_control(json.loads(control_path.read_text()))
    request = {'version': 1, 'id': 'control-bootstrap-check', 'method': 'system.capabilities', 'params': {}}
    response = run([sys.executable, '-B', str(home / '.local/share/sparkmanager/current/spark_rpc.py')], input=json.dumps(request), capture_output=True, text=True, timeout=20)
    if response.returncode or len(response.stdout.encode()) > 4 * 1024 * 1024: raise ValueError('协调服务未返回有效能力')
    value = json.loads(response.stdout); caps = value.get('result', {})
    if value.get('version') != 1 or value.get('id') != request['id'] or value.get('ok') is not True or caps.get('execute_modes') is not False or caps.get('verify_recipe_runtime', False) is not False or caps.get('verify_recipe_model',False) is not False or caps.get('download_models',False) is not False or caps.get('maintenance_transport_enabled',False) is not False or caps.get('ingress_migration',False) is not False or caps.get('worker', {}).get('alive') is not True:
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
    return {'execute_modes': False, 'verify_recipe_runtime': False, 'download_models':False,'power_maintenance':False,'ingress_migration':False, 'nonterminal_tasks': count, 'worker_alive': True, 'fleet': fleet,
            'component_digest': caps.get('component_digest'), 'server_version': caps.get('server_version')}


def discover_control(home, node_id, role, generation):
    if role not in ('head', 'worker', 'business') or not isinstance(generation, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', generation):
        raise ValueError('控制发现角色或版本无效')
    found = discover(home, node_id, 'dify' if role == 'business' else 'spark', {}, preserve_observers=True)
    source = found['policy']; path = Path(source['legacy_root']) / 'manifest.json'
    manifest = path.read_bytes()
    if role != 'business' and json.loads(manifest).get('role') != role: raise ValueError('实际部署角色与控制角色不匹配')
    return {'node_id': node_id, 'policy': {'version': 1, 'node_id': node_id, 'role': role, 'legacy_root': source['legacy_root'], 'files': source['files'],
                                         'manifest_sha256': hashlib.sha256(manifest).hexdigest(), 'generation': generation, 'enabled': False}}


def ownership_preflight(home, control, run=subprocess.run):
    state = Path(home).resolve() / '.local/state/sparkmanager'
    with setup_lock(state, 'control-setup.lock'):
        path = state / 'control.json'; info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1 or info.st_size > 16384:
            raise ValueError('协调控制配置必须为私有普通文件')
        check_pending((path,))
        actual = json.loads(path.read_text())
        if closed_control(actual) != closed_control(control):
            raise ValueError('协调控制配置必须明确关闭且匹配本次交接身份')
        return dict(control_preflight(home, run), control=actual)


def writer_context(home, node_id, generation, *, allow_enabled=False):
    state = home / '.local/state/sparkmanager-control'; path = state / 'policy.json'
    if any(os.path.lexists(state/name) for name in ('ingress-migration.active.json','ingress-migration.active.json.spark-ingress-next','ingress-migration.plan.json.spark-ingress-next','ingress-migration.command.json.spark-ingress-next')):raise ValueError('入口迁移未确认，不能变更控制权保护')
    info = path.stat()
    if path.is_symlink() or info.st_uid != os.geteuid() or info.st_mode & 0o077: raise ValueError('控制策略身份或权限无效')
    policy = json.loads(path.read_text())
    if 'downloads' in policy and (not isinstance(policy['downloads'],dict) or policy['downloads'].get('enabled') is not False):raise ValueError('保护交接前必须独立关闭下载能力')
    if 'power' in policy and (not isinstance(policy['power'],dict) or policy['power'].get('enabled') is not False):raise ValueError('保护交接前必须独立关闭电源能力')
    if policy.get('node_id') != node_id or policy.get('generation') != generation or type(policy.get('enabled')) is not bool or (not allow_enabled and policy['enabled'] is not False) or policy.get('role') not in ('head', 'worker', 'business'):
        raise ValueError('保护准备只能针对当前关闭的控制策略')
    business = policy['role'] == 'business'; root = home / ('spark-mode-dify' if business else 'spark-mode')
    if root.is_symlink() or policy.get('legacy_root') != str(root) or root.stat().st_uid != os.geteuid():
        raise ValueError('既有固定入口目录不匹配')
    database = state / 'actions.sqlite'
    check_runtime_idle(state)
    if database.exists() or database.is_symlink():
        if database.is_symlink(): raise ValueError('节点动作数据库不能为符号链接')
        try:
            with sqlite3.connect(database.as_uri() + '?mode=ro', uri=True) as db:
                if db.execute("SELECT 1 FROM node_actions WHERE status IS NOT 'succeeded' LIMIT 1").fetchone(): raise ValueError('存在未确认节点动作，拒绝准备或撤销保护')
        except sqlite3.Error as exc: raise ValueError('无法核对节点动作，拒绝变更保护') from exc
    paths = {'writer': state / 'writer.json', 'implementation': root / ('spark_legacy_dify.py' if business else 'spark_legacy_remote.py'),
             'entry': root / ('dify_agent.py' if business else 'remote_agent.py'), 'manifest': root / 'manifest.json',
             'readonly_policy': home / '.local/state/sparkmanager-node/policy.json', 'control_policy': path}
    return state, policy, paths


def writer_snapshot(paths):
    result = {}
    for name, path in paths.items():
        if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_uid != os.geteuid())):
            raise ValueError('保护文件不能为符号链接或其他账号所有')
        result[name] = path.read_text() if path.exists() else None
    return result


def write_writer_snapshot(paths, snapshot, modes, reverse=False, gids=None):
    for name in reversed(list(paths)) if reverse else paths:
        path = paths[name]; content = snapshot[name]
        if content is None: path.unlink(missing_ok=True)
        elif gids is not None and name in gids:write_durable_private(path,content,mode=modes.get(name,0o600),gid=gids[name])
        else:
            write_private(path, content); path.chmod(modes.get(name, 0o600))


def load_takeover(state, policy, paths):
    path = state / 'takeover.json'
    if not path.exists() and not path.is_symlink(): path = state / 'takeover.json.next'
    info = path.lstat()
    if path.is_symlink() or info.st_uid != os.geteuid() or info.st_mode & 0o077: raise ValueError('保护恢复记录必须私有')
    record = json.loads(path.read_text())
    if record.get('version') != 1 or any(record.get(key) != policy[key] for key in ('node_id', 'generation', 'role')) or record.get('phase') not in ('preparing', 'prepared', 'restored', 'needs_attention'):
        raise ValueError('保护恢复记录身份或阶段不匹配')
    for field in ('before', 'after'):
        value = record.get(field)
        if not isinstance(value, dict) or set(value) != set(paths) or not all(item is None or isinstance(item, str) for item in value.values()): raise ValueError('保护恢复快照无效')
    modes = record.get('modes')
    if not isinstance(modes, dict) or not set(modes) <= set(paths) or not all(type(value) is int and 0 <= value <= 0o777 for value in modes.values()): raise ValueError('保护恢复权限无效')
    if 'gids' in record and (not isinstance(record['gids'],dict) or not set(record['gids'])<=set(paths) or any(type(gid) is not int or not 0<=gid<=2**31-1 for gid in record['gids'].values()) or type(record.get('owner_uid')) is not int or record['owner_uid']!=os.geteuid()):raise ValueError('保护恢复的原账号或组归属无效')
    return record


def clear_known_writer_pending(state, paths, record):
    pending = []
    for name, path in dict(paths, transaction=state / 'takeover.json').items():
        temporary = path.with_name(path.name + '.next')
        if not temporary.exists() and not temporary.is_symlink(): continue
        info = temporary.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1:
            raise ValueError('待恢复暂存文件身份无效')
        content = temporary.read_text()
        if name == 'transaction':
            candidate = json.loads(content)
            valid = isinstance(candidate, dict) and candidate.get('phase') in ('preparing', 'prepared', 'restored', 'needs_attention') and dict(candidate, phase=record['phase']) == record
        else:
            valid = content in (record['before'][name], record['after'][name])
        if not valid: raise ValueError('暂存内容不属于本次保护准备，拒绝清理')
        pending.append(temporary)
    for path in pending: path.unlink()


def restore_writer_record(state, paths, record):
    actual = writer_snapshot(paths)
    if any(actual[name] not in (record['before'][name], record['after'][name]) for name in paths):
        raise ValueError('保护文件或控制权有外部变化，拒绝覆盖恢复')
    clear_known_writer_pending(state, paths, record)
    write_writer_snapshot(paths, record['before'], record['modes'], reverse=True,gids=record.get('gids'))
    if writer_snapshot(paths) != record['before']: raise RuntimeError('保护文件恢复未确认')
    record['phase'] = 'restored'; write_private(state / 'takeover.json', json.dumps(record, ensure_ascii=False, sort_keys=True))


def control_caps(home, node_id, generation, digest, run, *, enabled=False):
    request = {'version': 1, 'id': 'writer-prepare-check', 'method': 'capabilities', 'params': {}}
    response = run([sys.executable, '-B', str(home / '.local/share/sparkmanager-control/current/spark_control.py')], input=json.dumps(request), capture_output=True, text=True, timeout=20)
    if response.returncode or len(response.stdout.encode()) > 4 * 1024 * 1024: raise ValueError('保护准备的控制入口未返回能力')
    value = json.loads(response.stdout); caps = value.get('result', {})
    if value.get('version') != 1 or value.get('id') != request['id'] or value.get('ok') is not True or caps.get('node_id') != node_id or caps.get('generation') != generation or caps.get('enabled') is not enabled or caps.get('component_digest') != digest or caps.get('component_version') not in ('0.5.0', '0.6.0', '0.7.0', '0.8.0','0.9.0','0.10.0','0.10.1','0.10.2','0.10.3','0.11.0','0.12.0','0.13.0','0.14.0','0.15.0','0.16.0'):
        raise ValueError('保护准备的节点、版本或关闭状态未通过')
    return caps


def active_legacy_writers(entry):
    """包装入口已经替换且写锁仍持有时，核对替换前已经启动的旧CLI。"""
    arguments = []
    if Path('/proc').is_dir():
        for path in Path('/proc').glob('[0-9]*/cmdline'):
            try:
                if int(path.parent.name) == os.getpid() or path.parent.stat().st_uid != os.geteuid(): continue
                arguments.append([value.decode(errors='replace') for value in path.read_bytes().split(b'\0') if value])
            except FileNotFoundError: continue
            except OSError as exc: raise ValueError('无法确认同账号旧进程状态') from exc
    else:
        result = subprocess.run(['ps', '-axo', 'pid=,uid=,command='], capture_output=True, text=True, timeout=5)
        if result.returncode: raise ValueError('无法核对旧固定入口进程')
        for line in result.stdout.splitlines():
            fields = line.split(None, 2)
            if len(fields) != 3 or not fields[0].isdigit() or not fields[1].isdigit(): continue
            if int(fields[0]) == os.getpid() or int(fields[1]) != os.geteuid() or entry.name not in fields[2]: continue
            try: arguments.append(shlex.split(fields[2]))
            except ValueError as exc: raise ValueError('无法确认旧固定入口进程参数') from exc
    for argv in arguments:
        # 同名相对路径也保守视为旧入口；不能把无法确认的旧进程当作不存在。
        candidates = [index for index, value in enumerate(argv) if Path(value).name == entry.name]
        if not candidates: continue
        index = candidates[0]
        if index + 1 >= len(argv) or argv[index + 1] not in ('status', 'state', 'power-check'): return True
    return False


def prepare_writer(home, node_id, generation, component_digest, run=subprocess.run):
    """调用方须暂停旧入口提交并持有Mac切换锁；此处保持控制关闭及legacy归属。"""
    home = Path(home).resolve(); state = home / '.local/state/sparkmanager-control'
    with setup_lock(home / '.local/share/sparkmanager-node', 'install.lock'), setup_lock(state, 'operation.lock'), setup_lock(state, 'writer.lock'):
        state, policy, paths = writer_context(home, node_id, generation)
        before = writer_snapshot(paths); check_pending([state / 'takeover.json', *paths.values()])
        caps = control_caps(home, node_id, generation, component_digest, run)
        record_path = state / 'takeover.json'
        if record_path.exists():
            record = load_takeover(state, policy, paths)
            if record['phase'] == 'prepared' and before == record['after'] and caps.get('writer', {}).get('prepared') is True and caps['writer'].get('owner') == 'legacy':
                return {'node_id': node_id, 'prepared': True, 'owner': 'legacy', 'generation': generation}
            if record['phase'] != 'restored' or before != record['before']: raise ValueError('存在待核对的保护准备记录，请先撤销或恢复')
        if before['writer'] is not None or before['implementation'] is not None: raise ValueError('已有其他控制权记录或原实现备份，拒绝覆盖')
        reader = json.loads(before['readonly_policy'])
        if reader.get('node_id') != node_id or reader.get('legacy_root') != policy['legacy_root'] or reader.get('files') != policy['files']:
            raise ValueError('只读与控制策略尚未绑定同一既有源码')
        base = home / '.local/share/sparkmanager-control/current'
        files = installed_control_files(base)
        if hashlib.sha256(json.dumps(files, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest() != component_digest: raise ValueError('控制组件源码摘要不匹配')
        helper = base / 'agents/writer_guard.py'; spec = importlib.util.spec_from_file_location('spark_writer_guard_setup', helper)
        guard = importlib.util.module_from_spec(spec); spec.loader.exec_module(guard)
        original_hash = hashlib.sha256(before['entry'].encode()).hexdigest()
        if policy['files'].get(paths['entry'].name) != original_hash or policy['manifest_sha256'] != hashlib.sha256(before['manifest'].encode()).hexdigest(): raise ValueError('既有入口或部署清单在检查后变化')
        after = dict(before, implementation=before['entry'], entry=guard.render_wrapper(policy['role'], node_id, original_hash, hashlib.sha256(files['agents/writer_guard.py'].encode()).hexdigest()),
                     writer=json.dumps({'version': 1, 'node_id': node_id, 'generation': generation, 'owner': 'legacy'}, sort_keys=True))
        updated = dict(policy['files'], **{paths['entry'].name: hashlib.sha256(after['entry'].encode()).hexdigest(), paths['implementation'].name: original_hash})
        manifest = json.loads(before['manifest']); manifest.setdefault('files', {}).update({str(paths[name]): updated[paths[name].name] for name in ('entry', 'implementation')})
        after['manifest'] = json.dumps(manifest, ensure_ascii=False, sort_keys=True)
        after['readonly_policy'] = json.dumps(dict(reader, files=updated), ensure_ascii=False, sort_keys=True)
        after['control_policy'] = json.dumps(dict(policy, files=updated, manifest_sha256=hashlib.sha256(after['manifest'].encode()).hexdigest()), ensure_ascii=False, sort_keys=True)
        record = {'version': 1, 'node_id': node_id, 'generation': generation, 'role': policy['role'], 'phase': 'preparing', 'before': before, 'after': after,
                  'modes': {name: path.stat().st_mode & 0o777 for name, path in paths.items() if path.exists()}}
        write_private(record_path, json.dumps(record, ensure_ascii=False, sort_keys=True))
        try:
            write_writer_snapshot(paths, after, record['modes'])
            if active_legacy_writers(paths['entry']): raise ValueError('替换前启动的旧写进程仍活动，拒绝完成保护准备')
            verified = control_caps(home, node_id, generation, component_digest, run)
            if verified.get('writer') != {'prepared': True, 'owner': 'legacy', 'generation': generation}: raise ValueError('保护准备后控制权未保持旧入口')
            record['phase'] = 'prepared'; write_private(record_path, json.dumps(record, ensure_ascii=False, sort_keys=True))
        except Exception as exc:
            try: restore_writer_record(state, paths, record)
            except Exception as restore:
                raise RuntimeError('保护准备失败，文件恢复未确认，请核对takeover.json') from restore
            raise RuntimeError('保护准备未通过，已恢复原入口和策略') from exc
    return {'node_id': node_id, 'prepared': True, 'owner': 'legacy', 'generation': generation}


def restore_writer(home, node_id, generation):
    home = Path(home).resolve(); state = home / '.local/state/sparkmanager-control'
    with setup_lock(home / '.local/share/sparkmanager-node', 'install.lock'), setup_lock(state, 'operation.lock'), setup_lock(state, 'writer.lock'):
        state, policy, paths = writer_context(home, node_id, generation)
        record = load_takeover(state, policy, paths)
        restore_writer_record(state, paths, record)
    return {'node_id': node_id, 'restored': True, 'generation': generation}


def write_durable_private(path, text, *, mode=0o600, gid=None):
    """交接文件逐个落盘，保证写入归属与启用开关的顺序。"""
    if path.is_symlink() or (path.exists() and not path.is_file()): raise ValueError('交接文件不是普通文件')
    temporary = path.with_name(path.name + '.next')
    with open(temporary, 'x', opener=lambda p, flags: os.open(p, flags, 0o600)) as stream:
        stream.write(text); stream.flush()
        if gid is not None:os.fchown(stream.fileno(),-1,gid)
        os.fsync(stream.fileno())
        # 暂存始终私有；重命名后沿同一FD恢复原权限，重入仍可核对已知原快照。
        os.replace(temporary, path)
        os.fchmod(stream.fileno(),mode);os.fsync(stream.fileno())
    descriptor = os.open(path.parent, os.O_RDONLY)
    try: os.fsync(descriptor)
    finally: os.close(descriptor)


def transition_writer(home, node_id, generation, component_digest, expected_owner, owner, run=subprocess.run, *, check_only=False):
    """固定管理操作；调用方须先关闭协调执行并持有旧Mac切换锁。"""
    if (expected_owner, owner) not in (('legacy', 'handoff'), ('manager', 'handoff'), ('handoff', 'manager'), ('handoff', 'legacy')):
        raise ValueError('控制权必须经过双方禁止写入的交接状态')
    home = Path(home).resolve(); state = home / '.local/state/sparkmanager-control'
    with setup_lock(state, 'operation.lock'), setup_lock(state, 'writer.lock'):
        state, policy, paths = writer_context(home, node_id, generation, allow_enabled=True)
        record = load_takeover(state, policy, paths)
        if record['phase'] != 'prepared': raise ValueError('控制权保护尚未准备完成')
        base_policy = json.loads(record['after']['control_policy']); base_owner = json.loads(record['after']['writer'])
        if base_policy.get('enabled') is not False or base_owner != {'version': 1, 'node_id': node_id, 'generation': generation, 'owner': 'legacy'}:
            raise ValueError('保护准备基线不匹配')

        def snapshot(value):
            return dict(record['after'], writer=json.dumps(dict(base_owner, owner=value), sort_keys=True),
                        control_policy=json.dumps(dict(base_policy, enabled=value == 'manager'), ensure_ascii=False, sort_keys=True))

        before, after = snapshot(expected_owner), snapshot(owner)
        # 每次最多改变两个文件；中断后只接受这条固定转换已知的中间状态。
        middle = dict(before, writer=after['writer']) if owner == 'handoff' else dict(before, control_policy=after['control_policy'])
        allowed = (before, middle, after); actual = writer_snapshot(paths)
        if actual not in allowed: raise ValueError('控制权、保护文件或策略有外部变化，拒绝交接')
        for name in ('writer', 'control_policy'):
            info = paths[name].stat()
            if info.st_mode & 0o077 or info.st_nlink != 1: raise ValueError('控制权与策略文件必须私有且不能硬链接')
        check_pending([state / 'takeover.json', *(path for name, path in paths.items() if name not in ('writer', 'control_policy'))])
        pending = []
        for name in ('writer', 'control_policy'):
            path = paths[name].with_name(paths[name].name + '.next')
            if not path.exists() and not path.is_symlink(): continue
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1 or path.read_text() not in {value[name] for value in allowed}:
                raise ValueError('交接暂存文件不属于当前转换，拒绝清理')
            pending.append(path)
        base = home / '.local/share/sparkmanager-control/current'
        files = installed_control_files(base)
        if hashlib.sha256(json.dumps(files, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest() != component_digest:
            raise ValueError('控制组件源码摘要不匹配')
        caps = control_caps(home, node_id, generation, component_digest, run, enabled=policy['enabled'])
        current_owner = json.loads(actual['writer'])['owner']
        if caps.get('writer') != {'prepared': True, 'owner': current_owner, 'generation': generation} or active_legacy_writers(paths['entry']):
            raise ValueError('保护能力未通过或仍有固定写进程')
        if check_only:
            return {'node_id': node_id, 'prepared': True, 'owner': current_owner, 'generation': generation,
                    'enabled': policy['enabled'], 'component_digest': component_digest, 'ready_for_owner': owner}
        for path in pending: path.unlink()
        # 已加载旧启用策略的进程也必须被writer阻止；所有中间态保持handoff。
        order = ('writer', 'control_policy') if owner == 'handoff' else ('control_policy', 'writer')
        for name in order: write_durable_private(paths[name], after[name],gid=record.get('gids',{}).get(name))
        if writer_snapshot(paths) != after: raise RuntimeError('交接文件写入未确认，请保持协调执行关闭')
        caps = control_caps(home, node_id, generation, component_digest, run, enabled=owner == 'manager')
        if caps.get('writer') != {'prepared': True, 'owner': owner, 'generation': generation}: raise RuntimeError('交接能力未确认，请保持协调执行关闭')
    return {'node_id': node_id, 'prepared': True, 'owner': owner, 'generation': generation, 'enabled': owner == 'manager', 'component_digest': component_digest}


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


def discover_storage_roots(roots):
    if not isinstance(roots,dict) or len(roots)>128:raise ValueError('登记存储目录数量无效')
    pinned={}
    for key,spec in roots.items():
        if not isinstance(key,str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}',key) or not isinstance(spec,dict) or set(spec)!={'category','path'}:raise ValueError('登记存储请求字段无效')
        path=spec['path']
        if spec['category'] not in ('model_weights','node_logs','node_caches') or not isinstance(path,str) or not 1<len(path)<=4096 or Path(path).anchor!='/' or str(Path(path))!=path or '..' in Path(path).parts or any(ord(c)<32 for c in path):raise ValueError('登记存储类别或路径无效')
        descriptor=os.open('/',os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        try:
            for name in Path(path).parts[1:]:
                child=os.open(name,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=descriptor);os.close(descriptor);descriptor=child
            info=os.fstat(descriptor)
            pinned[key]=dict(spec,identity=dict(device=info.st_dev,inode=info.st_ino))
        except OSError as error:raise ValueError('登记目录不可访问或经过符号链接') from error
        finally:os.close(descriptor)
    return dict(roots=pinned)


def discover_download_roots(roots):
    if not isinstance(roots,dict) or len(roots)>16 or any(not isinstance(spec,dict) or set(spec)!={'path'} for spec in roots.values()):raise ValueError('下载根发现字段无效')
    found=discover_storage_roots({key:dict(category='node_caches',**spec) for key,spec in roots.items()})['roots'];result={}
    for key,spec in found.items():
        descriptor=os.open('/',os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        try:
            for name in Path(spec['path']).parts[1:]:
                child=os.open(name,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=descriptor);os.close(descriptor);descriptor=child
            before=os.fstat(descriptor)
            if before.st_uid!=os.geteuid() or before.st_mode&0o077 or dict(device=before.st_dev,inode=before.st_ino)!=spec['identity']:raise ValueError('下载根必须私有且身份稳定')
            with os.scandir(descriptor) as entries:
                for count,entry in enumerate(entries):
                    if count>=1024 or (entry.name!='.download.lock' and not re.fullmatch(r'download-[0-9a-f]{32}',entry.name)):raise ValueError('下载根含已有未受管内容')
            after=os.fstat(descriptor)
            if (before.st_mtime_ns,before.st_ctime_ns)!=(after.st_mtime_ns,after.st_ctime_ns):raise ValueError('下载根在发现期间变化')
            result[key]=dict(path=spec['path'],identity=spec['identity'])
        finally:os.close(descriptor)
    return dict(roots=result)


def discover(home, node_id, kind, observers, run=subprocess.run, *, preserve_observers=False):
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
    storage=None;reader_policy=Path(home)/'.local/state/sparkmanager-node/policy.json'
    if reader_policy.exists() or reader_policy.is_symlink():
        info=reader_policy.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_mode&0o077 or info.st_nlink!=1 or info.st_size>1024*1024:raise ValueError('原节点登记策略身份无效')
        previous=json.loads(reader_policy.read_text())
        if isinstance(previous,dict) and previous.get('node_id')==node_id and previous.get('kind')==kind and previous.get('legacy_root')==str(root):storage=previous.get('storage_roots')
    with prepared_reader_policy(home, node_id) as preserved:
        if preserved is not None:
            previous = json.loads(preserved)
            if previous.get('node_id') != node_id or previous.get('kind') != kind or previous.get('legacy_root') != str(root) or any(previous.get('files', {}).get(name) != digest for name, digest in files.items()) or (not preserve_observers and previous.get('observers') != registered):
                raise ValueError('重新发现与已准备保护的身份或观察登记不匹配')
            files = previous['files']; registered = previous['observers']
            storage=previous.get('storage_roots')
    host_key = Path('/etc/ssh/ssh_host_ed25519_key.pub').read_text().strip()
    policy={'version': 1, 'node_id': node_id, 'kind': kind, 'legacy_root': str(root), 'files': files, 'observers': registered}
    if storage is not None:policy['storage_roots']=storage
    return {'home': str(home), 'host_key': public_parts(host_key),
            'policy': policy,
            'parameters': parameters}


def main():
    raw = sys.stdin.buffer.read(4 * 1024 * 1024 + 1)
    if len(raw) > 4 * 1024 * 1024: raise ValueError('节点引导请求超限')
    request = json.loads(raw); action = request.pop('action'); home = Path.home()
    fields = {'install': {'bundle'}, 'authorize': {'public_key'}, 'reader_key': set(), 'configure': {'fleet', 'host_lines'}, 'discover': {'node_id', 'kind', 'observers'},
              'install_control': {'bundle'}, 'authorize_control': {'public_key'}, 'control_key': set(), 'configure_control': {'control'}, 'discover_control': {'node_id', 'role', 'generation'}, 'control_preflight': set(),
              'prepare_writer': {'node_id', 'generation', 'component_digest'}, 'restore_writer': {'node_id', 'generation'},
              'transition_writer': {'node_id', 'generation', 'component_digest', 'expected_owner', 'owner'}}
    fields['ownership_preflight'] = {'control'}
    fields['discover_storage_roots'] = {'roots'}
    fields['discover_download_roots']={'roots'}
    fields['check_writer_transition'] = fields['transition_writer']
    if action not in fields or set(request) != fields[action]: raise ValueError('不支持的固定引导操作')
    if action == 'install': result = install_node(request['bundle'], home)
    elif action == 'discover_storage_roots':result=discover_storage_roots(request['roots'])
    elif action == 'discover_download_roots':result=discover_download_roots(request['roots'])
    elif action == 'authorize': result = authorize_reader(request['public_key'], home)
    elif action == 'reader_key': result = prepare_reader(home)
    elif action == 'configure': result = configure_reader(request['fleet'], request['host_lines'], home)
    elif action == 'install_control': result = install_control(request['bundle'], home)
    elif action == 'authorize_control': result = authorize_control(request['public_key'], home)
    elif action == 'control_key': result = prepare_control(home)
    elif action == 'configure_control': result = configure_control(request['control'], home)
    elif action == 'control_preflight': result = control_preflight(home)
    elif action == 'prepare_writer': result = prepare_writer(home, request['node_id'], request['generation'], request['component_digest'])
    elif action == 'restore_writer': result = restore_writer(home, request['node_id'], request['generation'])
    elif action == 'transition_writer': result = transition_writer(home, request['node_id'], request['generation'], request['component_digest'], request['expected_owner'], request['owner'])
    elif action == 'ownership_preflight': result = ownership_preflight(home, request['control'])
    elif action == 'check_writer_transition': result = transition_writer(home, request['node_id'], request['generation'], request['component_digest'], request['expected_owner'], request['owner'], check_only=True)
    elif action == 'discover_control': result = discover_control(home, request['node_id'], request['role'], request['generation'])
    else: result = discover(home, request['node_id'], request['kind'], request['observers'])
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    try: main()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(json.dumps({'error': str(exc)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
