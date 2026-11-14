"""Node固定电源入口；先留意图，root辅助程序独立复核授权窗口。"""
import hashlib
import json
import math
import os
import re
import stat
import time
import uuid
from pathlib import Path

from core.database import canonical
from .runtime_control import operation_lock
from .runtime_sandbox import require_settled

POWER_COMPLETION_CANCEL_FENCE = 1
HELPER = Path('/usr/local/libexec/sparkmanager-power.py')
REFERENCES = {'node_id','generation','task_id','action_id'}
SCHEDULE = REFERENCES | {'action','expected_boot'}
RECEIPT = SCHEDULE | {'protocol_version','phase','unit','created_at','not_before','cancel_before','current_boot','execution_revoked','timer_stop_confirmed','power_confirmed','business_verified'}
DESCRIPTION = {'protocol_version','node_id','generation','allowed_uid','enabled','actions','reason','expires_at','sampled_at','boot_id','helper_sha256'}


def boot(value):
    return isinstance(value,str) and re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}',value) is not None


def number(value):
    return type(value) in (int,float) and 0 <= value <= 253402300799 and math.isfinite(value)


def validate_policy(value):
    if not isinstance(value,dict) or set(value)!={'enabled','helper_sha256'} or type(value['enabled']) is not bool or not isinstance(value['helper_sha256'],str) or re.fullmatch(r'[0-9a-f]{64}',value['helper_sha256']) is None:
        raise ValueError('电源控制只接受明确开关和已批准root程序摘要')


