"""旧Mac入口持久保护；由持有原切换锁的引导程序管理。"""
import ast
import json
import os
import re
import shlex
import socket
import stat
import subprocess
from pathlib import Path

FILES = ('spark_modes.py', 'fleet_control.py', 'dashboard.py', 'spark_manager_guard.py', 'runtime/manager-writer.json')
RECORD = 'runtime/manager-guard-install.json'
INTENT = 'runtime/manager-owner-intent.json'


def ensure_quiet(root):
    """已加载旧源码的进程不会自动获得新保护，安装和交接前须结束。"""
    root = Path(root).resolve(); arguments = []
    if Path('/proc').is_dir():
        for path in Path('/proc').glob('[0-9]*/cmdline'):
            try:
                if int(path.parent.name) != os.getpid() and path.parent.stat().st_uid == os.geteuid():
                    arguments.append((int(path.parent.name), [item.decode(errors='replace') for item in path.read_bytes().split(b'\0') if item]))
            except FileNotFoundError: continue
    else:
        result = subprocess.run(['ps', '-axo', 'pid=,uid=,command='], capture_output=True, text=True, timeout=5)
        if result.returncode: raise ValueError('无法核对旧Mac入口进程')
        for line in result.stdout.splitlines():
            fields = line.split(None, 2)
            if len(fields) != 3 or not fields[0].isdigit() or not fields[1].isdigit() or int(fields[0]) == os.getpid() or int(fields[1]) != os.geteuid(): continue
            if not any(name in fields[2] for name in FILES[:3]): continue
            try: arguments.append((int(fields[0]), shlex.split(fields[2])))
            except ValueError as exc: raise ValueError('旧Mac进程参数无法确认') from exc
    for pid, argv in arguments:
        for item in argv:
            path = Path(item)
            if path.name not in FILES[:3]: continue
            if not path.is_absolute():
                if Path('/proc').is_dir(): cwd = (Path('/proc') / str(pid) / 'cwd').resolve(strict=True)
                else:
                    result = subprocess.run(['lsof', '-a', '-p', str(pid), '-d', 'cwd', '-Fn'], capture_output=True, text=True, timeout=5)
                    candidates = [line[1:] for line in result.stdout.splitlines() if line.startswith('n/')]
                    if result.returncode or len(candidates) != 1: raise ValueError('旧Mac相对入口的目录无法确认')
                    cwd = Path(candidates[0])
                path = cwd / path
            if path.resolve() == root / path.name: raise ValueError('旧Mac CLI或驾驶舱仍运行，请先结束旧入口再交接')
    dashboard = ast.parse((root / 'dashboard.py').read_text())
    ports = [node.value.value for node in dashboard.body if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == 'PORT' for target in node.targets) and isinstance(node.value, ast.Constant) and type(node.value.value) is int]
    for port in ports:
        with socket.socket() as connection:
            connection.settimeout(.3)
            if connection.connect_ex(('127.0.0.1', port)) == 0: raise ValueError('旧驾驶舱端口仍在监听，请先结束旧入口')


def write(path, content):
    if path.is_symlink() or (path.exists() and not path.is_file()): raise ValueError('Mac保护目标不是普通文件')
    temporary = path.with_name(path.name + '.next')
    with open(temporary, 'x', opener=lambda p, flags: os.open(p, flags, 0o600)) as stream:
        stream.write(content); stream.flush(); os.fsync(stream.fileno())
    os.replace(temporary, path)
    descriptor = os.open(path.parent, os.O_RDONLY)
    try: os.fsync(descriptor)
    finally: os.close(descriptor)


