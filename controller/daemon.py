"""单实例 Unix socket 管理服务；后台任务独立于 SSH 客户端。"""
import argparse
import ctypes
from collections.abc import MutableMapping
from contextlib import contextmanager
import fcntl
import json
import os
import signal
import socket
import socketserver
import stat
import sqlite3
import struct
import sys
import threading
import time
from pathlib import Path

from core.database import canonical
from .executor import ModeExecutor
from .rpc import Principal, RPCService
from .runtime import configure_execution
from .runtime_transport import configure_runtime_transport
from .model_transport import configure_model_transport
from .download_transport import configure_download_transport
from .power_transport import configure_power_transport
from .maintenance_transport import configure_maintenance_transport
from .maintenance_tasks import ACTION as MAINTENANCE_ACTION
from .ingress_transport import configure_ingress_transport
from .rpc import INGRESS_ACTIONS, INGRESS_RESERVED_ACTIONS
from .ingress_schema import upgrade_locked

MAX_REQUEST = 1024 * 1024
MAX_RESPONSE = 4 * 1024 * 1024


def peer_uid(connection):
    if sys.platform.startswith('linux'):
        _, uid, _ = struct.unpack('3i', connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        return uid
    uid, gid = ctypes.c_uint(), ctypes.c_uint()
    if ctypes.CDLL(None, use_errno=True).getpeereid(connection.fileno(), ctypes.byref(uid), ctypes.byref(gid)):
        raise OSError('无法确认本机连接身份')
    return uid.value


def rpc_exchange(path, request):
    payload = canonical(request).encode() + b'\n'
    if len(payload) > MAX_REQUEST:
        raise ValueError('管理请求超限')
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(90 if isinstance(request,dict) and request.get('method')=='maintenance.recovery.readiness' else 15)
        client.connect(str(path))
        client.sendall(payload)
        with client.makefile('rb') as stream:
            response = stream.readline(MAX_RESPONSE + 1)
        if not response or len(response) > MAX_RESPONSE or not response.endswith(b'\n'):
            raise ValueError('管理响应缺失或超限')
        return json.loads(response)


class GuardedRoles(MutableMapping):
    """角色读取与修改共享进程锁，不暴露未受保护的原字典。"""
    def __init__(self,lock,values):self.lock=lock;self._data=dict(values)
    def __getitem__(self,key):
        with self.lock:return self._data[key]
    def __setitem__(self,key,value):
        with self.lock:self._data[key]=value
    def __delitem__(self,key):
        with self.lock:del self._data[key]
    def __iter__(self):
        with self.lock:return iter(tuple(self._data))
    def __len__(self):
        with self.lock:return len(self._data)



class ControllerServer:
    def __init__(self, root, service=None, roles=None, *, service_factory=None):
        if (service is None)==(service_factory is None) or service_factory is not None and not callable(service_factory):raise ValueError('现有服务和延后构造函数必须且只能提供一个')
        self.root, self.service = Path(root), service
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        stat = self.root.stat()
        if stat.st_uid != os.geteuid() or stat.st_mode & 0o077:
            raise ValueError('管理数据目录须归当前账号所有且权限为 0700')
        self._roles_lock=threading.RLock()
        self.roles = roles if roles is not None else {os.geteuid(): 'admin'}
        self.stopping = threading.Event()
        self._closed = False
        self.pending_inspection_cleanup = set()
        self.pending_backup_cleanup = set()
        self.pending_storage_cleanup = set()
        self.pending_write_attention = set()
        self.pending_file_attention = set()
        self.lock = open(self.root / 'daemon.lock', 'a')
        os.chmod(self.root / 'daemon.lock', 0o600)
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            self.lock.close()
            raise RuntimeError('管理服务已运行，不替换现有套接字或任务状态') from exc
        self.path = self.root / 'control.sock'
        try:
            if service_factory is not None:
                upgrade_locked(self.root,self.lock)
                self.service=service_factory()
            if self.path.exists() or self.path.is_symlink():
                if self.path.is_symlink() or not self.path.is_socket():
                    raise ValueError('管理套接字路径被其他对象占用')
                self.path.unlink()
            owner = self

            class Handler(socketserver.StreamRequestHandler):
                def handle(self):
                    self.connection.settimeout(5)
                    try:
                        uid = peer_uid(self.connection)
                        role = owner.roles.get(uid)
                        raw = self.rfile.readline(MAX_REQUEST + 1)
                        if role is None:
                            result = RPCService.error(None, 'forbidden', '系统身份未获授权')
                        elif len(raw) > MAX_REQUEST or not raw.endswith(b'\n'):
                            result = RPCService.error(None, 'invalid_request', '管理请求缺失或超限')
                        else:
                            result = owner.service.handle(json.loads(raw), Principal('uid:' + str(uid), role))
                        encoded = canonical(result).encode() + b'\n'
                        if len(encoded) > MAX_RESPONSE:
                            encoded = canonical(RPCService.error(None, 'response_limit', '响应超限，请缩小查询范围')).encode() + b'\n'
                        self.wfile.write(encoded)
                    except (OSError, ValueError):
                        return

            class Server(socketserver.ThreadingUnixStreamServer):
                daemon_threads = True

            self.server = Server(str(self.path), Handler)
            os.chmod(self.path, 0o600)
            self.service.tasks.reconcile_interrupted()
            self.service.download_store.reconcile_download_calls()
            self.service.backup_store.reconcile()
            self.service.storage_jobs.reconcile()
            roles=self.service.download_transport.topology.get('roles',{}) if self.service.download_transport is not None else {}
            nodes=sorted({roles[key] for key in ('head','worker') if key in roles}) or [None]
            self.download_worker_states={node:{'status':'starting'} for node in nodes}
            self.download_workers={node:threading.Thread(target=self.work_downloads,args=(node,),name='spark-downloads-'+str(node),daemon=True) for node in nodes}
            self.service.download_health=self.download_health
            self.worker = threading.Thread(target=self.work, name='spark-worker', daemon=True)
            self.worker_state = {'status': 'starting'}
            self.service.worker_health = lambda: dict(self.worker_state, alive=self.worker.is_alive())
            self.alert_worker = threading.Thread(target=self.work_alerts, name='spark-alerts', daemon=True)
            self.alert_worker_state = {'status': 'starting'}
            self.service.alert_health = lambda: dict(self.alert_worker_state, alive=self.alert_worker.is_alive())
            self.schedule_worker = threading.Thread(target=self.work_schedules, name='spark-schedules', daemon=True)
            self.schedule_worker_state = {'status': 'starting'}
            self.service.schedule_health = lambda: dict(self.schedule_worker_state, alive=self.schedule_worker.is_alive())
            self.maintenance_worker=threading.Thread(target=self.work_maintenance,name='spark-maintenance',daemon=False)
            self.maintenance_worker_state=dict(status='starting')
            self.service.maintenance_health=lambda:dict(self.maintenance_worker_state,alive=self.maintenance_worker.is_alive() and not self.stopping.is_set())
            self.ingress_worker=threading.Thread(target=self.work_ingress,name='spark-ingress',daemon=False)
            self.ingress_worker_state=dict(status='starting')
            self.service.ingress_health=lambda:dict(self.ingress_worker_state,alive=self.ingress_worker.is_alive() and not self.stopping.is_set())
            self.service.role_lookup=lambda actor:self.schedule_roles().get(actor)
            self.service.recovery_mode_approvals.daemon_lock=self.lock
            self.service.maintenance_store.daemon_lock=self.lock
            self.service.recovery_draft_guard=self.recovery_draft_guard
            self.service.recovery_control_guard=self.recovery_control_guard
        except BaseException:
            self.lock.close()
            raise

    @property
    def roles(self):return self._roles

    @roles.setter
    def roles(self,values):
        with self._roles_lock:self._roles=GuardedRoles(self._roles_lock,values)

    @contextmanager
    def recovery_draft_guard(self):
        """与受控连接配置写入及角色修改互斥，覆盖最终本地事务。"""
        path=self.root/'reader-setup.lock'
        try:fd=os.open(path,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
        except OSError as error:raise ValueError('恢复草案连接锁不可用') from error
        try:
            def check():
                try:info=os.fstat(fd);named=path.lstat()
                except OSError as error:raise ValueError('恢复草案连接锁已变化') from error
                if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_nlink!=1 or info.st_mode&0o077 or (info.st_dev,info.st_ino)!=(named.st_dev,named.st_ino):raise ValueError('恢复草案连接锁身份无效')
            check()
            try:fcntl.flock(fd,fcntl.LOCK_SH|fcntl.LOCK_NB)
            except BlockingIOError as error:raise ValueError('连接配置正在调整，请稍后重试') from error
            check()
            with self._roles_lock, self.service._state_lock:yield check
        finally:os.close(fd)

    @contextmanager
    def recovery_control_guard(self):
        """固定协调控制配置、节点连接与角色；调用方必须先取得所需数据库事务。"""
        path=self.root/'control-setup.lock'
        try:fd=os.open(path,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
        except OSError as error:raise ValueError('恢复控制配置锁不可用') from error
        try:
            def check_control():
                try:info=os.fstat(fd);named=path.lstat()
                except OSError as error:raise ValueError('恢复控制配置锁已变化') from error
                if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_nlink!=1 or info.st_mode&0o077 or (info.st_dev,info.st_ino)!=(named.st_dev,named.st_ino):raise ValueError('恢复控制配置锁身份无效')
            check_control()
            try:fcntl.flock(fd,fcntl.LOCK_SH|fcntl.LOCK_NB)
            except BlockingIOError as error:raise ValueError('控制配置正在调整，请稍后重试') from error
            check_control()
            with self.recovery_draft_guard() as check_draft:
                def check():check_control();check_draft()
                check();yield check
        finally:os.close(fd)

    def serve_forever(self):
        self.worker.start()
        self.alert_worker.start()
        self.schedule_worker.start()
        self.maintenance_worker.start()
        self.ingress_worker.start()
        for worker in self.download_workers.values():worker.start()
        self.server.serve_forever(poll_interval=.1)

    def schedule_roles(self):
        with self._roles_lock:return {'uid:'+str(uid):role for uid,role in self.roles.items() if type(uid) is int and uid>=0}

    def download_health(self):
        nodes={str(node):dict(self.download_worker_states[node],alive=worker.is_alive()) for node,worker in self.download_workers.items()}
        status='degraded' if any(state['status']=='degraded' for state in nodes.values()) else 'starting' if any(state['status']=='starting' for state in nodes.values()) else 'ready'
        return dict(status=status,alive=all(state['alive'] for state in nodes.values()),nodes=nodes)

    def work_downloads(self,node):
        cursor=None;reconciled_at=0
        while not self.stopping.is_set():
            try:
                self.service.download_store.retry_finished_calls()
                if self.service.download_transport is not None:
                    if time.monotonic()-reconciled_at>=3:
                        for task_id in self.service.download_store.pending_downloads(node=node):
                            if self.stopping.is_set():break
                            self.download_worker_states[node]={'status':'ready','at':time.time(),'active_task_id':task_id}
                            self.service.downloads.reconcile(task_id,stopping=self.stopping)
                        reconciled_at=time.monotonic()
                    batch=self.service.download_store.queued_downloads(after=cursor,node=node)
                    if not batch:cursor=None
                    for task in batch:
                        if self.stopping.is_set():break
                        self.download_worker_states[node]={'status':'ready','at':time.time(),'active_task_id':task['id']}
                        cursor=(task['created_at'],task['id']);self.service.downloads.run(task['id'],stopping=self.stopping)
                pending=self.service.download_store.pending_finished_count()
                self.download_worker_states[node]={'status':'degraded' if pending else 'ready','at':time.time(),'pending_call_finishes':pending}
            except Exception:
                self.download_worker_states[node]={'status':'degraded','at':time.time(),'message':'下载后台核对未完成，保留原请求和资源锁'}
                print('下载后台发生异常，请核对原任务记录',file=sys.stderr,flush=True)
            self.service.download_wakeup.wait(.2);self.service.download_wakeup.clear()

    def require_schedule_admission(self, task_id, *, completion_only=False):
        reason=self.service.scheduled_task_rejection(task_id,self.schedule_roles,completion_only=True) if completion_only else self.service.scheduled_task_rejection(task_id,self.schedule_roles)
        if reason: raise ValueError('预约执行检查未通过（'+reason+'），未执行')

    def work_schedules(self):
        while not self.stopping.is_set():
            try:
                summary=self.service.poll_schedules(self.schedule_roles)
                self.schedule_worker_state=dict(summary,status='ready',at=time.time())
            except Exception:
                self.schedule_worker_state={'status':'degraded','at':time.time(),'message':'预约判定或持久入队未完成，请核对记录'}
                print('预约调度发生异常，请核对原预约记录',file=sys.stderr,flush=True)
            self.service.schedule_wakeup.wait(1)
            self.service.schedule_wakeup.clear()

    def work_alerts(self):
        while not self.stopping.is_set():
            try:
                summary = self.service.poll_alerts()
                self.alert_worker_state = dict(summary, status='ready', at=time.time())
            except Exception:
                self.alert_worker_state = {'status': 'degraded', 'at': time.time(), 'message': '告警采集或持久判定未完成，稍后重试'}
                print('告警后台发生异常，请核对告警监控状态', file=sys.stderr, flush=True)
            self.service.alert_wakeup.wait(10)
            self.service.alert_wakeup.clear()

    def work_maintenance(self):
        cursor=None;seen={};completion_seen={};observed_at=0
        while not self.stopping.is_set():
            try:
                if self.service.read_only or self.service.power_transport is None or self.service.preparation_transport is None:
                    self.maintenance_worker_state=dict(status='unavailable',at=time.time())
                else:
                    self.maintenance_worker_state=dict(status='ready',at=time.time())
                    for task_id,request in self.service.maintenance_store.pending_cancellations():
                        if self.stopping.is_set():break
                        if seen.get(task_id)==request['request_id']:continue
                        seen[task_id]=request['request_id']
                        try:self.service.maintenance_jobs.cancel(task_id,request['actor'],request_id=request['request_id'])
                        except Exception:
                            self.service.maintenance_store.note(task_id,'原维护取消未完成，保留原意图和锁；可查询后显式再次取消')
                    if self.service.completion_recovery_enabled:
                        now=time.monotonic();completion_seen={key:when for key,when in completion_seen.items() if now-when<120}
                        for request in self.service.maintenance_store.pending_completion_intents():
                            if self.stopping.is_set():break
                            if now-completion_seen.get(request['id'],-1e9)<5:continue
                            completion_seen[request['id']]=now
                            try:self.service.maintenance_jobs.send_power_completion(request['actor'],request['request_key'])
                            except Exception:
                                self.service.maintenance_store.note(request['parent_task_id'],'原电源收尾未确认，保留任务锁；已领取的请求只可查询')
                    batch=self.service.tasks.list(status='queued',after=cursor)
                    if not batch:cursor=None
                    for task in batch:
                        if self.stopping.is_set():break
                        cursor=(task['created_at'],task['id'])
                        if task['action']!=MAINTENANCE_ACTION:continue
                        self.maintenance_worker_state=dict(status='ready',at=time.time(),active_task_id=task['id'])
                        try:self.service.maintenance_jobs.execute(task['id'])
                        except Exception:
                            if not self.service.tasks.fail_if_queued(task['id'],'原维护执行前检查未通过，未发送节点动作；须重新预检查'):
                                self.service.maintenance_store.note(task['id'],'原维护未完成，保留原步骤与资源锁，不重发设备动作')
                    if time.monotonic()-observed_at>=3:
                        deadline=time.monotonic()+2
                        def interrupted():return self.stopping.is_set() or any(seen.get(task_id)!=request['request_id'] for task_id,request in self.service.maintenance_store.pending_cancellations())
                        for task_id in self.service.maintenance_store.pending_observations():
                            if interrupted():break
                            try:report=self.service.maintenance_jobs.reconcile(task_id,deadline=deadline,interrupt=interrupted)
                            except Exception:
                                if interrupted():break
                                raise
                            if interrupted():break
                            self.service.maintenance_store.record_observation(task_id,report,source=self.service.maintenance_jobs.evidence_source)
                        observed_at=time.monotonic()
                    self.maintenance_worker_state=dict(status='ready',at=time.time())
            except Exception:
                self.maintenance_worker_state=dict(status='degraded',at=time.time(),message='维护后台核对未完成，原意图和锁保留')
                print('维护后台发生异常，请核对原任务记录',file=sys.stderr,flush=True)
            self.service.maintenance_wakeup.wait(.2);self.service.maintenance_wakeup.clear()

    def work_ingress(self):
        cursor=None;observed_cursor=None;observed_at=0
        while not self.stopping.is_set():
            try:
                if self.service.read_only or self.service.ingress_transport is None:
                    self.ingress_worker_state=dict(status='unavailable',at=time.time())
                else:
                    self.ingress_worker_state=dict(status='ready',at=time.time());jobs=self.service.ingress_jobs(stopping=self.stopping.is_set)
                    batch=self.service.ingress_store.ingress_candidates(after=cursor)
                    if not batch:cursor=None
                    for task in batch:
                        if self.stopping.is_set():break
                        cursor=(task['created_at'],task['id']);self.ingress_worker_state=dict(status='ready',at=time.time(),active_task_id=task['id'])
                        try:(jobs.run if task['action']==INGRESS_ACTIONS[0] else jobs.run_successor if task['action']==INGRESS_RESERVED_ACTIONS[-1] else jobs.run_recovery)(task['id'])
                        except Exception:print('入口迁移执行或原回执未确认，保留原任务记录',file=sys.stderr,flush=True)
                    # 每轮至多观察一项；新排队任务优先，旧原任务已有恢复申请时不另行完成。
                    if not self.stopping.is_set() and time.monotonic()-observed_at>=3:
                        pending=self.service.ingress_store.ingress_candidates(pending=True,after=observed_cursor)
                        if not pending:observed_cursor=None
                        else:
                            task=pending[0];observed_cursor=(task['created_at'],task['id']);self.ingress_worker_state=dict(status='ready',at=time.time(),active_task_id=task['id'])
                            try:(jobs.reconcile if task['action']==INGRESS_ACTIONS[0] else jobs.reconcile_successor if task['action']==INGRESS_RESERVED_ACTIONS[-1] else jobs.reconcile_recovery)(task['id'])
                            except Exception:print('入口迁移原状态查询未确认，未重发写命令',file=sys.stderr,flush=True)
                        observed_at=time.monotonic()
                    self.ingress_worker_state=dict(status='ready',at=time.time())
            except Exception:
                self.ingress_worker_state=dict(status='degraded',at=time.time(),message='入口迁移后台未完成核对，原意图和影响锁保持')
                print('入口迁移后台发生异常，请核对原任务',file=sys.stderr,flush=True)
            self.service.ingress_wakeup.wait(.2);self.service.ingress_wakeup.clear()

    def work(self):
        cursor = None
        reconciled_at = 0
        while not self.stopping.is_set():
            try:
                for task_id in list(self.pending_storage_cleanup):
                    if self.service.tasks.get(task_id)['status']!='queued':self.service.storage_jobs.settle(task_id)
                    self.pending_storage_cleanup.discard(task_id)
                for task_id in list(self.pending_backup_cleanup):
                    self.service.backup_store.fail(task_id)
                    self.pending_backup_cleanup.discard(task_id)
                # 仅补记已停止的写入执行，不重跑节点动作，也不释放其资源锁。
                for task_id in list(self.pending_write_attention):
                    self.service.tasks.mark_unfinished_write(task_id)
                    self.pending_write_attention.discard(task_id)
                for task_id in list(self.pending_file_attention):
                    task = self.service.tasks.get(task_id)
                    if task['status'] not in ('failed', 'cancelled', 'succeeded', 'needs_attention'):
                        self.service.file_check_store.finish_check(task_id, 'needs_attention', '文件工作线程中断，等待确认远端读取已结束')
                    self.pending_file_attention.discard(task_id)
                if time.monotonic() - reconciled_at >= 3:
                    self.service.file_checks.reconcile()
                    self.service.recipe_runtimes.reconcile()
                    self.service.model_validations.reconcile()
                    reconciled_at = time.monotonic()
                # 这里只重试已结束只读调用的落库清理，不重新执行采样或核对其他活动操作。
                for task_id in list(self.pending_inspection_cleanup):
                    task = self.service.tasks.get(task_id)
                    if task['status'] == 'queued' and task['action'] == 'assess_recipe':
                        self.service.tasks.fail_if_queued(task_id,'配方平台检查未能开始，没有发布验证结论')
                    elif task['status'] not in ('failed', 'cancelled', 'succeeded'):
                        self.service.tasks.fail_inspection(task_id)
                    self.pending_inspection_cleanup.discard(task_id)
                batch = self.service.tasks.list(status='queued', after=cursor,exclude_actions=(MAINTENANCE_ACTION,*INGRESS_RESERVED_ACTIONS))
                if not batch:
                    cursor = None
                self.worker_state = {'status': 'ready', 'at': time.time()}
            except (sqlite3.Error, OSError):
                self.worker_state = {'status': 'degraded', 'at': time.time(), 'message': '管理数据库暂不可用，稍后重试'}
                self.stopping.wait(.5)
                continue
            for task in batch:
                if self.stopping.is_set():
                    break
                cursor = (task['created_at'], task['id'])
                try:
                    scheduled=self.service.schedules.has_task(task['id'])
                    published=None
                    if scheduled and task['action']=='create_backup':
                        try:published=self.service.backup_jobs.published(task['id'])
                        except (ValueError,OSError):
                            self.service.tasks.fail_if_queued(task['id'],'原预约归档不可核验，未重新复制')
                            continue
                    rejection=self.service.scheduled_task_rejection(task['id'],self.schedule_roles,completion_only=True) if published is not None else self.service.scheduled_task_rejection(task['id'],self.schedule_roles)
                    if rejection:
                        self.service.tasks.fail_if_queued(task['id'],'预约执行检查未通过（'+rejection+'），未执行')
                        continue
                    admission=(lambda original=task['id'],completion=published is not None:self.require_schedule_admission(original,completion_only=completion)) if scheduled else None
                    if task['action'] in ('create_backup','verify_backup'):
                        self.service.backup_jobs.run(task['id'],lambda actor:{'role':self.schedule_roles().get(actor),'read_only':self.service.read_only},before_effect=admission,published=published)
                    elif task['action']=='download_model':continue
                    elif task['action']=='cleanup_backup':
                        self.service.storage_jobs.run(task['id'],lambda actor:{'role':self.schedule_roles().get(actor),'read_only':self.service.read_only})
                    elif task['action'] == 'inspect':
                        if admission is None: self.inspect(task['id'])
                        else: self.inspect(task['id'],before_collection=admission)
                    elif task['action'] == 'verify_model_files':
                        self.service.file_checks.run(task['id'])
                    elif task['action'] == 'assess_recipe':
                        self.service.recipe_assessments.run(task['id'])
                    elif task['action'] == 'verify_recipe_runtime':
                        self.service.recipe_runtimes.run(task['id'])
                    elif task['action']=='verify_recipe_model':self.service.model_validations.run(task['id'])
                    elif task['action'] == 'apply_mode' and self.service.execute_modes:
                        try:
                            adapter = self.service.mode_adapter_factory(task['id'])
                        except (ValueError, NotImplementedError) as exc:
                            self.service.tasks.fail_if_queued(task['id'], '执行适配器配置未通过：' + str(exc))
                            continue
                        executor=ModeExecutor(self.service.tasks,self.service.modes,adapter)
                        if admission is None: executor.run(task['id'])
                        else: executor.run(task['id'],before_mutation=admission)
                    else:
                        self.service.tasks.fail_if_queued(task['id'], '该任务能力未接管，未执行')
                except ValueError:
                    if task['action']=='cleanup_backup':self.pending_storage_cleanup.add(task['id'])
                    if task['action'] in ('create_backup','verify_backup'):self.pending_backup_cleanup.add(task['id'])
                    if task['action'] in ('verify_recipe_runtime','verify_recipe_model'): self.pending_write_attention.add(task['id'])
                    if task['action'] == 'verify_model_files': self.pending_file_attention.add(task['id'])
                    if task['action'] == 'assess_recipe': self.pending_inspection_cleanup.add(task['id'])
                    # 排他冲突或取消竞态交给下一轮重新核对。
                    continue
                except Exception:
                    if task['action']=='cleanup_backup':self.pending_storage_cleanup.add(task['id'])
                    if task['action'] in ('create_backup','verify_backup'):self.pending_backup_cleanup.add(task['id'])
                    if task['action'] in ('apply_mode','verify_recipe_runtime','verify_recipe_model'): self.pending_write_attention.add(task['id'])
                    if task['action'] == 'verify_model_files': self.pending_file_attention.add(task['id'])
                    if task['action'] == 'assess_recipe': self.pending_inspection_cleanup.add(task['id'])
                    print('后台任务发生异常，请按任务记录核对', file=sys.stderr, flush=True)
            self.stopping.wait(.2)

    def inspect(self, task_id, *, before_collection=None):
        tasks = self.service.tasks
        tasks.claim(task_id, ['controller:inspection'])
        try:
            tasks.transition(task_id, 'running', '读取管理节点只读环境与资源')
            if before_collection is not None:
                try: before_collection()
                except ValueError as exc:
                    tasks.progress(task_id,str(exc))
                    raise
            result = self.service.inspector()
            tasks.checkpoint(task_id, 'inspection', result)
            tasks.transition(task_id, 'verifying', '只读诊断结果已保存')
            tasks.transition(task_id, 'succeeded', '只读诊断任务完成')
        except Exception:
            self.pending_inspection_cleanup.add(task_id)
            tasks.fail_inspection(task_id)
            self.pending_inspection_cleanup.discard(task_id)

    def shutdown(self):
        if self._closed:
            return
        self.stopping.set()
        self.service.alert_wakeup.set()
        self.service.schedule_wakeup.set()
        self.service.download_wakeup.set()
        self.service.maintenance_wakeup.set()
        self.service.ingress_wakeup.set()
        self.server.shutdown()
        self.worker.join(timeout=10)
        self.alert_worker.join(timeout=15)
        self.schedule_worker.join(timeout=10)
        self.maintenance_worker.join(timeout=70)
        self.ingress_worker.join(timeout=35)
        for worker in self.download_workers.values():worker.join(timeout=15)
        if self.worker.is_alive() or self.alert_worker.is_alive() or self.schedule_worker.is_alive() or self.maintenance_worker.is_alive() or self.ingress_worker.is_alive() or any(worker.is_alive() for worker in self.download_workers.values()):
            raise RuntimeError('后台任务尚未结束，保留服务锁等待进程退出')
        self.server.server_close()
        self.path.unlink(missing_ok=True)
        self.lock.close()
        self._closed = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', type=Path, default=Path.home() / '.local/state/sparkmanager')
    parser.add_argument('--read-only', action='store_true')
    args = parser.parse_args()
    args.data_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    def create_service():
        service = RPCService(args.data_dir, read_only=args.read_only)
        configure_execution(service, args.data_dir)
        configure_runtime_transport(service, args.data_dir)
        configure_model_transport(service, args.data_dir)
        configure_download_transport(service,args.data_dir)
        configure_power_transport(service,args.data_dir)
        configure_maintenance_transport(service,args.data_dir)
        configure_ingress_transport(service,args.data_dir)
        return service
    server = ControllerServer(args.data_dir, service_factory=create_service)
    service = server.service
    stopped = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stopped.set())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    print('Spark 管理服务已启动；' + service.control_message, flush=True)
    try:
        stopped.wait()
    finally:
        server.shutdown(); thread.join()


if __name__ == '__main__':
    main()
