"""仅供隔离GUI验收；固定SSH入口转发到私有候选Unix socket。"""
import argparse
import json
import os
from pathlib import Path
import signal
import sys
import threading

control_command = 'python3 -B .local/share/sparkmanager/current/spark_rpc.py'
READS = frozenset(('system.capabilities', 'catalog.get', 'modes.list', 'recipes.list',
                  'tasks.list', 'tasks.get', 'tasks.find', 'tasks.events', 'tasks.result',
                  'schedules.list', 'schedules.get', 'schedules.runs'))
WRITES = frozenset(('schedule_save', 'schedule_archive', 'inspect'))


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
    parser = argparse.ArgumentParser(description='隔离GUI候选协议入口，不访问设备')
    parser.add_argument('action', choices=('serve','relay'))
    parser.add_argument('repository', type=Path)
    parser.add_argument('root', type=Path)
    args = parser.parse_args()
    root = args.root.resolve(strict=True)
    stat = root.stat()
    if stat.st_uid != os.geteuid() or stat.st_mode & 0o077:
        raise ValueError('隔离根目录必须私有且归当前用户所有')
    sys.path.insert(0, str(args.repository.resolve(strict=True)))
    from controller.daemon import ControllerServer, rpc_exchange
    if args.action == 'relay':
        request = checked_request(os.environ.get('SSH_ORIGINAL_COMMAND',''), sys.stdin.buffer.read(1024*1024+1))
        response = rpc_exchange(root/'backend/control.sock', request)
        # 故障标记只在隔离夹具使用：服务端已受理后抑制一次保存回执。
        marker = root/'suppress-next-save'
        if request['method']=='tasks.submit' and request['params']['action']=='schedule_save' and marker.exists():
            marker.unlink(); return 74
        sys.stdout.write(json.dumps(response,ensure_ascii=False)+'\n'); return 0
    from controller.rpc import RPCService
    backend = root/'backend'; backend.mkdir(mode=0o700, exist_ok=True)
    service = RPCService(backend, inspector=lambda: {'acceptance':True,'device_operations':0})
    server = ControllerServer(backend, service, roles={os.geteuid():'admin'})
    stopping = threading.Event()
    for number in (signal.SIGTERM, signal.SIGINT): signal.signal(number, lambda *_: stopping.set())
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
