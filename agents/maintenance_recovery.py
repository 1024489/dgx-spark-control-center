"""恢复前核对节点原意图；此模块不执行、启动或开放任何动作。"""
import hashlib
import json
import os
import re
import sqlite3
import stat
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

from core.database import canonical
from core.downloads import validate_download_manifest, validate_download_report

from .maintenance_control import AUX, PARAMS
from .power_control import SCHEDULE, boot, checked_receipt, checked_stored_completion, read_policy
from .model_runtime import read_boot_id
from .runtime_control import operation_lock
from .runtime_sandbox import require_settled
from .ingress_control import read_bound
from .writer_guard import ingress_migration_pending, render_wrapper

ACTION={'node_id','generation','task_id','action_id','operation','target','expected_boot','require_blocked'}
RECOVERY_INTERLOCK_PROTOCOL=1


def _id(value):
    return isinstance(value,str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}',value) is not None


def _hex(value,length):
    return isinstance(value,str) and re.fullmatch(r'[0-9a-f]{'+str(length)+r'}',value) is not None


def _source_guard(node):
    policy=read_policy(node)
    if policy['enabled'] is not True or ingress_migration_pending(node.state_dir):raise ValueError('节点控制或入口交接未就绪')
    for name,digest in dict(policy['files'],**{'manifest.json':policy['manifest_sha256']}).items():
        raw=read_bound(node.root,node.root/name)
        if hashlib.sha256(raw).hexdigest()!=digest:raise ValueError('既有源码或清单身份变化')
    owner=json.loads(read_bound(node.state_dir,node.state_dir/'writer.json',private=True))
    if not isinstance(owner,dict) or set(owner)!={'version','node_id','generation','owner'} or type(owner['version']) is not int or owner['version']!=1 or owner['node_id']!=policy['node_id'] or owner['generation']!=policy['generation'] or owner['owner']!='manager':raise ValueError('原节点写入身份未就绪')
    script,implementation=('dify_agent.py','spark_legacy_dify.py') if policy['role']=='business' else ('remote_agent.py','spark_legacy_remote.py')
    helper=read_bound(node.component_root,node.component_root/'agents/writer_guard.py')
    wrapper=render_wrapper(policy['role'],policy['node_id'],policy['files'][implementation],hashlib.sha256(helper).hexdigest())
    if hashlib.sha256(wrapper.encode()).hexdigest()!=policy['files'][script]:raise ValueError('固定入口未绑定当前写入保护')


def _prepared(value,params,role):
    keys={'protocol_version',*PARAMS,'phase','steps','vector_ingress_closed','auxiliary_stopped','services_restored','power_confirmed','business_verified'}
    if not isinstance(value,dict) or set(value)!=keys or type(value['protocol_version']) is not int or value['protocol_version']!=1 or any(value[k]!=params[k] for k in PARAMS) or value['phase']!='prepared' or any(value[k] is not False for k in ('services_restored','power_confirmed','business_verified')):raise ValueError('原维护准备回执不完整')
    operation=params['operation'];possible=['vector-marker','vector-route-drain'] if operation=='vector_block' else ['stop:'+name for name in AUX[role]]
    steps=value['steps']
    if not isinstance(steps,list) or any(not isinstance(item,str) or item not in possible for item in steps) or len(set(steps))!=len(steps) or operation=='vector_block' and steps!=possible or value['vector_ingress_closed'] is not (role=='head') or value['auxiliary_stopped'] is not (operation=='auxiliary_stop'):raise ValueError('原维护准备步骤或结果不符')


def _action(params,role):
    if set(params)!=ACTION or any(not _id(params[k]) for k in ('node_id','generation','task_id','action_id')) or type(params['require_blocked']) is not bool:raise ValueError('原固定动作身份无效')
    op=params['operation'];target=params['target']
    allowed=op in ('block','open','probe-qwen','probe-deepseek') and target=='' if role=='business' else op in ('block','open') and target in (('qwen','deepseek','all') if role=='head' else ('all',)) or op=='route' and role=='head' and target in ('head','production') or op in ('start','stop') and target in (('qwen','deepseek') if role=='head' else ('qwen','deepseek','embedding','video')) or op=='probe' and target in (('qwen','deepseek') if role=='head' else ('qwen','embedding'))
    if not allowed or op!='block' and (not isinstance(params['expected_boot'],str) or not params['expected_boot'] or len(params['expected_boot'])>128) or op not in ('block','open') and params['require_blocked'] is not True:raise ValueError('原固定动作或前置条件无效')


