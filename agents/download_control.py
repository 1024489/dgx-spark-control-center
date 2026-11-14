"""节点固定下载入口；持共享动作锁执行，状态和暂停/取消通过原请求独立查询。"""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time

from core.database import canonical
from core.downloads import MAX_INTEGER, validate_download_manifest, validate_download_policy
from .download_network import MAX_BLOCK
from .download_staging import DownloadStaging, identity, private
from .download_worker import fetch_block_isolated
from .model_runtime import read_boot_id
from .runtime_control import operation_lock
from .runtime_sandbox import require_settled
from .storage_inventory import open_directory, pair

CONTROL_FILES=('agents/__init__.py','agents/control_rpc.py','agents/writer_guard.py','core/__init__.py','core/database.py',
    'agents/runtime_control.py','agents/runtime_sandbox.py','agents/model_runtime.py','agents/model_inventory.py',
    'agents/model_control.py','agents/model_sandbox.py','agents/model_inference.py','agents/weight_files.py',
    'core/model_validation.py','core/model_sources.py','core/modes.py','core/runtime_requirements.py',
    'agents/download_control.py','agents/download_network.py','agents/download_worker.py','agents/download_staging.py','agents/storage_inventory.py','core/downloads.py')
SCHEMA='''CREATE TABLE IF NOT EXISTS download_requests(
action_id TEXT PRIMARY KEY,request TEXT NOT NULL,request_sha256 TEXT NOT NULL,command TEXT,result TEXT NOT NULL);'''
TERMINAL={'succeeded','cancelled'}
MARGIN=32*1024*1024


class _Stopped(ValueError):
    pass


class _SpaceLow(ValueError):
    pass


def validate_policy(value):
    validate_download_policy(value)


def component_pins(node):
    root=node.component_root;fd=open_directory(str(root))
    try:anchor=pair(private(fd,directory=True))
    finally:os.close(fd)
    saved={};contents={}
    def read(name):
        path=root/name
        if any(parent.is_symlink() for parent in path.parents if parent==root or root in parent.parents):raise ValueError('下载组件路径不能经过链接')
        descriptor=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        try:
            before=private(descriptor)
            if before.st_size>200000:raise ValueError('下载组件文件超限')
            raw=os.read(descriptor,200001)
            if identity(before)!=identity(private(descriptor)) or identity(path.lstat())!=identity(before) or len(raw)!=before.st_size:raise ValueError('下载组件读取期间变化')
            saved[name]=identity(before);contents[name]=raw.decode()
        finally:os.close(descriptor)
    read('release.json');release=json.loads(contents.pop('release.json'))
    if not isinstance(release,dict) or set(release)!={'version','digest'} or release['version'] not in ('0.9.0','0.10.0','0.10.1','0.10.2','0.10.3','0.11.0','0.12.0','0.13.0','0.14.0','0.15.0','0.16.0'):raise ValueError('下载组件版本不受支持')
    names=CONTROL_FILES+(('agents/power_control.py',) if release['version']!='0.9.0' else ())+(('agents/maintenance_control.py',) if release['version'] in ('0.11.0','0.12.0','0.13.0','0.14.0','0.15.0','0.16.0') else ())+(('agents/ingress_control.py','core/ingress_gates.py') if release['version'] in ('0.13.0','0.14.0','0.15.0','0.16.0') else ())+(('core/ingress_legacy.py','agents/ingress_migration.py') if release['version'] in ('0.14.0','0.15.0','0.16.0') else ())+(('agents/maintenance_recovery.py',) if release['version']=='0.16.0' else ())
    for name in names:read(name)
    digest=hashlib.sha256(canonical(contents).encode()).hexdigest()
    if release['digest']!=digest or digest!=node.policy['downloads']['component_digest']:raise ValueError('下载组件与登记摘要不符')
    directories={name:pair((root/name).lstat()) for name in ('agents','core')}
    def check():
        fd=open_directory(str(root))
        try:
            if pair(private(fd,directory=True))!=anchor:raise ValueError('下载组件根已变化')
        finally:os.close(fd)
        for name,expected in directories.items():
            info=(root/name).lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid!=os.geteuid() or info.st_mode&0o077 or pair(info)!=expected:raise ValueError('下载组件子目录已变化')
        for name,expected in saved.items():
            info=(root/name).lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_mode&0o077 or info.st_nlink!=1 or identity(info)!=expected:raise ValueError('下载组件源码身份已变化')
        return True
    check();return check


