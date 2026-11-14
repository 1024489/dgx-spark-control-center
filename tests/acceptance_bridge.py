"""仅供隔离GUI验收；固定SSH入口转发到私有候选Unix socket。"""
import argparse
import json
import os
from pathlib import Path
import re
import signal
import stat
import sys
import threading
import time

control_command = 'python3 -B .local/share/sparkmanager/current/spark_rpc.py'
READS = frozenset(('system.capabilities', 'catalog.get', 'modes.list', 'recipes.list',
                  'tasks.list', 'tasks.get', 'tasks.find', 'tasks.events', 'tasks.result',
                  'maintenance.recovery.preflight',
                  'schedules.list', 'schedules.get', 'schedules.runs',
                  'backups.list','backups.get','backups.chunk','backups.access',
                  'storage.summary','storage.list','storage.cleanup.preview'))
WRITES = frozenset(('schedule_save', 'schedule_archive', 'inspect','create_backup','verify_backup','cleanup_backup'))


def validate_backup_products(directory,kind):
    info=directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid!=os.geteuid() or info.st_mode&0o077:raise ValueError('隔离产物目录必须私有且不能为链接')
    for path in directory.iterdir():
        try:info=path.lstat()
        except FileNotFoundError:continue
        if kind=='backups':
            if re.fullmatch(r'\.backup-[A-Za-z0-9_-]+',path.name):
                try:validate_backup_products(path,'stage')
                except FileNotFoundError:pass
                continue
            allowed=path.name=='.publication.lock' or re.fullmatch(r'[0-9a-f]{32}\.sparkbackup',path.name) or re.fullmatch(r'\.retiring-[0-9a-f]{32}\.sparkbackup',path.name)
        elif kind=='restore-checks':
            if not re.fullmatch(r'[0-9a-f]{32}',path.name):raise ValueError('隔离恢复编号无效')
            validate_backup_products(path,'restore');continue
        elif kind=='restore':
            if path.name=='original-configuration':validate_backup_products(path,'configuration');continue
            allowed=path.name in {'RESTORE_OFFLINE.json','control.sqlite','restore-report.json'}
        elif kind=='configuration':allowed=path.name in {'fleet.json','control.json','known_hosts'}
        else:allowed=path.name in {'control.sqlite','control.sqlite-journal','control.sqlite-wal','control.sqlite-shm','archive'}
        if not allowed or not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_nlink!=1 or info.st_mode&0o077:
            raise ValueError('隔离产物包含未知文件、链接或非私有成员')


def validate_fixture_root(root):
    root = root.absolute()
    if root.resolve(strict=True) != root: raise ValueError('隔离根目录不能经过符号链接')
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError('隔离根目录必须私有且归当前用户所有')
    marker = root/'.sparkmanager-fixture'
    try:
        info = marker.lstat()
        valid = stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_nlink == 1 and info.st_size == len(b'sparkmanager.gui-fixture.v1\n')
        if not valid or marker.read_bytes() != b'sparkmanager.gui-fixture.v1\n': raise ValueError('隔离根目录未标记')
    except FileNotFoundError as exc: raise ValueError('隔离根目录未标记') from exc
    backend = root/'backend'
    if backend.is_symlink(): raise ValueError('隔离backend不能为符号链接')
    if backend.exists():
        info = backend.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077: raise ValueError('隔离backend目录无效')
        allowed = {'control.sqlite','control.sqlite-wal','control.sqlite-shm','control.sqlite-journal','control.sock','daemon.lock'}
        for path in backend.iterdir():
            try: info = path.lstat()
            except FileNotFoundError: continue
            if path.name in {'backups','restore-checks'}:
                validate_backup_products(path,path.name);continue
            if path.name not in allowed or info.st_uid != os.geteuid() or not (stat.S_ISREG(info.st_mode) or (path.name=='control.sock' and stat.S_ISSOCK(info.st_mode))) or info.st_nlink != 1:
                raise ValueError('隔离backend包含链接或非验收配置')
    return root


