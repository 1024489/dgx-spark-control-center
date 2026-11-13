"""在既有节点操作锁和唯一写入者约束下执行固定隔离导入。"""
import fcntl
import json
import os
import re
import stat
import sqlite3
from contextlib import contextmanager
from contextlib import closing
from pathlib import Path

from core.database import canonical
from .model_inventory import matches
from .model_runtime import read_boot_id
from .runtime_sandbox import RuntimeImageProbe, _DockerAPI, require_settled


def available_memory():
    for line in Path('/proc/meminfo').read_text().splitlines():
        if re.fullmatch(r'MemAvailable:\s+[0-9]+ kB', line): return int(line.split()[1])*1024
    raise ValueError('隔离导入资源余量未知')


def validate(node, params):
    required = {'node_id', 'generation', 'task_id', 'action_id', 'expected_boot', 'source'}
    if not isinstance(params, dict) or set(params) != required or node.policy['role'] not in ('head', 'worker'):
        raise ValueError('该节点或参数不支持隔离导入')
    node.validate_params({key: params[key] for key in ('node_id', 'generation', 'task_id', 'action_id')}, receipt=True)
    source = params['source']
    if not re.fullmatch(r'[0-9a-f]{32}', params['action_id']) or not isinstance(params['expected_boot'], str) or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', params['expected_boot']):
        raise ValueError('隔离动作编号或启动身份无效')
    if not isinstance(source, dict) or set(source) != {'container_id', 'image_id', 'container_config_sha256'}:
        raise ValueError('隔离导入只接受登记来源身份')
    for key, pattern in (('container_id', r'[0-9a-f]{64}'), ('image_id', r'sha256:[0-9a-f]{64}'), ('container_config_sha256', r'[0-9a-f]{64}')):
        if not isinstance(source[key], str) or not re.fullmatch(pattern, source[key]): raise ValueError('隔离来源摘要无效')