def read_policy(node):
    fd=os.open(node.state_dir/'policy.json',os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    try:
        before=private(fd)
        if before.st_size>65536:raise ValueError('下载控制策略超限')
        raw=os.read(fd,65537)
        if identity(before)!=identity(private(fd)) or identity((node.state_dir/'policy.json').lstat())!=identity(before) or len(raw)!=before.st_size:raise ValueError('下载策略读取期间变化')
        current=json.loads(raw)
    finally:os.close(fd)
    return current


def authority(node,policy_sha,pins,boot=None):
    current=read_policy(node)
    if hashlib.sha256(canonical(current).encode()).hexdigest()!=policy_sha or canonical(current)!=canonical(node.policy) or current['enabled'] is not True or current.get('downloads',{}).get('enabled') is not True:raise ValueError('下载控制策略已关闭或改变')
    node.check_pins();node.require_writer();pins()
    if boot is not None and read_boot_id()!=boot:raise ValueError('下载执行节点已重启')
    return True


def available_bytes(spec):
    fd=open_directory(spec['path'])
    try:
        if pair(private(fd,directory=True))!=spec['identity']:raise ValueError('下载根身份变化')
        value=os.fstatvfs(fd);amount=value.f_bavail*value.f_frsize
        if type(amount) is not int or not 0<=amount<=MAX_INTEGER:raise ValueError('下载空间未知')
        return amount
    finally:os.close(fd)


def space(node,spec,wanted):
    if available_bytes(spec)<node.policy['downloads']['reserve_bytes']+MARGIN+wanted:raise _SpaceLow('下载空间或保留量不足')


def _root_members(node,spec):
    path=Path(spec['path'])
    if path.is_relative_to(node.root) or node.root.is_relative_to(path) or path.is_relative_to(node.state_dir) or node.state_dir.is_relative_to(path):raise ValueError('下载根不能覆盖既有组件目录')
    fd=open_directory(spec['path'])
    try:
        if pair(private(fd,directory=True))!=spec['identity']:raise ValueError('下载根身份变化')
        with os.scandir(fd) as entries:
            for count,entry in enumerate(entries):
                if count>=1024 or (entry.name!='.download.lock' and not re.fullmatch(r'download-[0-9a-f]{32}',entry.name)):raise ValueError('下载根含未受管对象，拒绝混入现有模型目录')
    finally:os.close(fd)


def _store(node):
    store=node.journal()
    with store.connect(write=True) as db:db.execute(SCHEMA)
    return store


def _row(store,action):
    with store.connect() as db:row=db.execute('SELECT * FROM download_requests WHERE action_id=?',(action,)).fetchone()
    if row is None:raise ValueError('原下载请求不存在')
    return dict(row)


def _response(row):return {'ok':True,'result':json.loads(row['result'])}


def _next_revision(value):
    revision=value.get('report_revision')
    if type(revision) is not int or not 1<=revision<MAX_INTEGER:raise ValueError('原节点下载报告修订无效或用尽')
    return revision+1


def _persist(store,action,sha,result,*,success_guard=None):
    with store.connect(write=True) as db:
        row=db.execute('SELECT * FROM download_requests WHERE action_id=?',(action,)).fetchone()
        if row is None or row['request_sha256']!=sha:raise ValueError('原下载记录身份变化')
        previous=json.loads(row['result'])
        if previous['state']=='cancelled':return _response(row)
        if success_guard is not None:
            if row['command'] is not None:raise _Stopped(row['command'])
            success_guard()
        elif row['command']=='cancel' and result['state']!='succeeded':result.update(state='cancelled',reason='cancel_requested',receipt=None,updated_at=time.time())
        result['report_revision']=_next_revision(previous)
        db.execute('UPDATE download_requests SET result=? WHERE action_id=?',(canonical(result),action))
        db.execute('UPDATE node_actions SET status=?,result=? WHERE action_id=?',('succeeded' if result['state'] in TERMINAL else 'unconfirmed',canonical(dict(ok=True,result=result)),action))
    if success_guard is not None:success_guard()
    return dict(ok=True,result=result)


def _prepare(node,params):
    fields={'node_id','generation','task_id','action_id','expected_boot','root_id','manifest','manifest_sha256','registry_sha256','actor_key_sha256'}
    if node.policy['role'] not in ('head','worker') or not isinstance(params,dict) or set(params)!=fields:raise ValueError('下载固定请求字段或角色无效')
    node.validate_params({key:params[key] for key in ('node_id','generation','task_id','action_id')},receipt=True)
    if any(not isinstance(params[key],str) or not re.fullmatch(r'[0-9a-f]{32}',params[key]) for key in ('task_id','action_id')) or not isinstance(params['expected_boot'],str) or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}',params['expected_boot']) or any(not isinstance(params[key],str) or not re.fullmatch(r'[0-9a-f]{64}',params[key]) for key in ('manifest_sha256','registry_sha256','actor_key_sha256')):raise ValueError('下载动作、启动身份或摘要无效')
    config=node.policy.get('downloads');validate_policy(config)
    if node.policy['enabled'] is not True or config['enabled'] is not True or not isinstance(params['root_id'],str) or params['root_id'] not in config['roots']:raise ValueError('下载能力尚未独立开启或根未登记')
    manifest=validate_download_manifest(params['manifest'],allowed_hosts=config['allowed_hosts'])
    if manifest['manifest_sha256']!=params['manifest_sha256']:raise ValueError('下载完整清单指纹不符')
    policy_sha=hashlib.sha256(canonical(node.policy).encode()).hexdigest();pins=component_pins(node);spec=config['roots'][params['root_id']]
    frozen={key:value for key,value in params.items() if key!='expected_boot'};frozen.update(kind='download',policy_sha256=policy_sha,root=spec)
    encoded=canonical(frozen);sha=hashlib.sha256(encoded.encode()).hexdigest()
    return manifest,policy_sha,pins,spec,encoded,sha