def should_suppress(root, request, response):
    action=request.get('params',{}).get('action')
    markers={'schedule_save':'suppress-next-save','create_backup':'suppress-next-backup','cleanup_backup':'suppress-next-cleanup'}
    if request['method'] != 'tasks.submit' or action not in markers: return False
    statuses={'succeeded'} if action=='schedule_save' else {'queued','checking','running','verifying','succeeded'}
    if response.get('version') != 1 or response.get('id') != request['id'] or response.get('ok') is not True: return False
    task = response.get('result')
    if (not isinstance(task,dict) or not isinstance(task.get('id'),str) or not task['id']
            or task.get('status') not in statuses or task.get('actor') != 'uid:'+str(os.geteuid())
            or task.get('action') != action or task.get('idem_key') != request['params'].get('key')
            or task.get('payload') != request['params'].get('payload')): return False
    try: (root/markers[action]).unlink()
    except FileNotFoundError: return False
    return True


def response_delay(root,request,response):
    if request['method']=='storage.cleanup.preview' and response.get('ok') is True and (root/'delay-storage-preview').exists():return 7
    return 3 if request['method']=='backups.chunk' and response.get('ok') is True and (root/'delay-backup-chunks').exists() else 0


def checked_request(command, raw):
    if command != control_command or len(raw) > 1024*1024:
        raise ValueError('隔离入口只接受固定管理协议')
    try: request = json.loads(raw)
    except (ValueError, UnicodeError) as exc: raise ValueError('管理请求不是有效JSON') from exc
    if (not isinstance(request, dict) or set(request) != {'version','id','method','params'}
            or type(request['version']) is not int or request['version'] != 1
            or not isinstance(request['id'], str) or not 1 <= len(request['id']) <= 200
            or not isinstance(request['method'], str) or not isinstance(request['params'], dict)):
        raise ValueError('管理请求字段无效')
    method, params = request['method'], request['params']
    if method not in READS:
        if method not in ('tasks.submit', 'tasks.withdraw') or not isinstance(params.get('action'),str) or params['action'] not in WRITES:
            raise ValueError('隔离入口不允许该动作')
        if method == 'tasks.withdraw' and params['action'] == 'inspect':
            raise ValueError('不提供诊断撤销')
    return request


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description='隔离GUI候选协议入口，不访问设备')
    parser.add_argument('action', choices=('serve','relay'))
    parser.add_argument('repository', type=Path)
    parser.add_argument('root', type=Path)
    args = parser.parse_args()
    root = validate_fixture_root(args.root)
    sys.path.insert(0, str(args.repository.resolve(strict=True)))
    from controller.daemon import ControllerServer, rpc_exchange
    if args.action == 'relay':
        request = checked_request(os.environ.get('SSH_ORIGINAL_COMMAND',''), sys.stdin.buffer.read(1024*1024+1))
        response = rpc_exchange(root/'backend/control.sock', request)
        # 故障标记只在隔离夹具使用：服务端已受理后抑制一次保存回执。
        if should_suppress(root,request,response): return 74
        time.sleep(response_delay(root,request,response))
        sys.stdout.write(json.dumps(response,ensure_ascii=False)+'\n'); return 0
    from controller.rpc import RPCService
    stopping = threading.Event()
    for number in (signal.SIGTERM, signal.SIGINT): signal.signal(number, lambda *_: stopping.set())
    backend = root/'backend'; backend.mkdir(mode=0o700, exist_ok=True)
    service = RPCService(backend, snapshot=lambda: {'nodes':{},'services':{}}, inspector=lambda: {'acceptance':True,'device_operations':0})
    service.fleet.collect = lambda _: {}
    server = ControllerServer(backend, service, roles={os.geteuid():'admin'})
    worker = threading.Thread(target=server.serve_forever)
    worker.start()
    try:
        while not stopping.wait(.2):
            if not worker.is_alive(): raise RuntimeError('隔离守护进程意外退出')
    finally:
        try: server.shutdown()
        finally: worker.join(timeout=10)
        if worker.is_alive(): raise RuntimeError("隔离服务线程未退出")
    return 0


if __name__ == '__main__':
    try: sys.exit(main())
    except Exception:
        print('隔离管理协议未完成，未执行任意命令',file=sys.stderr); sys.exit(65)