def _response(row):
    try:value=json.loads(row['result'])
    except (TypeError,ValueError) as error:raise ValueError('原节点动作缺少回执') from error
    if not isinstance(value,dict) or set(value)!={'ok','result'} or value['ok'] is not True or not isinstance(value['result'],dict):raise ValueError('原节点动作回执未确认')
    return value['result']


def _isolated(db,kind,request,value,row,node_id,role,task_id):
    if request.get('action_id')!=row['action_id'] or request.get('node_id')!=node_id or not _id(request.get('generation')) or not _id(request.get('task_id')) or any(value.get(k)!=request.get(k) for k in ('action_id','node_id','generation','task_id')) or request.get('task_id')==task_id:raise ValueError('原隔离动作身份或恢复任务范围不符')
    if kind in ('runtime.probe','model.probe'):
        from .runtime_control import validate as validate_runtime
        from .model_control import validate as validate_model
        class HistoricalNode:
            policy=dict(node_id=node_id,generation=request['generation'],role=role)
            def validate_params(self,params,receipt=False):
                if not receipt or set(params)!={'node_id','generation','task_id','action_id'} or any(not _id(params[k]) for k in params) or params['node_id']!=node_id or params['generation']!=request['generation']:raise ValueError('原隔离动作身份无效')
        params={k:v for k,v in request.items() if k!='kind'}
        (validate_runtime if kind=='runtime.probe' else validate_model)(HistoricalNode(),params)
        source=params['source'];expected_origin='isolated_image_imports' if kind=='runtime.probe' else 'isolated_model_validation'
        if value.get('origin')!=expected_origin or value.get('image_id')!=source['image_id'] or value.get('boot_id')!=params['expected_boot'] or value.get('source')!=source or value.get('cleanup_confirmed') is not True or value.get('status') not in ('succeeded','failed') or value.get('deployment_verified') is not False or value.get('deployable') is not False:raise ValueError('原隔离动作来源或清理回执不符')
        if kind=='runtime.probe' and value.get('model_loaded') is not False:raise ValueError('原隔离导入结论无效')
        if kind=='model.probe' and (value.get('manifest_sha256')!=params['manifest_sha256'] or value.get('profile_sha256')!=hashlib.sha256(canonical(params['profile']).encode()).hexdigest()):raise ValueError('原模型验证配置或清单不符')
        return
    keys={'kind','node_id','generation','task_id','action_id','root_id','manifest','manifest_sha256','registry_sha256','actor_key_sha256','policy_sha256','root'}
    if set(request)!=keys or role not in ('head','worker') or not _hex(request['task_id'],32) or not _hex(request['action_id'],32) or not _id(request['root_id']) or any(not _hex(request[k],64) for k in ('manifest_sha256','registry_sha256','actor_key_sha256','policy_sha256')):raise ValueError('原下载意图格式无效')
    root=request['root']
    if not isinstance(root,dict) or set(root)!={'path','identity'} or not isinstance(root['path'],str) or not root['path'].startswith('/') or not isinstance(root['identity'],dict) or set(root['identity'])!={'device','inode'} or any(type(v) is not int or v<0 for v in root['identity'].values()):raise ValueError('原下载根身份无效')
    manifest=request['manifest']
    if not isinstance(manifest,dict) or not isinstance(manifest.get('files'),list):raise ValueError('原下载清单无效')
    try:hosts=sorted({urlsplit(item['url']).hostname for item in manifest['files']})
    except (KeyError,TypeError,ValueError) as error:raise ValueError('原下载来源无效') from error
    info=validate_download_manifest(manifest,allowed_hosts=hosts)
    if info['manifest_sha256']!=request['manifest_sha256']:raise ValueError('原下载清单摘要不符')
    table=db.execute("SELECT type FROM sqlite_master WHERE lower(name)='download_requests'").fetchone()
    if table is None or table[0]!='table':raise ValueError('原下载账本缺失')
    saved=db.execute('SELECT request,request_sha256,result FROM download_requests WHERE action_id=?',(row['action_id'],)).fetchone()
    sha=hashlib.sha256(canonical(request).encode()).hexdigest()
    if saved is None or saved['request']!=canonical(request) or saved['request_sha256']!=sha or saved['result']!=canonical(value) or value.get('request_sha256')!=sha or value.get('manifest_sha256')!=request['manifest_sha256'] or value.get('root_id')!=request['root_id'] or value.get('state') not in ('succeeded','cancelled'):raise ValueError('原下载账本或终态不符')
    validate_download_report(value,dict(request=request,allowed_hosts=hosts,root=root,request_sha256=sha))