def close(node,params):
    if not isinstance(params,dict) or 'request_sha256' not in params:raise ValueError('关闭下载须提供完整原请求和指纹')
    original_params={key:value for key,value in params.items() if key!='request_sha256'}
    manifest,policy_sha,pins,spec,encoded,sha=_prepare(node,original_params)
    if params['request_sha256']!=sha:raise ValueError('关闭下载的原请求指纹不符')
    action=params['action_id'];task=params['task_id']
    with operation_lock(node,download_action=action):
        authority(node,policy_sha,pins,params['expected_boot']);_root_members(node,spec);store=_store(node)
        with store.connect(write=True) as db:
            authority(node,policy_sha,pins,params['expected_boot'])
            row=db.execute('SELECT * FROM download_requests WHERE action_id=?',(action,)).fetchone()
            original=db.execute('SELECT * FROM node_actions WHERE action_id=?',(action,)).fetchone()
            if row is not None:
                if row['request']!=encoded or row['request_sha256']!=sha or original is None or original['request']!=encoded:raise ValueError('关闭下载的原任务已绑定不同请求')
                value=json.loads(row['result'])
                if value['state'] not in TERMINAL:
                    value.update(report_revision=_next_revision(value),state='cancelled',reason='cancel_requested',receipt=None,updated_at=time.time())
                    db.execute("UPDATE download_requests SET command='cancel',result=? WHERE action_id=?",(canonical(value),action))
                    db.execute("UPDATE node_actions SET status='succeeded',result=? WHERE action_id=?",(canonical(dict(ok=True,result=value)),action))
                elif value['state']=='succeeded':db.execute("UPDATE download_requests SET command='cancel' WHERE action_id=?",(action,))
            else:
                folder=Path(spec['path'])/('download-'+task)
                if original is not None or folder.exists() or folder.is_symlink():raise ValueError('关闭下载遇到其他原动作或未知目录')
                value=dict(schema_version=1,report_revision=1,node_id=params['node_id'],generation=params['generation'],task_id=task,action_id=action,request_sha256=sha,manifest_sha256=params['manifest_sha256'],root_id=params['root_id'],state='cancelled',committed_bytes=0,total_bytes=manifest['total_bytes'],initialized=False,reason='cancel_requested',receipt=None,updated_at=time.time())
                db.execute('INSERT INTO node_actions VALUES (?,?,?,?)',(action,encoded,'succeeded',canonical(dict(ok=True,result=value))))
                db.execute("INSERT INTO download_requests VALUES (?,?,?,'cancel',?)",(action,encoded,sha,canonical(value)))
            authority(node,policy_sha,pins,params['expected_boot'])
        authority(node,policy_sha,pins,params['expected_boot'])
        return dict(ok=True,result=value)