def private_json(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1 or info.st_size > 512*1024:
        raise ValueError('Mac保护记录必须私有且归当前账号所有')
    return json.loads(path.read_text())


def record(root, generation):
    path = root / RECORD
    if not path.exists() and not path.is_symlink(): path = path.with_name(path.name + '.next')
    if not path.exists() and not path.is_symlink(): raise ValueError('旧Mac入口尚未准备持久保护')
    value = private_json(path)
    if value.get('version') != 1 or value.get('generation') != generation or value.get('phase') not in ('preparing', 'prepared', 'restoring', 'restored'):
        raise ValueError('Mac保护记录身份或阶段不匹配')
    for key in ('before', 'after'):
        if not isinstance(value.get(key), dict) or set(value[key]) != set(FILES) or not all(item is None or isinstance(item, str) for item in value[key].values()):
            raise ValueError('Mac保护快照不完整')
    if not isinstance(value.get('modes'), dict) or set(value['modes']) != set(FILES) or not all(type(mode) is int and 0 <= mode <= 0o777 for mode in value['modes'].values()):
        raise ValueError('Mac保护权限快照无效')
    return value


def owner_state(root, generation):
    return validate_owner(private_json(root / 'runtime/manager-writer.json'), generation)


def validate_owner(value, generation):
    if not isinstance(value, dict) or set(value) != {'version', 'generation', 'owner'} or type(value['version']) is not int or value['version'] != 1 or value['generation'] != generation or value['owner'] not in ('legacy', 'manager', 'handoff'):
        raise ValueError('Mac写入归属无效')
    return value


def load_intent(path, generation):
    value = private_json(path)
    if not isinstance(value, dict) or set(value) != {'version', 'generation', 'phase', 'before', 'after'} or type(value['version']) is not int or value['version'] != 1 or value['generation'] != generation or value['phase'] not in ('changing', 'completed'):
        raise ValueError('Mac归属更新意图无效')
    validate_owner(value['before'], generation); validate_owner(value['after'], generation)
    return value


def verify(root, generation, *, owner_update=False):
    root = Path(root); value = record(root, generation)
    if value['phase'] != 'prepared': raise ValueError('Mac保护未完成，请先恢复安装记录')
    for name in FILES[:-1]:
        path = root / name
        if path.is_symlink() or not path.is_file() or path.stat().st_uid != os.geteuid() or path.read_text() != value['after'][name]:
            raise ValueError('Mac CLI或HTTP保护源码已变化')
    for name in (*FILES, RECORD):
        if owner_update and name == 'runtime/manager-writer.json': continue
        pending = (root / name).with_name(Path(name).name + '.next')
        if pending.exists() or pending.is_symlink(): raise ValueError('Mac保护仍有未完成文件')
    actual = owner_state(root, generation); intent = root / INTENT
    if not owner_update:
        if intent.with_name(intent.name + '.next').exists() or intent.with_name(intent.name + '.next').is_symlink(): raise ValueError('Mac归属更新仍有暂存意图')
        if intent.exists() or intent.is_symlink():
            value = load_intent(intent, generation)
            if value['phase'] != 'completed' or value['after'] != actual: raise ValueError('Mac归属更新尚未完成')
    return actual


def set_owner(root, generation, owner):
    if owner not in ('legacy', 'manager', 'handoff'): raise ValueError('Mac写入归属无效')
    root = Path(root); ensure_quiet(root); actual = verify(root, generation, owner_update=True)
    path = root / INTENT; temporary = path.with_name(path.name + '.next'); pending = []
    value = load_intent(path, generation) if path.exists() or path.is_symlink() else None
    if temporary.exists() or temporary.is_symlink():
        candidate = load_intent(temporary, generation)
        if value and ((value['phase'] == 'changing' and dict(candidate, phase='changing') != value) or (value['phase'] == 'completed' and candidate != value and (candidate['phase'] != 'changing' or candidate['before'] != value['after']))):
            raise ValueError('Mac归属暂存意图与已保存记录冲突')
        value = candidate; pending.append(temporary)
    if value and value['phase'] == 'changing':
        if value['after']['owner'] != owner or actual not in (value['before'], value['after']): raise ValueError('请使用原目标继续未完成的Mac归属更新')
    else:
        if value and actual != value['after']: raise ValueError('Mac归属已被外部改变')
        value = {'version': 1, 'generation': generation, 'phase': 'changing', 'before': actual, 'after': dict(actual, owner=owner)}
    marker = root / 'runtime/manager-writer.json'; marker_pending = marker.with_name(marker.name + '.next')
    if marker_pending.exists() or marker_pending.is_symlink():
        if private_json(marker_pending) != value['after']: raise ValueError('Mac归属暂存标记不属于本次更新')
        pending.append(marker_pending)
    for item in pending: item.unlink()
    write(path, json.dumps(dict(value, phase='changing'), ensure_ascii=False, sort_keys=True))
    write(marker, json.dumps(value['after'], ensure_ascii=False, sort_keys=True))
    write(path, json.dumps(dict(value, phase='completed'), ensure_ascii=False, sort_keys=True))
    return verify(root, generation)


def resume_owner_update(root, generation, allowed_targets):
    """调用方持有旧切换锁；只完成本阶段已保存的归属意图。"""
    root = Path(root); ensure_quiet(root); verify(root, generation, owner_update=True)
    path = root / INTENT; temporary = path.with_name(path.name + '.next')
    candidate = temporary if temporary.exists() or temporary.is_symlink() else path
    if candidate.exists() or candidate.is_symlink():
        value = load_intent(candidate, generation)
        if candidate == temporary or value['phase'] == 'changing':
            if value['after']['owner'] not in allowed_targets: raise ValueError('请先继续原Mac归属更新阶段')
            return set_owner(root, generation, value['after']['owner'])
    return verify(root, generation)


def guarded_source(source, name):
    tree = ast.parse(source); lines = source.splitlines(keepends=True)
    if 'spark_manager_guard' in source: raise ValueError('已有未知Mac保护入口')
    functions = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == {'spark_modes.py': 'switch', 'fleet_control.py': 'perform', 'dashboard.py': 'do_POST'}[name]]
    if len(functions) != 1: raise ValueError('旧Mac操作入口无法识别')
    function = functions[0]
    if name == 'dashboard.py':
        first = function.body[0]
        if not isinstance(first, ast.If) or not any(isinstance(node, ast.Return) for node in ast.walk(first)):
            raise ValueError('旧HTTP认证入口无法识别')
        insertion = first.end_lineno; indent = ' ' * (function.col_offset + 4)
        code = indent + "try:\n" + indent + "    _spark_require_legacy()\n" + indent + "except Exception:\n" + indent + "    return self.respond(409,json.dumps({'error':'控制权交接中或已由Spark管理中心接管，旧驾驶舱仅供查看'},ensure_ascii=False))\n"
    else:
        expression = "LOCK.open('a')" if name == 'spark_modes.py' else "modes.LOCK.open('a')"
        locks = [node for node in ast.walk(function) if isinstance(node, ast.With) and len(node.items) == 1 and ast.dump(node.items[0].context_expr) == ast.dump(ast.parse(expression, mode='eval').body)]
        if len(locks) != 1 or not isinstance(locks[0].body[0], ast.Try) or not any(isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'flock' for node in ast.walk(locks[0].body[0])):
            raise ValueError('旧Mac写操作没有受支持的真实切换锁')
        insertion = locks[0].body[0].end_lineno; code = ' ' * (locks[0].col_offset + 4) + '_spark_require_legacy()\n'
    imports_at = tree.body[0].end_lineno if tree.body and isinstance(tree.body[0], ast.Expr) and isinstance(tree.body[0].value, ast.Constant) and isinstance(tree.body[0].value.value, str) else 0
    if any(isinstance(node, ast.ImportFrom) and node.module == '__future__' for node in tree.body): raise ValueError('旧Mac源码含未支持的future布局')
    lines.insert(insertion, code); lines.insert(imports_at, 'from spark_manager_guard import require_legacy as _spark_require_legacy\n')
    updated = ''.join(lines); ast.parse(updated)
    return updated