def helper_identity(expected):
    for path in (HELPER.parent,Path('/usr/local'),Path('/usr'),Path('/')):
        info=path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid!=0 or info.st_mode&0o022:raise ValueError('root电源程序目录身份不符')
    descriptor=os.open(HELPER,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    try:
        before=os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_uid!=0 or before.st_mode&0o022 or before.st_nlink!=1 or not before.st_mode&0o111 or before.st_size>200000:raise ValueError('root电源程序身份不符')
        source=os.read(descriptor,200001);after=os.fstat(descriptor);named=HELPER.lstat()
        identity=lambda item:(item.st_dev,item.st_ino,item.st_size,item.st_mtime_ns,item.st_ctime_ns)
        sha=hashlib.sha256(source).hexdigest()
        if identity(before)!=identity(after) or identity(after)!=identity(named) or len(source)!=before.st_size or sha!=expected:raise ValueError('root电源程序来源已变化')
        return dict(sha256=sha,device=before.st_dev,inode=before.st_ino)
    finally:os.close(descriptor)


def read_policy(node):
    path=node.state_dir/'policy.json';descriptor=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    try:
        before=os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_uid!=os.geteuid() or before.st_mode&0o077 or before.st_nlink!=1 or before.st_size>65536:raise ValueError('节点电源策略文件身份无效')
        raw=os.read(descriptor,65537);after=os.fstat(descriptor);named=path.lstat()
        identity=lambda item:(item.st_dev,item.st_ino,item.st_size,item.st_mtime_ns,item.st_ctime_ns)
        if identity(before)!=identity(after) or identity(after)!=identity(named) or len(raw)!=before.st_size:raise ValueError('节点策略读取期间变化')
        current=json.loads(raw)
        if canonical(current)!=canonical(node.policy):raise ValueError('节点控制策略已变化')
        return current
    finally:os.close(descriptor)


def state(node):
    raw=node.invoke('status');manifest=json.loads((node.root/'manifest.json').read_text());containers=raw.get('containers');engines=raw.get('engines')
    known=raw.get('role')==node.policy['role'] and manifest.get('role')==node.policy['role'] and raw.get('files_match') is True
    known=known and isinstance(containers,dict) and bool(containers) and isinstance(manifest.get('containers'),dict) and set(containers)==set(manifest['containers'])
    idle=known and all(isinstance(item,dict) and item.get('identity_matches') is True and item.get('running') is False for item in containers.values())
    idle=idle and isinstance(engines,dict) and all(isinstance(item,dict) and item.get('running') is False for item in engines.values())
    if node.policy['role']=='head':
        gates=raw.get('gates');blocked=isinstance(gates,dict) and set(gates)=={'qwen','deepseek'} and all(value=='blocked' for value in gates.values())
        # 停止的代理不能再docker exec读标记；仅以已登记且身份一致的停止入口补足证据。
        ingress={'spark-vllm-dify-proxy','spark-deepseek-dify-proxy','spark-production-router'}
        blocked=blocked or bool(idle and ingress<=set(containers))
    else:
        video=raw.get('video');blocked=isinstance(video,dict) and video.get('blocked') is True
        idle=idle and isinstance(video,dict) and video.get('active') is False and video.get('service_state')=='inactive' and not video.get('error')
    resources=raw.get('resources');current_boot=resources.get('boot_id') if isinstance(resources,dict) else None
    return dict(boot_id=current_boot,blocked=blocked,idle=bool(idle))


def validate(node,params,schedule=False):
    if node.policy['role'] not in ('head','worker') or not isinstance(params,dict) or set(params)!=(SCHEDULE if schedule else REFERENCES):raise ValueError('该节点或字段不支持固定电源操作')
    node.validate_params({key:params[key] for key in REFERENCES},receipt=True)
    if schedule and (params['action'] not in ('reboot','poweroff') or not boot(params['expected_boot'])):raise ValueError('电源动作或启动身份无效')


def root_call(node,method,params):
    request=dict(version=1,id=uuid.uuid4().hex,method=method,params=params)
    response=node.runner(['/usr/bin/sudo','-n','--',str(HELPER)],input=canonical(request),capture_output=True,text=True,timeout=20,env={'PATH':'/usr/sbin:/usr/bin:/sbin:/bin','LC_ALL':'C'})
    if response.returncode or not isinstance(response.stdout,str) or len(response.stdout.encode())>16384:raise ValueError('root电源回执尚未确认')
    value=json.loads(response.stdout)
    if not isinstance(value,dict) or set(value)!={'version','id','ok','result'} or type(value['version']) is not int or value['version']!=1 or value['id']!=request['id'] or value['ok'] is not True or not isinstance(value['result'],dict):raise ValueError('root电源回执协议或关联不符')
    return value['result']


def guard(node,params,expected_pin=None):
    current=read_policy(node);power=current.get('power');validate_policy(power)
    if current['enabled'] is not True or power['enabled'] is not True:raise ValueError('节点电源能力尚未启用')
    node.check_pins();node.require_writer();pin=node.power_identity(power['helper_sha256'])
    if pin.get('sha256')!=power['helper_sha256'] or expected_pin is not None and pin!=expected_pin:raise ValueError('root电源程序身份变化')
    if params is not None:
        observed=node.power_state()
        if observed.get('boot_id')!=params['expected_boot'] or observed.get('blocked') is not True or observed.get('idle') is not True:raise ValueError('节点启动身份、入口或受管服务停止状态未确认')
        require_settled(node.state_dir/'runtime')
        # 状态采样和SQLite读取可能等待，结束后重新核对完整授权及原程序身份。
        return guard(node,None,pin)
    read_policy(node)
    return pin


def root_description(node,pin,expected_boot=None):
    value=root_call(node,'describe',{key:node.policy[key] for key in ('node_id','generation')});now=time.time()
    if set(value)!=DESCRIPTION or type(value['protocol_version']) is not int or value['protocol_version']!=1 or value['node_id']!=node.policy['node_id'] or type(value['allowed_uid']) is not int or value['allowed_uid']!=os.getuid() or value['helper_sha256']!=pin['sha256'] or not boot(value['boot_id']) or expected_boot is not None and value['boot_id']!=expected_boot or not number(value['sampled_at']) or not -5<=now-value['sampled_at']<=30 or not number(value['expires_at']) or type(value['enabled']) is not bool:
        raise ValueError('root电源握手来源、身份或时间不符')
    actions=value['actions']
    if not isinstance(actions,list) or not all(isinstance(action,str) and action in ('reboot','poweroff') for action in actions) or len(set(actions))!=len(actions) or value['reason'] not in ('ready','closed','generation_mismatch','window_too_short'):raise ValueError('root电源动作清单或状态无效')
    if value['enabled'] and (value['generation']!=node.policy['generation'] or value['reason']!='ready' or now+90>value['expires_at']) or not value['enabled'] and actions:raise ValueError('root电源授权窗口不完整')
    return value


def checked_receipt(value,params):
    expected='spark-maint-'+hashlib.sha256((params['node_id']+':'+params['action_id']).encode()).hexdigest()
    if not isinstance(value,dict) or set(value)!=RECEIPT or any(value[key]!=params[key] for key in SCHEDULE) or type(value['protocol_version']) is not int or value['protocol_version']!=1 or value['unit']!=expected or value['phase'] not in ('prepared','arranged','unconfirmed','cancelled','rejected','firing','sent') or not boot(value['current_boot']) or not number(value['created_at']) or value['not_before']!=value['created_at']+60 or value['cancel_before']!=value['created_at']+55 or type(value['execution_revoked']) is not bool or value['execution_revoked']!=(value['phase']=='cancelled') or type(value['timer_stop_confirmed']) is not bool or value['power_confirmed'] is not False or value['business_verified'] is not False:
        raise ValueError('原电源回执范围或阶段不符')
    return value


def original(node,params):
    store=node.journal()
    with store.connect() as db:row=db.execute('SELECT * FROM node_actions WHERE action_id=?',(params['action_id'],)).fetchone()
    if row is None:raise ValueError('原Node电源意图不存在')
    request=json.loads(row['request'])
    if not isinstance(request,dict) or request.get('kind')!='power.schedule' or any(request['params'].get(key)!=value for key,value in params.items()):raise ValueError('原Node意图已绑定不同操作')
    return store,row,request


def checked_stored_completion(row,original):
    """只认可与原电源意图及唯一恢复编号完整绑定的收尾记录。"""
    params=json.loads(row['request']);value=json.loads(row['result'])
    required=REFERENCES|{'recovery_id','recovery_boot'}
    if not isinstance(params,dict) or set(params)!=required or any(params[key]!=original[key] for key in REFERENCES) or not isinstance(params['recovery_id'],str) or re.fullmatch(r'[0-9a-f]{32}',params['recovery_id']) is None or not boot(params['recovery_boot']) or params['recovery_boot']==original['expected_boot']:raise ValueError('节点原收尾请求无效')
    keys=required|{'protocol_version','scope','original_expected_boot','root_receipt','interlock_released','completed_at','power_confirmed','services_restored','business_verified'}
    if not isinstance(value,dict) or set(value)!=keys or type(value['protocol_version']) is not int or value['protocol_version']!=1 or value['scope']!='power_interlock_release' or any(value[key]!=params[key] for key in required) or value['original_expected_boot']!=original['expected_boot'] or value['interlock_released'] is not True or not number(value['completed_at']) or any(value[key] is not False for key in ('power_confirmed','services_restored','business_verified')):raise ValueError('节点原收尾回执无效')
    receipt=checked_receipt(value['root_receipt'],original)
    if receipt['phase'] not in ('firing','sent') or receipt['current_boot']!=params['recovery_boot']:raise ValueError('节点原收尾启动或电源阶段无效')
    return value


def save(store,action_id,value):
    settled=value['phase']=='rejected' or value['phase']=='cancelled' and value['timer_stop_confirmed']
    result=dict(ok=True,result=value)
    with store.connect(write=True) as db:
        completion_table=db.execute("SELECT type FROM sqlite_master WHERE lower(name)='power_completions'").fetchone()
        if completion_table is None or completion_table['type']!='table':raise ValueError('原电源收尾记录格式无效')
        completion=db.execute('SELECT request,result FROM power_completions WHERE action_id=?',(action_id,)).fetchone()
        row=db.execute('SELECT status,result,request FROM node_actions WHERE action_id=?',(action_id,)).fetchone()
        if row is None:raise ValueError('原节点电源意图已丢失')
        completed=completion is not None
        if completed:checked_stored_completion(completion,json.loads(row['request'])['params'])
        if row['status']=='succeeded' and not completed:
            previous=json.loads(row['result']) if row['result'] is not None else None
            if not isinstance(previous,dict) or previous.get('ok') is not True:raise ValueError('原电源已结束但回执记录不完整')
            old=checked_receipt(previous.get('result'),json.loads(row['request'])['params'])
            if old['phase']!='rejected' and not (old['phase']=='cancelled' and old['timer_stop_confirmed']):raise ValueError('原电源收尾记录缺失，不能覆盖历史状态')
            if not settled:raise ValueError('原电源已关闭，不能回退为未完成状态')
        status='succeeded' if settled or completed else 'cancel_pending' if row['status']=='cancel_pending' else 'running'
        db.execute('UPDATE node_actions SET status=?,result=? WHERE action_id=?',(status,canonical(result),action_id))
    return result


def completion_source(node,request):
    current=read_policy(node)
    if current['enabled'] is not True:raise ValueError('原电源保护收尾需要当前节点控制授权')
    node.check_pins();node.require_writer()
    if node.power_identity(request['helper_pin']['sha256'])!=request['helper_pin']:raise ValueError('原Root来源已变化')
    read_policy(node)


def completion_guard(node,request,recovery_boot):
    completion_source(node,request)
    if node.power_state().get('boot_id')!=recovery_boot:raise ValueError('恢复启动身份已变化')
    completion_source(node,request)


def completion(node,params):
    validate(node,params)
    with operation_lock(node,closing_power=True):
        read_policy(node);store,row,request=original(node,params)
        with store.connect() as db:
            table=db.execute("SELECT type FROM sqlite_master WHERE lower(name)='power_completions'").fetchone()
            if table is None or table['type']!='table':raise ValueError('原电源收尾记录格式无效')
            marker=db.execute('SELECT request,result FROM power_completions WHERE action_id=?',(params['action_id'],)).fetchone()
        return dict(ok=True,result=dict(protocol_version=1,scope='power_interlock_status',**params,completion=checked_stored_completion(marker,request['params']) if marker else None))


def complete(node,params):
    if not isinstance(params,dict) or set(params)!=REFERENCES|{'recovery_id','recovery_boot'} or not isinstance(params['recovery_id'],str) or re.fullmatch(r'[0-9a-f]{32}',params['recovery_id']) is None or not boot(params['recovery_boot']):raise ValueError('原电源保护收尾请求无效')
    refs={key:params[key] for key in REFERENCES};validate(node,refs);encoded=canonical(params)
    with operation_lock(node,closing_power=True):
        read_policy(node);store,row,request=original(node,refs)
        with store.connect() as db:
            table=db.execute("SELECT type FROM sqlite_master WHERE lower(name)='power_completions'").fetchone()
            if table is None or table['type']!='table':raise ValueError('原电源收尾记录格式无效')
            prior=db.execute('SELECT request,result FROM power_completions WHERE action_id=?',(params['action_id'],)).fetchone()
        if prior is not None:
            if prior['request']!=encoded:raise ValueError('原电源保护已经绑定另一收尾请求')
            return dict(ok=True,result=checked_stored_completion(prior,request['params']))
        if row['status']=='succeeded':raise ValueError('原电源已结束但收尾记录缺失，不能重建')
        if row['status']=='cancel_pending':raise ValueError('原电源取消已登记，不能解除保护')
        with store.connect() as db:
            cancellation=db.execute("SELECT type FROM sqlite_master WHERE lower(name)='power_cancellations'").fetchone()
            if cancellation is not None:
                if cancellation['type']!='table' or db.execute('SELECT 1 FROM power_cancellations WHERE action_id=?',(params['action_id'],)).fetchone():raise ValueError('原电源取消已登记或取消记录无效，不能解除保护')
        if params['recovery_boot']==request['params']['expected_boot']:raise ValueError('仍为原启动，不能关闭电源保护')
        completion_guard(node,request,params['recovery_boot'])
        receipts=[checked_receipt(root_call(node,'status',refs),request['params']) for _ in range(2)]
        if any(value['current_boot']!=params['recovery_boot'] or value['phase'] not in ('firing','sent') for value in receipts):raise ValueError('原Root发送阶段和当前新启动未确认')
        with store.connect(write=True,exclusive=True) as db:
            current=db.execute('SELECT request FROM node_actions WHERE action_id=?',(params['action_id'],)).fetchone()
            if current is None or current[0]!=row['request'] or db.execute("SELECT 1 FROM node_actions WHERE action_id<>? AND status<>'succeeded'",(params['action_id'],)).fetchone():raise ValueError('原Node意图或其他未收尾动作发生变化')
            completion_guard(node,request,params['recovery_boot']);now=time.time()
            if not number(now):raise ValueError('原电源收尾记录时钟无效')
            result=dict(protocol_version=1,scope='power_interlock_release',**params,original_expected_boot=request['params']['expected_boot'],root_receipt=receipts[-1],interlock_released=True,completed_at=now,power_confirmed=False,services_restored=False,business_verified=False)
            db.execute('INSERT INTO power_completions VALUES (?,?,?)',(params['action_id'],encoded,canonical(result)))
            db.execute("UPDATE node_actions SET status='succeeded' WHERE action_id=?",(params['action_id'],))
        return dict(ok=True,result=result)


def describe(node):
    closed=dict(protocol_version=1,node_id=node.policy['node_id'],generation=node.policy['generation'],enabled=False,actions=[],reason='closed',root=None)
    if node.policy['role'] not in ('head','worker'):raise ValueError('业务保护节点不支持电源动作')
    if not node.policy['enabled'] or not node.policy.get('power',{}).get('enabled'):return dict(ok=True,result=closed)
    pin=guard(node,None);value=root_description(node,pin);guard(node,None,pin)
    return dict(ok=True,result=dict(closed,enabled=value['enabled'],actions=value['actions'],reason=value['reason'],root=value))


def schedule(node,params):
    validate(node,params,True)
    with operation_lock(node,power_action=params['action_id']):
        store=node.journal()
        with store.connect() as db:row=db.execute('SELECT * FROM node_actions WHERE action_id=?',(params['action_id'],)).fetchone()
        if row is not None:
            _,row,_=original(node,params)
            return json.loads(row['result']) if row['result'] is not None else dict(ok=False,error=dict(code='needs_attention',message='原电源意图未确认，仅查询原回执，未重发'))
        with store.connect() as db:
            if db.execute("SELECT 1 FROM node_actions WHERE status IS NOT 'succeeded' LIMIT 1").fetchone():raise ValueError('节点有未收尾动作，未开始电源安排')
        pin=guard(node,params);info=root_description(node,pin,params['expected_boot'])
        if not info['enabled'] or params['action'] not in info['actions']:raise ValueError('root电源授权未开放本动作')
        request=dict(kind='power.schedule',params=params,helper_pin=pin,policy_sha256=hashlib.sha256(canonical(node.policy).encode()).hexdigest())
        with store.connect(write=True) as db:db.execute('INSERT INTO node_actions VALUES (?,?,?,NULL)',(params['action_id'],canonical(request),'running'))
        try:
            guard(node,params,pin);info=root_description(node,pin,params['expected_boot']);guard(node,params,pin)
            if not info['enabled'] or params['action'] not in info['actions']:raise ValueError('root授权在提交期间关闭')
            return save(store,params['action_id'],checked_receipt(root_call(node,'schedule',params),params))
        except Exception:
            return dict(ok=False,error=dict(code='needs_attention',message='电源安排或回执未确认，保留原Node意图，未重发'))


def reference(node,params,cancel=False):
    full=cancel and isinstance(params,dict) and set(params)==SCHEDULE
    validate(node,params,full)
    with operation_lock(node,closing_power=True):
        current=read_policy(node);store=node.journal()
        with store.connect() as db:exists=db.execute('SELECT 1 FROM node_actions WHERE action_id=?',(params['action_id'],)).fetchone()
        if exists is None and full:
            power=current.get('power');validate_policy(power);pin=node.power_identity(power['helper_sha256'])
            if pin.get('sha256')!=power['helper_sha256']:raise ValueError('未受理撤销的root程序来源不符')
            request=dict(kind='power.schedule',params=params,helper_pin=pin,policy_sha256=hashlib.sha256(canonical(node.policy).encode()).hexdigest())
            # 与schedule共用原编号；迟到请求只能查询这个待关闭意图，不能再发安排。
            with store.connect(write=True) as db:db.execute('INSERT INTO node_actions VALUES (?,?,?,NULL)',(params['action_id'],canonical(request),'running'))
        store,row,request=original(node,params)
        if node.power_identity(request['helper_pin']['sha256'])!=request['helper_pin']:raise ValueError('原root程序身份已变化')
        if cancel:
            with store.connect() as db:
                completion_table=db.execute("SELECT type FROM sqlite_master WHERE lower(name)='power_completions'").fetchone()
                if completion_table is None or completion_table['type']!='table':raise ValueError('原电源收尾记录格式无效，不能发送取消')
                if db.execute('SELECT 1 FROM power_completions WHERE action_id=?',(params['action_id'],)).fetchone():raise ValueError('原电源保护已收尾，不再发送原取消')
                if row['status']=='succeeded':
                    previous=json.loads(row['result']) if row['result'] is not None else None
                    if not isinstance(previous,dict) or previous.get('ok') is not True:raise ValueError('原电源已结束但回执记录不完整')
                    closed=checked_receipt(previous.get('result'),request['params'])
                    if closed['phase']!='rejected' and not (closed['phase']=='cancelled' and closed['timer_stop_confirmed']):raise ValueError('原电源收尾记录缺失，不能发送取消')
                db.execute('CREATE TABLE IF NOT EXISTS power_cancellations(action_id TEXT PRIMARY KEY REFERENCES node_actions(action_id),request TEXT NOT NULL)')
            with store.connect(write=True) as db:
                db.execute('INSERT OR IGNORE INTO power_cancellations VALUES (?,?)',(params['action_id'],canonical({key:params[key] for key in REFERENCES})))
                db.execute("UPDATE node_actions SET status='cancel_pending' WHERE action_id=?",(params['action_id'],))
            read_policy(node)
            if node.power_identity(request['helper_pin']['sha256'])!=request['helper_pin']:raise ValueError('原root程序身份已变化')
            value=checked_receipt(root_call(node,'cancel',request['params']),request['params'])
        else:value=checked_receipt(root_call(node,'status',params),request['params'])
        return save(store,params['action_id'],value)