def verify_original_interlocks(db,*,node_id,generation,role,task_id,current_boot,expected):
    """只核历史节点账本；调用方另须持锁并验证驱动账本和实时状态。"""
    if not _id(node_id) or not _id(generation) or role not in ('head','worker','business') or not _hex(task_id,32) or not boot(current_boot) or not isinstance(expected,list) or len(expected)>64:raise ValueError('恢复节点、原任务或动作范围无效')
    for name in ('node_actions','power_completions'):
        row=db.execute('SELECT type FROM sqlite_master WHERE lower(name)=?',(name,)).fetchone()
        if row is None or row[0]!='table':raise ValueError('原节点动作或收尾表缺失')
    indexed={}
    for item in expected:
        if not isinstance(item,dict) or set(item)!={'kind','params'} or item['kind'] not in ('action','power.schedule','maintenance.prepare') or not isinstance(item['params'],dict):raise ValueError('原恢复意图格式无效')
        params=item['params'];kind=item['kind'];keys=SCHEDULE if kind=='power.schedule' else PARAMS if kind=='maintenance.prepare' else ACTION
        if set(params)!=keys or any(params.get(k)!=v for k,v in (('node_id',node_id),('generation',generation),('task_id',task_id))) or not _hex(params.get('action_id'),32) or kind!='action' and not boot(params.get('expected_boot')):raise ValueError('原恢复意图身份不符')
        if kind=='action':
            _action(params,role)
            if params['operation'] not in ('block','stop') and not (role=='head' and params['operation']=='route' and params['target']=='head'):raise ValueError('维护原固定动作只能是排空、停止或退回原路由')
        if kind!='action' and role=='business':raise ValueError('业务保护节点没有原电源或辅助维护动作')
        if kind=='power.schedule' and params['action'] not in ('reboot','poweroff'):raise ValueError('原电源动作无效')
        if kind=='maintenance.prepare' and (not _hex(params['manifest_sha256'],64) or params['operation'] not in ('vector_block','auxiliary_stop') or params['operation']=='vector_block' and role!='head'):raise ValueError('原维护准备意图无效')
        if params['action_id'] in indexed:raise ValueError('原恢复意图编号重复')
        indexed[params['action_id']]=item
    rows=db.execute('SELECT action_id,request,status,result FROM node_actions').fetchall();found={}
    for row in rows:
        if row['status']!='succeeded':raise ValueError('节点存在未完成动作，不能开始恢复')
        try:request=json.loads(row['request'])
        except (TypeError,ValueError) as error:raise ValueError('节点原动作记录无效') from error
        if not isinstance(request,dict):raise ValueError('节点原动作类型无效')
        kind=request.get('kind','action')
        if kind not in ('action','power.schedule','maintenance.prepare','runtime.probe','model.probe','download'):raise ValueError('节点原动作类型未知')
        if kind in ('runtime.probe','model.probe','download'):
            value=_response(row)
            _isolated(db,kind,request,value,row,node_id,role,task_id)
            continue
        params=request.get('params') if kind=='power.schedule' else {k:v for k,v in request.items() if k!='kind'} if kind=='maintenance.prepare' else request
        if not isinstance(params,dict):raise ValueError('原节点电源或维护意图无效')
        if params.get('node_id')!=node_id or params.get('action_id')!=row['action_id'] or not _id(params.get('task_id')) or not _id(params.get('generation')):raise ValueError('原节点动作身份不符')
        is_parent=params.get('task_id')==task_id
        if is_parent and (row['action_id'] not in indexed or indexed[row['action_id']]!=dict(kind=kind,params=params)):raise ValueError('原任务节点意图不完整或与确认不符')
        if kind=='power.schedule':
            if role=='business' or set(params)!=SCHEDULE or params['action'] not in ('reboot','poweroff') or not boot(params['expected_boot']) or set(request)!={'kind','params','helper_pin','policy_sha256'} or not _hex(request['policy_sha256'],64) or not isinstance(request['helper_pin'],dict) or set(request['helper_pin'])!={'sha256','device','inode'} or not _hex(request['helper_pin']['sha256'],64) or any(type(request['helper_pin'][k]) is not int or request['helper_pin'][k]<0 for k in ('device','inode')):raise ValueError('原电源授权来源无效')
        elif kind=='maintenance.prepare':
            if role not in AUX or set(request)!=PARAMS|{'kind'} or not boot(params.get('expected_boot')) or not _hex(params.get('manifest_sha256'),64) or params.get('operation') not in ('vector_block','auxiliary_stop') or params['operation']=='vector_block' and role!='head':raise ValueError('原维护准备记录字段无效')
        else:_action(params,role)
        if kind=='maintenance.prepare':_prepared(_response(row),params,role);state='prepared'
        elif kind=='action':
            result=_response(row);op=params['operation']
            if op=='route':
                if result!=dict(ok=True,mode=params['target'],old_connections_drained=True,verified=True):raise ValueError('原路由回执未确认')
            elif op.startswith('probe-'):
                if result!=dict(passed=True):raise ValueError('原探针回执未确认')
            elif result!=dict(ok=True):raise ValueError('原固定动作回执未确认')
            state='confirmed'
        else:
            completion=db.execute('SELECT request,result FROM power_completions WHERE action_id=?',(row['action_id'],)).fetchone()
            if completion is not None:
                released=checked_stored_completion(completion,params)
                if is_parent and released['recovery_boot']!=current_boot:raise ValueError('原电源收尾后的节点启动身份已变化')
                state='released'
            else:
                receipt=checked_receipt(_response(row),params);state=receipt['phase']
                if state!='rejected' and not (state=='cancelled' and receipt['timer_stop_confirmed'] is True):raise ValueError('原电源联锁尚未关闭')
        if is_parent:found[row['action_id']]=state
    if set(found)!=set(indexed):raise ValueError('原节点动作缺失，不能推断已完成')
    powers=[found[action] for action,item in indexed.items() if item['kind']=='power.schedule']
    if len(powers)>1:raise ValueError('同一节点存在多个原电源意图')
    return dict(node_id=node_id,generation=generation,task_id=task_id,current_boot=current_boot,power_state=powers[0] if powers else 'no_intent',action_states=found,runtime_driver_verified=False,current_services_verified=False,execution_available=False,services_restored=False,business_verified=False)