def prepare(root, generation):
    root = Path(root)
    ensure_quiet(root)
    if not isinstance(generation, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', generation): raise ValueError('Mac控制权版本无效')
    runtime = root / 'runtime'; info = runtime.stat()
    if runtime.is_symlink() or info.st_uid != os.geteuid() or info.st_mode & 0o077: raise ValueError('Mac运行目录必须私有')
    if (root / RECORD).exists():
        previous = record(root, generation)
        if previous['phase'] != 'restored': return verify(root, generation)
        if any((root / name).is_symlink() or ((root / name).read_text() if (root / name).exists() else None) != previous['before'][name] for name in FILES):
            raise ValueError('撤销后Mac源码有外部变化，拒绝重新准备')
    before = {}; modes = {}
    for name in FILES:
        path = root / name
        if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_uid != os.geteuid())): raise ValueError('旧Mac源码或保护文件身份无效')
        before[name] = path.read_text() if path.exists() else None; modes[name] = path.stat().st_mode & 0o777 if path.exists() else 0o600
        pending = path.with_name(path.name + '.next')
        if pending.exists() or pending.is_symlink(): raise ValueError('Mac保护目标已有暂存文件')
    if any(before[name] is None for name in FILES[:3]) or any(before[name] is not None for name in FILES[3:]): raise ValueError('Mac源码缺失或已有未知保护记录')
    after = {name: guarded_source(before[name], name) for name in FILES[:3]}
    after['spark_manager_guard.py'] = '''"""旧驾驶舱与CLI在每次提交时核对持久写入归属。"""
import json,os,stat
from pathlib import Path
def require_legacy():
    runtime=Path(__file__).resolve().parent/'runtime'
    path=runtime/'manager-writer.json'
    for item in (runtime,path):
        info=item.lstat()
        if item.is_symlink() or info.st_uid!=os.geteuid() or info.st_mode&0o077: raise RuntimeError('旧入口控制权记录不可用')
    info=path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or info.st_size>4096: raise RuntimeError('旧入口控制权记录无效')
    value=json.loads(path.read_text())
    if not isinstance(value,dict) or set(value)!={'version','generation','owner'} or type(value['version']) is not int or value['version']!=1 or value['generation']!=%r or value['owner']!='legacy': raise RuntimeError('旧入口没有写入权，请使用Spark管理中心')
''' % generation
    after['runtime/manager-writer.json'] = json.dumps({'version': 1, 'generation': generation, 'owner': 'legacy'}, ensure_ascii=False, sort_keys=True)
    value = {'version': 1, 'generation': generation, 'phase': 'preparing', 'before': before, 'after': after, 'modes': modes}
    write(root / RECORD, json.dumps(value, ensure_ascii=False, sort_keys=True))
    try:
        for name in FILES:
            write(root / name, after[name]); (root / name).chmod(modes[name])
        value['phase'] = 'prepared'; write(root / RECORD, json.dumps(value, ensure_ascii=False, sort_keys=True))
        return verify(root, generation)
    except Exception:
        restore(root, generation)
        raise


