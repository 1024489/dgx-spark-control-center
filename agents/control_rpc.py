"""独立的固定控制入口，默认关闭；只读入口不能调用本模块。"""
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from core.database import Database, canonical
from .writer_guard import current_owner, render_wrapper, ingress_migration_pending

SCHEMA = '''CREATE TABLE IF NOT EXISTS node_actions(
action_id TEXT PRIMARY KEY,request TEXT NOT NULL,status TEXT NOT NULL,result TEXT);
CREATE TABLE IF NOT EXISTS power_completions(action_id TEXT PRIMARY KEY REFERENCES node_actions(action_id),request TEXT NOT NULL,result TEXT NOT NULL);'''


def identity(value):
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', value) is not None


def require_downloads_settled(db,allow=None):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='download_requests'").fetchone() is not None:
        if db.execute("SELECT 1 FROM node_actions n JOIN download_requests d ON d.action_id=n.action_id WHERE n.status IS NOT 'succeeded' AND (? IS NULL OR n.action_id<>?) LIMIT 1",(allow,allow)).fetchone():raise ValueError('节点原下载任务尚未确认，拒绝其他变更')


def require_power_settled(db,allow=None):
    for row in db.execute("SELECT action_id,request FROM node_actions WHERE status IS NOT 'succeeded'"):
        if row[0]!=allow and json.loads(row[1]).get('kind') in ('power.schedule','maintenance.prepare'):raise ValueError('原电源安排或维护步骤尚未收尾，拒绝新增负载')