def run(node,params,*,resume=False):
    expected_revision=None
    if resume:
        if not isinstance(params,dict) or type(params.get('expected_report_revision')) is not int or not 1<=params['expected_report_revision']<=MAX_INTEGER:raise ValueError('续传必须绑定已确认的原报告修订')
        params=dict(params);expected_revision=params.pop('expected_report_revision')
    manifest,policy_sha,pins,spec,encoded,sha=_prepare(node,params);config=node.policy['downloads'];action=params['action_id'];task=params['task_id']
    with operation_lock(node,download_action=action):
        authority(node,policy_sha,pins,params['expected_boot']);_root_members(node,spec);require_settled(node.state_dir/'runtime');store=_store(node)
        with store.connect(write=True,exclusive=resume) as db:
            if db.execute("SELECT 1 FROM node_actions WHERE action_id<>? AND status IS NOT 'succeeded' LIMIT 1",(action,)).fetchone():raise ValueError('节点原动作尚未确认，不能开始下载')
            row=db.execute('SELECT * FROM download_requests WHERE action_id=?',(action,)).fetchone()
            original=db.execute('SELECT * FROM node_actions WHERE action_id=?',(action,)).fetchone()
            if row is not None:
                if row['request']!=encoded or original is None or original['request']!=encoded:raise ValueError('下载原任务已绑定不同请求')
                value=json.loads(row['result'])
                if not resume or value['state']=='cancelled':return _response(row)
                authority(node,policy_sha,pins,params['expected_boot'])
                if row['command']=='cancel':
                    if value['state']=='succeeded':return _response(row)
                    value=json.loads(row['result']);value.update(report_revision=_next_revision(value),state='cancelled',reason='cancel_requested',receipt=None,updated_at=time.time())
                    db.execute('UPDATE download_requests SET result=? WHERE action_id=?',(canonical(value),action))
                    db.execute("UPDATE node_actions SET status='succeeded',result=? WHERE action_id=?",(canonical(dict(ok=True,result=value)),action))
                    return dict(ok=True,result=value)
                if value['report_revision']!=expected_revision:raise ValueError('原下载报告已变化，旧续传请求未执行')
                if value['state']=='succeeded' and row['command'] is None:return _response(row)
                value.update(report_revision=_next_revision(value),updated_at=time.time())
                db.execute('UPDATE download_requests SET command=NULL,result=? WHERE action_id=?',(canonical(value),action))
                db.execute('UPDATE node_actions SET result=? WHERE action_id=?',(canonical(dict(ok=True,result=value)),action))
                if value['state']=='succeeded':return dict(ok=True,result=value)
            else:
                folder=Path(spec['path'])/('download-'+task)
                if resume or original is not None or folder.exists() or folder.is_symlink():raise ValueError('没有可恢复的原下载意图或存在孤立目录')
                space(node,spec,manifest['total_bytes']);authority(node,policy_sha,pins,params['expected_boot'])
                result=dict(schema_version=1,report_revision=1,node_id=params['node_id'],generation=params['generation'],task_id=task,action_id=action,request_sha256=sha,manifest_sha256=params['manifest_sha256'],root_id=params['root_id'],state='creating',committed_bytes=0,total_bytes=manifest['total_bytes'],initialized=False,reason=None,receipt=None,updated_at=time.time())
                db.execute('INSERT INTO node_actions VALUES (?,?,?,NULL)',(action,encoded,'running'))
                db.execute('INSERT INTO download_requests VALUES (?,?,?,NULL,?)',(action,encoded,sha,canonical(result)))
        current=json.loads(_row(store,action)['result']);budget=[0];phase='recovering'
        def guard():
            row=_row(store,action)
            if row['request_sha256']!=sha or row['request']!=encoded:raise ValueError('下载原记录改变')
            if row['command'] is not None:raise _Stopped(row['command'])
            authority(node,policy_sha,pins,params['expected_boot']);space(node,spec,budget[0]);return True
        try:
            guard();folder=Path(spec['path'])/('download-'+task);create=not current['initialized'] and not folder.exists()
            binding={key:params[key] for key in ('node_id','generation','registry_sha256','actor_key_sha256')}
            with DownloadStaging(spec=spec,task_id=task,manifest=manifest['document'],allowed_hosts=config['allowed_hosts'],binding=binding,create=create,guard=guard) as stage:
                current.update(initialized=True,state='running',reason=None,receipt=None,updated_at=time.time());_persist(store,action,sha,current)
                for index,file in enumerate(manifest['document']['files']):
                    phase='recovering';progress=stage.recover_file(index);current['committed_bytes']=stage.progress()['committed_bytes']
                    while progress['committed_bytes']<file['size']:
                        phase='downloading';budget[0]=min(MAX_BLOCK,file['size']-progress['committed_bytes']);guard()
                        reply=fetch_block_isolated(file['url'],total_size=file['size'],offset=progress['committed_bytes'],length=budget[0],allowed_hosts=config['allowed_hosts'],etag=progress['etag'])
                        guard();progress=stage.append(index,reply);current.update(committed_bytes=stage.progress()['committed_bytes'],updated_at=time.time());_persist(store,action,sha,current)
                    budget[0]=0
                phase='publishing';receipt=stage.publish();current.update(state='succeeded',receipt=receipt,reason=None,updated_at=time.time())
                return _persist(store,action,sha,current,success_guard=lambda:(guard(),stage.progress()))
        except _Stopped as failure:current.update(state='cancelled' if str(failure)=='cancel' else 'paused',reason='cancel_requested' if str(failure)=='cancel' else 'pause_requested',receipt=None,updated_at=time.time())
        except _SpaceLow:current.update(state='paused',reason='insufficient_space',receipt=None,updated_at=time.time())
        except Exception:
            valid=False
            try:valid=authority(node,policy_sha,pins,params['expected_boot'])
            except Exception:pass
            current.update(state='paused' if phase=='downloading' and valid else 'needs_attention',reason='network_or_source_unconfirmed' if phase=='downloading' and valid else 'authority_or_integrity_unconfirmed',receipt=None,updated_at=time.time())
        return _persist(store,action,sha,current)