@contextmanager
def operation_lock(node,download_action=None,*,power_action=None,closing_power=False):
    node.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = node.state_dir.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077: raise ValueError('节点动作目录必须私有')
    descriptor = os.open(node.state_dir/'operation.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1:
            raise ValueError('共享节点动作锁身份无效')
        try: fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error: raise ValueError('节点已有动作，隔离导入未开始') from error
        path=node.state_dir/'actions.sqlite'
        if path.exists() or path.is_symlink():
            info=path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_mode&0o077 or info.st_nlink!=1:raise ValueError('原节点动作记录身份无效')
            for suffix in ('-journal','-wal','-shm'):
                side=path.with_name(path.name+suffix)
                if not side.exists() and not side.is_symlink():continue
                item=side.lstat()
                if not stat.S_ISREG(item.st_mode) or item.st_uid!=os.geteuid() or item.st_mode&0o077 or item.st_nlink!=1 or item.st_dev!=info.st_dev:raise ValueError('原节点动作恢复日志身份无效')
            from .control_rpc import require_downloads_settled,require_power_settled
            # 允许SQLite恢复自己的热日志；SQL层仍只读，不忽略未完成事务。
            with closing(sqlite3.connect(path.absolute().as_uri()+'?mode=rw',uri=True,timeout=1)) as db:
                db.execute('PRAGMA query_only=ON')
                if not closing_power:
                    require_downloads_settled(db,download_action);require_power_settled(db,power_action)
            after=path.lstat()
            if (info.st_dev,info.st_ino)!=(after.st_dev,after.st_ino):raise ValueError('原节点动作记录在检查期间变化')
        yield
    finally: os.close(descriptor)


def guard(node, params, api):
    path = node.state_dir/'policy.json'; info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1 or info.st_size > 65536:
        raise ValueError('当前控制策略身份无效')
    if canonical(json.loads(path.read_text())) != canonical(node.policy) or node.policy['enabled'] is not True:
        raise ValueError('控制策略已变化或关闭')
    node.check_pins(); node.require_writer()
    if read_boot_id() != params['expected_boot']: raise ValueError('隔离验证节点已重启')
    manifest_path = node.root/'manifest.json'
    if manifest_path.stat().st_size > 1024*1024: raise ValueError('固定部署清单超过限制')
    manifest = json.loads(manifest_path.read_text()); source = params['source']
    expected = {'id': source['container_id'], 'image': source['image_id'], 'config_sha256': source['container_config_sha256']}
    containers = manifest.get('containers')
    if manifest.get('role') != node.policy['role'] or not isinstance(containers, dict) or sum(value == expected for value in containers.values()) != 1:
        raise ValueError('隔离来源没有唯一登记的容器身份')
    observed = api.request('GET', '/containers/'+source['container_id']+'/json')
    if not isinstance(observed, dict) or not matches(observed, expected): raise ValueError('登记容器已变化，隔离导入未获准')
    return True


def run(node, params, *, recover=False):
    validate(node, params)
    if node.policy['enabled'] is not True: raise ValueError('隔离导入控制尚未启用')
    encoded = canonical(dict(params, kind='runtime.probe')); action_id = params['action_id']
    with operation_lock(node):
        node.check_pins(); node.require_writer()
        store = node.journal()
        with store.connect() as db: row = db.execute('SELECT * FROM node_actions WHERE action_id=?', (action_id,)).fetchone()
        if row is not None:
            if row['request'] != encoded: raise ValueError('原节点动作已绑定不同隔离请求')
            if row['status'] == 'succeeded': return json.loads(row['result'])
            if not recover:
                return json.loads(row['result']) if row['result'] else {'ok': False, 'error': {'code': 'needs_attention', 'message': '原隔离动作尚未确认，只能查询或恢复清理'}}
        elif recover: raise ValueError('原隔离节点意图不存在，未创建容器')
        if row is None: require_settled(node.state_dir/'runtime')
        api = _DockerAPI()
        guard(node, params, api)
        probe = RuntimeImageProbe(node.state_dir/'runtime', images=[params['source']['image_id']],
                                  guard=lambda: guard(node, params, api), api=api, boot_reader=read_boot_id)
        if row is None:
            if probe.record_exists(action_id): raise ValueError('存在孤立隔离驱动记录，不能重建节点意图或重新绑定任务')
            memory = available_memory()
            if type(memory) is not int or memory < 8*1024**3: raise ValueError('隔离导入至少需要8GiB可用内存，包括4GiB保留量')
            with store.connect(write=True) as db:
                db.execute('INSERT INTO node_actions VALUES (?,?,?,NULL)', (action_id, encoded, 'running'))
        try:
            method = probe.recover if recover else probe.run
            value = method(action_id, params['source']['image_id'], params['expected_boot'])
            if value.get('action_id') != action_id or value.get('image_id') != params['source']['image_id'] or value.get('boot_id') != params['expected_boot'] or value.get('origin') != 'isolated_image_imports' or value.get('model_loaded') is not False or value.get('deployment_verified') is not False or value.get('deployable') is not False:
                raise ValueError('隔离回执身份或验证边界不符')
            value = dict(value, node_id=params['node_id'], generation=params['generation'], task_id=params['task_id'], source=params['source'])
            complete = value.get('status') in ('succeeded', 'failed') and value.get('cleanup_confirmed') is True
            response = {'ok': complete, 'result': value}
            if not complete: response['error'] = {'code': 'runtime_cleanup_unconfirmed', 'message': '隔离动作或原容器清理未确认，保留原编号核查'}
            status = 'succeeded' if complete else 'unconfirmed'
        except Exception:
            response = {'ok': False, 'error': {'code': 'operation_unconfirmed', 'message': '隔离动作回执未确认，不重新创建或启动容器'}}
            status = 'unconfirmed'
        try:
            with store.connect(write=True) as db:
                db.execute('UPDATE node_actions SET status=?,result=? WHERE action_id=?', (status, canonical(response), action_id))
        except Exception:
            return {'ok': False, 'error': {'code': 'receipt_unconfirmed', 'message': '隔离动作回执保存未确认，保留原动作'}}
        return response