class ControlNode:
    def __init__(self, policy, state_dir, runner=subprocess.run, state_reader=None):
        expected = {'version', 'node_id', 'role', 'legacy_root', 'files', 'manifest_sha256', 'generation', 'enabled'}
        if not isinstance(policy, dict) or not expected<=set(policy) or set(policy)-expected-{'downloads','power'} or type(policy['version']) is not int or policy['version'] != 1:
            raise ValueError('控制策略字段或版本无效')
        if not identity(policy['node_id']) or not identity(policy['generation']) or policy['role'] not in ('head', 'worker', 'business') or type(policy['enabled']) is not bool:
            raise ValueError('控制策略身份、角色或开关无效')
        if not isinstance(policy['legacy_root'], str) or not Path(policy['legacy_root']).is_absolute() or any(ord(c) < 32 for c in policy['legacy_root']):
            raise ValueError('固定控制目录无效')
        required = {'dify_agent.py'} if policy['role'] == 'business' else {'remote_agent.py', 'resources.py', 'production_routes.py', 'power_control.py'}
        files = policy['files']
        if not isinstance(files, dict) or not required <= set(files) or not all(isinstance(name, str) and re.fullmatch(r'[a-z_]+\.py', name) and isinstance(digest, str) and re.fullmatch(r'[0-9a-f]{64}', digest) for name, digest in files.items()) or not isinstance(policy['manifest_sha256'], str) or not re.fullmatch(r'[0-9a-f]{64}', policy['manifest_sha256']):
            raise ValueError('固定控制源码或部署清单身份无效')
        self.policy = dict(policy); self.root = Path(policy['legacy_root']); self.state_dir = Path(state_dir)
        self.component_root=Path(__file__).resolve().parents[1]
        if 'downloads' in policy:
            from .download_control import validate_policy
            validate_policy(policy['downloads'])
        if 'power' in policy:
            from .power_control import validate_policy
            validate_policy(policy['power'])
        self.runner = runner; self.state_reader = state_reader or self.legacy_state

    def power_identity(self, expected):
        from .power_control import helper_identity
        return helper_identity(expected)

    def power_state(self):
        from .power_control import state
        return state(self)

    def journal(self):
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        stat = self.state_dir.stat()
        if self.state_dir.is_symlink() or stat.st_uid != os.geteuid() or stat.st_mode & 0o077:
            raise ValueError('节点动作记录目录必须私有且归当前账号所有')
        return Database(self.state_dir / 'actions.sqlite', SCHEMA)

    def check_pins(self):
        for name, digest in dict(self.policy['files'], **{'manifest.json': self.policy['manifest_sha256']}).items():
            path = self.root / name
            if path.is_symlink() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                raise ValueError('既有源码或部署清单有变化，拒绝控制')

    def writer_state(self):
        try:
            owner = current_owner(self.state_dir, self.policy['node_id'])
            script, implementation = ('dify_agent.py', 'spark_legacy_dify.py') if self.policy['role'] == 'business' else ('remote_agent.py', 'spark_legacy_remote.py')
            helper = Path(__file__).with_name('writer_guard.py')
            wrapper = render_wrapper(self.policy['role'], self.policy['node_id'], self.policy['files'][implementation], hashlib.sha256(helper.read_bytes()).hexdigest())
            if owner['generation'] != self.policy['generation'] or hashlib.sha256(wrapper.encode()).hexdigest() != self.policy['files'][script]:
                raise ValueError('固定入口尚未绑定当前控制权保护')
            return {'prepared': True, 'owner': owner['owner'], 'generation': owner['generation']}
        except (OSError, ValueError, KeyError, TypeError):
            return {'prepared': False, 'owner': None, 'generation': None}

    def require_writer(self):
        if ingress_migration_pending(self.state_dir):raise ValueError('入口迁移尚未确认，普通写操作保持关闭')
        state = self.writer_state()
        if state['prepared'] is not True or state['owner'] != 'manager':
            raise ValueError('固定入口尚未准备或未交接给管理服务')

    def allowed(self, operation, target):
        role = self.policy['role']
        if role == 'business': return operation in ('block', 'open', 'probe-qwen', 'probe-deepseek') and target == ''
        if operation in ('block', 'open'): return target in (('qwen', 'deepseek', 'all') if role == 'head' else ('all',))
        if operation == 'route': return role == 'head' and target in ('head', 'production')
        if operation in ('start', 'stop'): return target in (('qwen', 'deepseek') if role == 'head' else ('qwen', 'deepseek', 'embedding', 'video'))
        if operation == 'probe': return target in (('qwen', 'deepseek') if role == 'head' else ('qwen', 'embedding'))
        return False

    def invoke(self, operation, target=''):
        self.check_pins()
        script = 'dify_agent.py' if self.policy['role'] == 'business' else 'remote_agent.py'
        timeout = 3700 if operation == 'route' else (300 if operation.startswith('probe-') else (180 if operation == 'probe' else (120 if operation in ('start', 'stop') else 30)))
        command = [sys.executable, '-B', str(self.root / script), operation] + ([target] if target else [])
        environment = {key: os.environ[key] for key in ('HOME', 'PATH', 'USER', 'LOGNAME', 'XDG_RUNTIME_DIR', 'DBUS_SESSION_BUS_ADDRESS', 'LANG', 'LC_ALL') if key in os.environ}
        environment['SPARK_MANAGER_GENERATION'] = self.policy['generation']
        result = self.runner(command, capture_output=True, text=True, timeout=timeout, env=environment)
        if result.returncode or len(result.stdout.encode()) > 4 * 1024 * 1024: raise ValueError('固定操作未确认')
        value = json.loads(result.stdout)
        if not isinstance(value, dict) or 'error' in value: raise ValueError('固定操作返回无效')
        return value

    def legacy_state(self):
        raw = self.invoke('state' if self.policy['role'] == 'business' else 'status')
        if self.policy['role'] == 'business': return {'boot_id': raw.get('boot_id'), 'blocked': raw.get('blocked')}
        resources = raw.get('resources')
        if not isinstance(resources, dict): raise ValueError('节点资源状态结构无效')
        if self.policy['role'] == 'worker':
            video = raw.get('video')
            if not isinstance(video, dict): raise ValueError('视频入口状态结构无效')
            blocked = video.get('blocked')
        else:
            gates = raw.get('gates')
            if not isinstance(gates, dict) or set(gates) != {'qwen', 'deepseek'} or any(value not in ('open', 'blocked') for value in gates.values()):
                raise ValueError('模型入口状态结构无效')
            blocked = all(value == 'blocked' for value in gates.values())
        return {'boot_id': resources.get('boot_id'), 'blocked': blocked, 'route': raw.get('route')}

    def current_state(self):
        value = self.state_reader()
        if not isinstance(value, dict) or not isinstance(value.get('boot_id'), str) or not value['boot_id'] or type(value.get('blocked')) is not bool:
            raise ValueError('节点启动身份或入口状态无效')
        return value

    def validate_params(self, params, receipt=False):
        required = {'node_id', 'generation', 'task_id', 'action_id'}
        if not receipt: required |= {'operation', 'target', 'expected_boot', 'require_blocked'}
        if not isinstance(params, dict) or set(params) != required or any(not identity(params.get(key)) for key in ('node_id', 'generation', 'task_id', 'action_id')):
            raise ValueError('节点动作字段无效')
        if params['node_id'] != self.policy['node_id'] or params['generation'] != self.policy['generation']:
            raise ValueError('节点身份或控制权版本不匹配')
        if receipt: return
        operation, target = params['operation'], params['target']
        if not isinstance(operation, str) or not isinstance(target, str) or not self.allowed(operation, target): raise ValueError('该角色没有此固定操作能力')
        if type(params['require_blocked']) is not bool: raise ValueError('入口前置条件无效')
        if operation != 'block' and (not isinstance(params['expected_boot'], str) or not params['expected_boot'] or len(params['expected_boot']) > 128):
            raise ValueError('该动作必须绑定预期启动身份')
        if operation not in ('block', 'open') and params['require_blocked'] is not True:
            raise ValueError('服务动作必须要求入口保持暂停')

    def normalise(self, operation, target, value):
        if operation.startswith('probe-'):
            if value.get('passed') is not True: raise ValueError('提供商验证未通过')
            return {'passed': True}
        if operation == 'route':
            if value.get('ok') is not True or value.get('mode') != target or value.get('old_connections_drained') is not True: raise ValueError('路由重载或旧连接排空未确认')
            return {'ok': True, 'mode': target, 'old_connections_drained': True}
        if self.policy['role'] == 'business' and operation in ('block', 'open'):
            if value.get('blocked') is not (operation == 'block'): raise ValueError('业务保护未确认')
        elif value.get('ok') is not True: raise ValueError('固定动作未通过')
        return {'ok': True}

    def perform(self, params):
        operation, target = params['operation'], params['target']
        expected = params['expected_boot']
        if expected is not None or params['require_blocked']:
            before = self.current_state()
            if expected is not None and before.get('boot_id') != expected: raise ValueError('节点启动身份变化，未执行动作')
            if params['require_blocked'] and before.get('blocked') is not True: raise ValueError('节点入口未保持暂停，未执行动作')
        value = self.normalise(operation, target, self.invoke(operation, target))
        if expected is not None:
            after = self.current_state()
            if after['boot_id'] != expected: raise ValueError('动作后的启动身份未确认')
            if operation == 'route':
                route = after.get('route')
                if not isinstance(route, dict) or route.get('verified') is not True or route.get('mode') != target:
                    raise ValueError('路由状态回读未通过')
                value['verified'] = True
        return value

    def close_after_uncertain(self, operation):
        if operation != 'open': return None
        try:
            self.check_pins()
            target = '' if self.policy['role'] == 'business' else 'all'
            self.normalise('block', target, self.invoke('block', target))
            return self.current_state()['blocked'] is True
        except Exception:
            # 明确返回未确认，交给协调器保留锁并核查，不能伪装入口已经关闭。
            return False

    def action(self, params):
        self.validate_params(params)
        if self.policy['enabled'] is not True: raise ValueError('节点控制能力尚未启用')
        self.check_pins(); store = self.journal(); lock_path = self.state_dir / 'operation.lock'
        if lock_path.is_symlink(): raise ValueError('节点动作锁无效')
        descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            try: fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc: raise ValueError('节点已有动作尚未结束') from exc
            with store.connect(write=True) as db:
                row = db.execute('SELECT * FROM node_actions WHERE action_id=?', (params['action_id'],)).fetchone()
                if row:
                    if row['request'] != canonical(params): raise ValueError('节点动作幂等键已被其他参数使用')
                    if row['result'] is None: return {'ok': False, 'error': {'code': 'needs_attention', 'message': '上次动作中断或回执未落库，未重复执行'}}
                    return json.loads(row['result'])
                self.require_writer()
                if params['operation'] not in ('block','stop'):require_downloads_settled(db)
                if params['operation'] not in ('block','stop'):require_power_settled(db)
                if params['operation'] not in ('block','stop') and ((self.state_dir/'runtime').exists() or (self.state_dir/'runtime').is_symlink()):
                    from .runtime_sandbox import require_settled
                    require_settled(self.state_dir/'runtime')
                db.execute('INSERT INTO node_actions VALUES (?,?,?,?)', (params['action_id'], canonical(params), 'running', None))
            try:
                result = {'ok': True, 'result': self.perform(params)}; status = 'succeeded'
            except Exception:
                closed = self.close_after_uncertain(params['operation'])
                result = {'ok': False, 'error': {'code': 'operation_unconfirmed', 'message': '固定动作未确认，需要重新采样；未重复执行'}, 'entry_close_confirmed': closed}; status = 'unconfirmed'
            try:
                with store.connect(write=True) as db:
                    db.execute('UPDATE node_actions SET status=?,result=? WHERE action_id=?', (status, canonical(result), params['action_id']))
            except Exception:
                closed = self.close_after_uncertain(params['operation'])
                return {'ok': False, 'error': {'code': 'receipt_unconfirmed', 'message': '动作回执保存未确认，保留未完成记录且不重复执行'}, 'entry_close_confirmed': closed}
            return result
        finally: os.close(descriptor)

    def receipt(self, params):
        self.validate_params(params, receipt=True)
        with self.journal().connect() as db:
            row = db.execute('SELECT * FROM node_actions WHERE action_id=?', (params['action_id'],)).fetchone()
            if row is None or any(json.loads(row['request'])[key] != params[key] for key in ('node_id', 'generation', 'task_id')):
                raise ValueError('节点动作回执不存在或身份、任务不匹配')
            return {'action_id': params['action_id'], 'status': row['status'], 'response': json.loads(row['result']) if row['result'] else None}

    def handle(self, request):
        request_id = request.get('id') if isinstance(request, dict) else None
        try:
            if not isinstance(request, dict) or set(request) != {'version', 'id', 'method', 'params'} or type(request['version']) is not int or request['version'] != 1 or not isinstance(request_id, str) or not 1 <= len(request_id) <= 100:
                raise ValueError('节点控制协议无效')
            if request['method'] == 'capabilities' and request['params'] == {}:
                self.check_pins()
                manifest = Path(__file__).resolve().parents[1] / 'release.json'
                component = json.loads(manifest.read_text()) if manifest.is_file() else {}
                runtime_supported = self.policy['role'] in ('head', 'worker') and Path(__file__).with_name('runtime_control.py').is_file()
                model_supported = self.policy['role'] == 'worker' and Path(__file__).with_name('model_control.py').is_file()
                download_supported=self.policy['role'] in ('head','worker') and Path(__file__).with_name('download_control.py').is_file()
                power_supported=self.policy['role'] in ('head','worker') and Path(__file__).with_name('power_control.py').is_file()
                maintenance_supported=self.policy['role'] in ('head','worker') and Path(__file__).with_name('maintenance_control.py').is_file()
                recovery_supported=Path(__file__).with_name('maintenance_recovery.py').is_file()
                if recovery_supported:
                    from . import maintenance_recovery
                    recovery_protocol=getattr(maintenance_recovery,'RECOVERY_INTERLOCK_PROTOCOL',None)
                    recovery_protocol=recovery_protocol if type(recovery_protocol) is int and recovery_protocol==1 else None
                else:recovery_protocol=None
                if power_supported:
                    from . import power_control
                    fence=getattr(power_control,'POWER_COMPLETION_CANCEL_FENCE',None)
                    fence=fence if type(fence) is int and fence==1 else None
                else:fence=None
                ingress_supported=self.policy['role']=='head' and Path(__file__).with_name('ingress_control.py').is_file()
                writer = self.writer_state()
                result = {'ok': True, 'result': {'node_id': self.policy['node_id'], 'role': self.policy['role'], 'enabled': self.policy['enabled'], 'generation': self.policy['generation'],
                                                  'component_digest': component.get('digest'), 'component_version': component.get('version'), 'writer': writer,
                                                  'ingress_precheck_protocol':1 if ingress_supported else None,'ingress_precheck':ingress_supported,'ingress_migration':False,
                                                  'power_protocol':1 if power_supported else None,'power_maintenance':power_supported and self.policy['enabled'] and self.policy.get('power',{}).get('enabled') is True and writer.get('prepared') is True and writer.get('owner')=='manager',
                                                  'power_completion_protocol':1 if power_supported else None,'power_completion_cancel_fence':fence,'power_completion':power_supported and self.policy['enabled'] and writer==dict(prepared=True,owner='manager',generation=self.policy['generation']),
                                                  'maintenance_protocol':1 if maintenance_supported else None,'maintenance_preparation':maintenance_supported and self.policy['enabled'] and self.policy.get('power',{}).get('enabled') is True and writer==dict(prepared=True,owner='manager',generation=self.policy['generation']),
                                                  'maintenance_recovery_interlock_protocol':recovery_protocol,'maintenance_recovery_interlocks':recovery_protocol==1 and self.policy['enabled'] and writer==dict(prepared=True,owner='manager',generation=self.policy['generation']),
                                                  'runtime_probe_protocol': 1 if runtime_supported else None,
                                                  'runtime_probes': runtime_supported and self.policy['enabled'] and writer.get('prepared') is True and writer.get('owner') == 'manager',
                                                  'model_probe_protocol': 1 if model_supported else None, 'model_validation_bindings': ['qwen'] if model_supported else [],
                                                  'model_probes': model_supported and self.policy['enabled'] and writer.get('prepared') is True and writer.get('owner') == 'manager',
                                                  'download_protocol':1 if download_supported else None,'download_roots':sorted(self.policy.get('downloads',{}).get('roots',{})),'download_features':['catalog','verify','close','ordered_reports','resume_cas'] if download_supported else [],
                                                  'downloads':download_supported and self.policy['enabled'] and self.policy.get('downloads',{}).get('enabled') is True and writer.get('prepared') is True and writer.get('owner')=='manager'}}
            elif request['method'] == 'action': result = self.action(request['params'])
            elif request['method'] == 'receipt': result = {'ok': True, 'result': self.receipt(request['params'])}
            elif request['method']=='power.describe' and request['params']=={}:
                from .power_control import describe
                result=describe(self)
            elif request['method']=='ingress.describe' and request['params']=={}:
                from .ingress_control import describe
                result=describe(self)
            elif request['method'] in ('ingress.migration.prepare','ingress.migration.apply','ingress.migration.rollback','ingress.migration.status','ingress.migration.find','ingress.migration.fence'):
                from .ingress_migration import handle
                result=handle(self,request['method'],request['params'])
            elif request['method']=='maintenance.describe' and request['params']=={}:
                from .maintenance_control import describe
                result=describe(self)
            elif request['method']=='maintenance.prepare':
                from .maintenance_control import run
                result=run(self,request['params'])
            elif request['method']=='maintenance.status':
                from .maintenance_control import status
                result=status(self,request['params'])
            elif request['method']=='maintenance.recovery.interlocks':
                from .maintenance_recovery import inspect_original_interlocks
                result=dict(ok=True,result=inspect_original_interlocks(self,request['params']))
            elif request['method']=='power.schedule':
                from .power_control import schedule
                result=schedule(self,request['params'])
            elif request['method'] in ('power.status','power.cancel'):
                from .power_control import reference
                result=reference(self,request['params'],cancel=request['method']=='power.cancel')
            elif request['method']=='power.complete':
                from .power_control import complete
                result=complete(self,request['params'])
            elif request['method']=='power.completion':
                from .power_control import completion
                result=completion(self,request['params'])
            elif request['method'] in ('runtime.probe', 'runtime.recover'):
                from .runtime_control import run
                result = run(self, request['params'], recover=request['method'] == 'runtime.recover')
            elif request['method'] in ('model.probe', 'model.recover'):
                from .model_control import run
                result = run(self, request['params'], recover=request['method'] == 'model.recover')
            elif request['method'] in ('download.run','download.resume'):
                from .download_control import run
                result=run(self,request['params'],resume=request['method']=='download.resume')
            elif request['method'] in ('download.status','download.signal'):
                from .download_control import reference
                result=reference(self,request['params'],signal=request['method']=='download.signal')
            elif request['method']=='download.describe' and request['params']=={}:
                from .download_control import describe
                result=describe(self)
            elif request['method']=='download.verify':
                from .download_control import verify
                result=verify(self,request['params'])
            elif request['method']=='download.close':
                from .download_control import close
                result=close(self,request['params'])
            else: raise ValueError('不支持的固定节点操作')
            return dict(result, version=1, id=request_id)
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
            return {'version': 1, 'id': request_id, 'ok': False, 'error': {'code': 'control_rejected', 'message': '固定控制请求、能力、身份或策略未通过'}}
        except Exception:
            return {'version': 1, 'id': request_id, 'ok': False, 'error': {'code': 'internal_error', 'message': '节点动作或回执保存异常，未自动重复执行'}}


def main():
    try:
        root = Path.home() / '.local/state/sparkmanager-control'; path = root / 'policy.json'
        if path.is_symlink() or path.stat().st_uid != os.geteuid() or path.stat().st_mode & 0o077: raise ValueError('控制策略权限无效')
        raw = sys.stdin.buffer.read(1024 * 1024 + 1)
        if not raw or len(raw) > 1024 * 1024: raise ValueError('节点请求超限')
        result = ControlNode(json.loads(path.read_text()), root).handle(json.loads(raw))
    except (OSError, ValueError, TypeError):
        result = {'version': 1, 'id': None, 'ok': False, 'error': {'code': 'unavailable', 'message': '独立节点控制入口未配置或请求无效'}}
    print(canonical(result))


if __name__ == '__main__': main()