def reference(node,params,*,signal=False):
    fields={'node_id','generation','task_id','action_id','request_sha256'}|({'command'} if signal else set())
    if not isinstance(params,dict) or set(params)!=fields or not isinstance(params['request_sha256'],str) or not re.fullmatch(r'[0-9a-f]{64}',params['request_sha256']):raise ValueError('原下载引用字段无效')
    node.validate_params({key:params[key] for key in ('node_id','generation','task_id','action_id')},receipt=True)
    if not (node.state_dir/'actions.sqlite').is_file():raise ValueError('原节点下载记录不存在')
    store=_store(node);row=_row(store,params['action_id']);original=json.loads(row['request'])
    if row['request_sha256']!=params['request_sha256'] or any(original[key]!=params[key] for key in ('node_id','generation','task_id','action_id')):raise ValueError('原下载身份或指纹不符')
    if not signal:return _response(row)
    if params['command'] not in ('pause','cancel'):raise ValueError('只接受原下载暂停或取消')
    pins=component_pins(node);policy_sha=original['policy_sha256'];authority(node,policy_sha,pins)
    with store.connect(write=True) as db:
        authority(node,policy_sha,pins);latest=db.execute('SELECT * FROM download_requests WHERE action_id=?',(params['action_id'],)).fetchone();value=json.loads(latest['result'])
        if value['state']!='cancelled':
            command='cancel' if latest['command']=='cancel' else params['command']
            db.execute('UPDATE download_requests SET command=? WHERE action_id=?',(command,params['action_id']))
            if command=='pause':
                value.update(report_revision=_next_revision(value),updated_at=time.time())
                db.execute('UPDATE download_requests SET result=? WHERE action_id=?',(canonical(value),params['action_id']))
                db.execute('UPDATE node_actions SET result=? WHERE action_id=?',(canonical(dict(ok=True,result=value)),params['action_id']))
            if command=='cancel' and value['state'] in ('paused','needs_attention'):
                value.update(report_revision=_next_revision(value),state='cancelled',reason='cancel_requested',receipt=None,updated_at=time.time())
                db.execute('UPDATE download_requests SET result=? WHERE action_id=?',(canonical(value),params['action_id']))
                db.execute("UPDATE node_actions SET status='succeeded',result=? WHERE action_id=?",(canonical(dict(ok=True,result=value)),params['action_id']))
    return _response(_row(store,params['action_id']))