def inspect_original_interlocks(node,params):
    """持节点动作锁读取有界原账本和隔离驱动终态；不授予执行许可。"""
    if not isinstance(params,dict) or set(params)!={'task_id','expected_boot','actions'} or not _hex(params['task_id'],32) or not boot(params['expected_boot']) or not isinstance(params['actions'],list):raise ValueError('恢复节点核对范围无效')
    path=node.state_dir/'actions.sqlite';lock=node.state_dir/'operation.lock'
    try:
        info=path.lstat();lock_info=lock.lstat()
    except FileNotFoundError as error:raise ValueError('原节点账本或动作锁缺失') from error
    if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_mode&0o077 or info.st_nlink!=1 or not stat.S_ISREG(lock_info.st_mode) or lock_info.st_uid!=os.geteuid() or lock_info.st_mode&0o077 or lock_info.st_nlink!=1:raise ValueError('原节点账本或动作锁身份无效')
    with operation_lock(node,closing_power=True):
        _source_guard(node)
        if read_boot_id()!=params['expected_boot']:raise ValueError('恢复节点启动身份已变化')
        require_settled(node.state_dir/'runtime')
        with closing(sqlite3.connect(path.absolute().as_uri()+'?mode=ro',uri=True,timeout=1)) as db:
            db.row_factory=sqlite3.Row;db.execute('PRAGMA query_only=ON');db.execute('BEGIN')
            value=verify_original_interlocks(db,node_id=node.policy['node_id'],generation=node.policy['generation'],role=node.policy['role'],task_id=params['task_id'],current_boot=params['expected_boot'],expected=params['actions'])
        require_settled(node.state_dir/'runtime');_source_guard(node)
        current=path.lstat()
        if (info.st_dev,info.st_ino)!=(current.st_dev,current.st_ino) or read_boot_id()!=params['expected_boot']:raise ValueError('恢复核对期间节点账本或启动身份已变化')
        now=time.time()
        if type(now) not in (int,float) or not 0<=now<=253402300799:raise ValueError('恢复节点核对时间无效')
        return dict(value,scope='maintenance_recovery_interlocks',checked_at=now,runtime_ledger_checked=True)