def restore(root, generation):
    root = Path(root); ensure_quiet(root); value = record(root, generation); pending = []
    marker = root / 'runtime/manager-writer.json'
    if value['phase'] == 'prepared' and not marker.exists(): raise ValueError('已准备的Mac保护缺失归属标记，拒绝卸除')
    if marker.exists() and owner_state(root, generation)['owner'] != 'legacy': raise ValueError('尚未归还旧入口写入权，拒绝卸除保护')
    intent_path = root / INTENT; intent_pending = intent_path.with_name(intent_path.name + '.next')
    if intent_pending.exists() or intent_pending.is_symlink(): raise ValueError('归属更新意图仍有暂存，请先继续原更新')
    if intent_path.exists() or intent_path.is_symlink():
        intent = load_intent(intent_path, generation)
        if intent['phase'] != 'completed' or intent['after']['owner'] != 'legacy': raise ValueError('归属更新未确认归还legacy，拒绝卸除保护')
    phase_pending = (root / RECORD).with_name(Path(RECORD).name + '.next')
    if phase_pending.exists() or phase_pending.is_symlink():
        candidate = private_json(phase_pending)
        if not isinstance(candidate, dict) or candidate.get('phase') not in ('preparing', 'prepared', 'restoring', 'restored') or dict(candidate, phase=value['phase']) != value:
            raise ValueError('Mac保护阶段暂存记录未知，拒绝恢复')
        pending.append(phase_pending)
    for name in FILES:
        path = root / name
        if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_uid != os.geteuid())): raise ValueError('Mac保护文件身份已变化')
        actual = path.read_text() if path.exists() else None
        if actual not in (value['before'][name], value['after'][name]): raise ValueError('Mac保护文件有外部变化，拒绝恢复')
        temporary = path.with_name(path.name + '.next')
        if temporary.exists() or temporary.is_symlink():
            info = temporary.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1 or temporary.read_text() not in (value['before'][name], value['after'][name]): raise ValueError('Mac保护暂存内容未知')
            pending.append(temporary)
    for path in pending: path.unlink()
    value['phase'] = 'restoring'; write(root / RECORD, json.dumps(value, ensure_ascii=False, sort_keys=True))
    for name in reversed(FILES):
        path = root / name
        if value['before'][name] is None: path.unlink(missing_ok=True)
        else:
            write(path, value['before'][name]); path.chmod(value['modes'][name])
    intent_path.unlink(missing_ok=True)
    value['phase'] = 'restored'; write(root / RECORD, json.dumps(value, ensure_ascii=False, sort_keys=True))