def describe(node):
    if node.policy['role'] not in ('head','worker'):raise ValueError('该节点不支持下载目录')
    config=node.policy.get('downloads');validate_policy(config);node.check_pins();pins=component_pins(node);pins()
    if canonical(read_policy(node))!=canonical(node.policy):raise ValueError('下载目录描述期间策略改变')
    for spec in config['roots'].values():_root_members(node,spec)
    value=dict(schema_version=1,node_id=node.policy['node_id'],generation=node.policy['generation'],boot_id=read_boot_id(),policy_sha256=hashlib.sha256(canonical(node.policy).encode()).hexdigest(),**{key:config[key] for key in ('component_digest','roots','allowed_hosts','reserve_bytes','enabled')})
    if canonical(read_policy(node))!=canonical(node.policy):raise ValueError('下载目录描述期间策略改变')
    pins();return dict(ok=True,result=json.loads(canonical(value)))


def verify(node,params):
    if not isinstance(params,dict) or set(params)!={'node_id','generation','task_id','action_id','request_sha256','expected_boot'} or not isinstance(params['expected_boot'],str) or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}',params['expected_boot']):raise ValueError('原下载核验请求无效')
    ref={key:value for key,value in params.items() if key!='expected_boot'};response=reference(node,ref);result=response['result']
    if result['state']!='succeeded' or result['receipt'] is None:raise ValueError('只有已完成的原下载候选可以重新核验')
    with operation_lock(node,download_action=params['action_id']):
        store=_store(node);row=_row(store,params['action_id']);original=json.loads(row['request']);pins=component_pins(node)
        result=json.loads(row['result'])
        if row['request_sha256']!=params['request_sha256'] or result['state']!='succeeded' or result['receipt'] is None:raise ValueError('原下载状态在核验取锁期间变化')
        def guard():
            latest=_row(store,params['action_id'])
            if latest['request_sha256']!=params['request_sha256'] or latest['command'] is not None:raise ValueError('原下载核验已暂停或取消')
            return authority(node,original['policy_sha256'],pins,params['expected_boot'])
        guard();require_settled(node.state_dir/'runtime')
        binding={key:original[key] for key in ('node_id','generation','registry_sha256','actor_key_sha256')}
        with DownloadStaging(spec=original['root'],task_id=original['task_id'],manifest=original['manifest'],allowed_hosts=node.policy['downloads']['allowed_hosts'],binding=binding,guard=guard) as stage:
            receipt=stage.publish()
            if canonical(receipt)!=canonical(result['receipt']):raise ValueError('原完整下载候选发生变化')
            guard();stage.progress()
        guard();return dict(ok=True,result=dict(schema_version=1,report_revision=result['report_revision'],node_id=params['node_id'],generation=params['generation'],task_id=params['task_id'],action_id=params['action_id'],request_sha256=params['request_sha256'],manifest_sha256=result['manifest_sha256'],boot_id=params['expected_boot'],receipt=receipt,verified_at=time.time()))
