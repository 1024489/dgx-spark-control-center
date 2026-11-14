"""旧固定脚本与管理控制器共享的写入权检查；状态查询不经过写入锁。"""
import fcntl
import json
import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path


def identifier(value):
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', value) is not None


def ingress_migration_pending(directory):
    return any(os.path.lexists(Path(directory)/name) for name in ('ingress-migration.active.json','ingress-migration.active.json.spark-ingress-next','ingress-migration.plan.json.spark-ingress-next','ingress-migration.command.json.spark-ingress-next'))


def current_owner(directory, node_id):
    directory = Path(directory); path = directory / 'writer.json'
    for item in (directory, path):
        info = item.stat()
        if item.is_symlink() or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError('控制权记录必须私有且归当前账号所有')
    value = json.loads(path.read_text())
    if not isinstance(value, dict) or set(value) != {'version', 'node_id', 'generation', 'owner'} or type(value['version']) is not int or value['version'] != 1 or not identifier(value['generation']) or not identifier(value['node_id']) or value['node_id'] != node_id or value['owner'] not in ('legacy', 'manager', 'handoff'):
        raise ValueError('控制权记录身份或状态无效')
    return value


@contextmanager
def writer_access(directory, node_id, generation=None):
    directory = Path(directory)
    info = directory.stat()
    if directory.is_symlink() or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError('控制权目录必须私有且归当前账号所有')
    descriptor = os.open(directory / 'writer.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1:
            raise ValueError('控制权锁身份或权限无效')
        try: fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc: raise ValueError('已有固定写操作或交接正在执行') from exc
        if ingress_migration_pending(directory):raise ValueError('入口文件组迁移尚未确认，固定写入口保持关闭')
        value = current_owner(directory, node_id)
        permitted = (value['owner'] == 'legacy' and generation is None) or (value['owner'] == 'manager' and generation == value['generation'])
        if not permitted: raise ValueError('该固定入口未持有当前写入权')
        yield value
    finally: os.close(descriptor)


def render_wrapper(role, node_id, implementation_sha256, guard_sha256):
    if role not in ('head', 'worker', 'business') or not identifier(node_id) or not all(isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value) for value in (implementation_sha256, guard_sha256)):
        raise ValueError('旧入口保护的角色、节点或源码摘要无效')
    implementation = 'spark_legacy_dify.py' if role == 'business' else 'spark_legacy_remote.py'
    readonly = ('state',) if role == 'business' else ('status', 'power-check')
    return '''"""Spark 管理中心控制权保护入口；原逻辑保存在同目录的固定实现文件。"""
import hashlib
import importlib.util
import json
import os
import sys
from pathlib import Path

try:
    implementation = Path(__file__).resolve().with_name(%r)
    if implementation.is_symlink(): raise ValueError('原实现不能为符号链接')
    source = implementation.read_bytes()
    if hashlib.sha256(source).hexdigest() != %r: raise ValueError('原实现有变化')
    operation = sys.argv[1] if len(sys.argv) > 1 else ''
    if operation in %r:
        exec(compile(source, __file__, 'exec'), globals())
    else:
        helper = Path.home() / '.local/share/sparkmanager-control/current/agents/writer_guard.py'
        if helper.is_symlink() or hashlib.sha256(helper.read_bytes()).hexdigest() != %r:
            raise ValueError('控制权保护组件有变化')
        spec = importlib.util.spec_from_file_location('spark_writer_guard', helper)
        guard = importlib.util.module_from_spec(spec); spec.loader.exec_module(guard)
        with guard.writer_access(Path.home() / '.local/state/sparkmanager-control', %r, os.environ.get('SPARK_MANAGER_GENERATION')):
            exec(compile(source, __file__, 'exec'), globals())
except Exception:
    print(json.dumps({'ok': False, 'error': '固定写入口未获得控制权或组件身份未通过，请核对管理交接记录'}, ensure_ascii=False))
    sys.exit(1)
''' % (implementation, implementation_sha256, readonly, guard_sha256, node_id)
