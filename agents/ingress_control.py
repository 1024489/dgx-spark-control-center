"""完整入口迁移来源的只读预检查；不迁移、不创建动作或开放许可。"""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time

from core.database import canonical
from core.ingress_gates import prepare_gate_config,single_line_strings
from .model_inventory import matches
from .model_runtime import read_boot_id,read_docker_json
from .power_control import read_policy
from .writer_guard import render_wrapper

CONFIGS={'qwen':'vllm-spark/dify-nginx.conf','deepseek':'deepseek-dify-20261024/deepseek-nginx.conf',
         'embedding':'spark-mode/production/nginx/active.conf','embedding-head':'spark-mode/production/route-head.conf',
         'embedding-production':'spark-mode/production/route-production.conf'}
CONTAINERS={'qwen':'spark-vllm-dify-proxy','deepseek':'spark-deepseek-dify-proxy','embedding':'spark-production-router'}
MAIN='spark-mode/production/nginx/nginx.conf'
SNAPSHOTS={'writer','implementation','entry','manifest','readonly_policy','control_policy'}


def digest(raw):return hashlib.sha256(raw).hexdigest()


def read_bound(home,path,*,private=False,evidence=None):
    relative=path.relative_to(home)
    if not relative.parts or any(part in ('.','..') for part in relative.parts):raise ValueError('入口来源超出固定账号目录')
    descriptor=os.open(home,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        info=os.fstat(descriptor)
        if info.st_uid!=os.geteuid() or info.st_mode&0o022:raise ValueError('入口来源锚点身份无效')
        def record(kind,label,value):
            if evidence is not None:
                item=dict(uid=value.st_uid,gid=value.st_gid,mode=stat.S_IMODE(value.st_mode),device=value.st_dev,inode=value.st_ino)
                if kind=='file':item.update(size=value.st_size,nlink=value.st_nlink,mtime_ns=value.st_mtime_ns,ctime_ns=value.st_ctime_ns)
                evidence[kind+':'+label]=item
        record('directory','.',info)
        walked=[]
        for part in relative.parts[:-1]:
            child=os.open(part,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=descriptor)
            os.close(descriptor);descriptor=child
            info=os.fstat(descriptor)
            if info.st_uid!=os.geteuid() or info.st_mode&(0o022 if private else 0o002):raise ValueError('入口来源目录身份无效')
            walked.append(part);record('directory','/'.join(walked),info)
        name=relative.parts[-1]
        for pending in (name+'.next',name+'.pending',Path(name).stem+'.tmp'):
            try:os.stat(pending,dir_fd=descriptor,follow_symlinks=False)
            except FileNotFoundError:continue
            raise ValueError('入口来源仍有未完成暂存文件')
        source=os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=descriptor)
        try:
            before=os.fstat(source)
            if not stat.S_ISREG(before.st_mode) or before.st_uid!=os.geteuid() or before.st_mode&(0o077 if private else 0o002) or before.st_nlink!=1 or not 0<before.st_size<=1024*1024:raise ValueError('入口来源必须是有界且满足权限约束的普通文件')
            raw=bytearray()
            while len(raw)<=1024*1024:
                part=os.read(source,min(65536,1024*1024+1-len(raw)))
                if not part:break
                raw.extend(part)
            after=os.fstat(source);named=os.stat(name,dir_fd=descriptor,follow_symlinks=False)
            identity=lambda value:(value.st_dev,value.st_ino,value.st_size,value.st_mtime_ns,value.st_ctime_ns,value.st_uid,value.st_gid,value.st_mode,value.st_nlink)
            if identity(before)!=identity(after) or identity(after)!=identity(named) or len(raw)!=before.st_size:raise ValueError('入口来源读取期间变化')
            record('file',str(relative),after)
            return bytes(raw)
        finally:os.close(source)
    finally:os.close(descriptor)


@contextmanager
def read_locks(node):
    descriptors=[]
    try:
        for name in ('operation.lock','writer.lock'):
            descriptor=os.open(node.state_dir/name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK);descriptors.append(descriptor);info=os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_mode&0o077 or info.st_nlink!=1:raise ValueError('入口预检查锁身份无效')
            try:fcntl.flock(descriptor,fcntl.LOCK_SH|fcntl.LOCK_NB)
            except BlockingIOError as error:raise ValueError('节点正在执行或交接，暂不能取得完整入口来源') from error
        yield
    finally:
        for descriptor in reversed(descriptors):os.close(descriptor)


def sources(node,home):
    state=node.state_dir.lstat()
    if not stat.S_ISDIR(state.st_mode) or state.st_uid!=os.geteuid() or state.st_mode&0o077:raise ValueError('原入口归属状态目录必须私有')
    read_policy(node)
    paths={'writer':node.state_dir/'writer.json','takeover':node.state_dir/'takeover.json',
           'implementation':node.root/'spark_legacy_remote.py','entry':node.root/'remote_agent.py',
           'manifest':node.root/'manifest.json','readonly_policy':home/'.local/state/sparkmanager-node/policy.json',
           'control_policy':node.state_dir/'policy.json','main':home/MAIN,'component':node.component_root/'release.json',
           'writer_guard':node.component_root/'agents/writer_guard.py'}
    paths.update({'config:'+key:home/value for key,value in CONFIGS.items()})
    evidence={}
    raw={name:read_bound(home,path,private=name in ('writer','takeover','readonly_policy','control_policy','writer_guard','component'),evidence=evidence) for name,path in paths.items()}
    if digest(raw['manifest'])!=node.policy['manifest_sha256']:raise ValueError('原清单来源发生变化')
    manifest=json.loads(raw['manifest']);registered=manifest.get('files')
    if manifest.get('role')!='head' or not isinstance(registered,dict) or not 1<=len(registered)<=64:raise ValueError('入口原清单保护范围无效')
    for name,expected in registered.items():
        if not isinstance(name,str) or not Path(name).is_absolute() or not isinstance(expected,str) or re.fullmatch(r'[0-9a-f]{64}',expected) is None:raise ValueError('清单内保护文件来源无效')
        value=read_bound(home,Path(name),evidence=evidence)
        if digest(value)!=expected:raise ValueError('清单内保护文件内容已变化')
        raw['registered:'+name]=value
    for name,expected in node.policy['files'].items():
        value=read_bound(home,node.root/name,evidence=evidence)
        if digest(value)!=expected:raise ValueError('原控制源码发生变化')
        raw['legacy:'+name]=value
    raw['filesystem-evidence']=canonical(evidence).encode()
    if sum(map(len,raw.values()))>8*1024*1024:raise ValueError('入口来源整组内容超限')
    for label in ('qwen','deepseek'):
        if registered.get(str(home/CONFIGS[label]))!=digest(raw['config:'+label]):raise ValueError('问答入口源未绑定原清单')
    if registered.get(str(home/MAIN))!=digest(raw['main']):raise ValueError('入口主配置未绑定原清单')
    single_line_strings(raw['main'].decode())
    if len(re.findall(r'\binclude\b',raw['main'].decode().replace('\\','')))!=1 or len(re.findall(r'^\s*include /config/active\.conf;\s*$',raw['main'].decode(),re.M))!=1:raise ValueError('入口主配置不是唯一固定active包含')
    routes=manifest.get('production',{}).get('routes')
    if not isinstance(routes,dict) or set(routes)!={'head','production'}:raise ValueError('原向量路由模板范围无效')
    for mode in routes:
        if routes[mode]!=digest(raw['config:embedding-'+mode]):raise ValueError('原向量路由模板摘要已变化')
    active=[mode for mode in routes if routes[mode]==digest(raw['config:embedding'])]
    if len(active)!=1:raise ValueError('当前向量配置不是确切单一原模板')
    record=json.loads(raw['takeover']);after=record.get('after');before=record.get('before')
    if type(record.get('version')) is not int or record['version']!=1 or record.get('phase')!='prepared' or any(record.get(key)!=node.policy[key] for key in ('node_id','generation','role')) or not isinstance(after,dict) or set(after)!=SNAPSHOTS or not isinstance(before,dict) or set(before)!=SNAPSHOTS or not all(value is None or isinstance(value,str) for snapshot in (before,after) for value in snapshot.values()):raise ValueError('原入口保护交接基线不完整')
    base=json.loads(after['control_policy']);owner=json.loads(after['writer']);actual_owner=json.loads(raw['writer'])
    for value in (owner,actual_owner):
        if not isinstance(value,dict) or set(value)!={'version','node_id','generation','owner'} or type(value['version']) is not int or value['version']!=1 or value['node_id']!=node.policy['node_id'] or value['generation']!=node.policy['generation'] or value['owner'] not in ('legacy','manager','handoff'):raise ValueError('原入口归属记录字段或版本无效')
    if base.get('enabled') is not False or owner!=dict(version=1,node_id=node.policy['node_id'],generation=node.policy['generation'],owner='legacy') or actual_owner.get('owner') not in ('manager','legacy','handoff'):raise ValueError('原入口保护归属基线无效')
    expected=dict(after,writer=json.dumps(dict(owner,owner=actual_owner['owner']),sort_keys=True),control_policy=json.dumps(dict(base,enabled=actual_owner['owner']=='manager'),ensure_ascii=False,sort_keys=True))
    if any(raw[name].decode()!=expected[name] for name in SNAPSHOTS):raise ValueError('入口保护、策略或归属不是同一完整基线')
    reader=json.loads(raw['readonly_policy'])
    if reader.get('node_id')!=node.policy['node_id'] or reader.get('kind')!='spark' or reader.get('legacy_root')!=str(node.root) or reader.get('files')!=node.policy['files']:raise ValueError('只读和控制入口来源未同步')
    wrapper=render_wrapper('head',node.policy['node_id'],digest(raw['implementation']),digest(raw['writer_guard']))
    if wrapper.encode()!=raw['entry'] or node.policy['files'].get('spark_legacy_remote.py')!=digest(raw['implementation']):raise ValueError('原入口包装或实现来源未通过')
    writer=dict(prepared=True,owner=actual_owner['owner'],generation=node.policy['generation'])
    component=json.loads(raw['component'])
    if not isinstance(component.get('version'),str) or re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+',component['version']) is None or not isinstance(component.get('digest'),str) or re.fullmatch(r'[0-9a-f]{64}',component['digest']) is None:raise ValueError('原Node组件身份无效')
    plans={key:prepare_gate_config('embedding' if key.startswith('embedding') else key,raw['config:'+key],digest(raw['config:'+key])) for key in CONFIGS}
    findings=sum(bool(value['mode']&0o020) for value in evidence.values())
    return raw,manifest,active[0],writer,component,plans,findings


def containers(manifest,home,deadline,reader=None):
    values={}
    for label,name in CONTAINERS.items():
        expected=manifest.get('containers',{}).get(name)
        if not isinstance(expected,dict) or set(expected)!={'id','image','config_sha256'} or any(not isinstance(expected[key],str) or re.fullmatch(pattern,expected[key]) is None for key,pattern in (('id',r'[0-9a-f]{64}'),('image',r'sha256:[0-9a-f]{64}'),('config_sha256',r'[0-9a-f]{64}'))):raise ValueError('固定入口容器身份未登记')
        value=(reader or read_docker_json)('container',expected['id'],deadline=deadline)
        if not isinstance(value,dict) or value.get('Name')!='/'+name or not all(isinstance(value.get(key),dict) for key in ('Config','HostConfig','State')) or not matches(value,expected):raise ValueError('固定入口容器实际来源不匹配')
        state=value['State'];host=value['HostConfig'];mounts=value.get('Mounts');source=home/CONFIGS[label] if label!='embedding' else home/'spark-mode/production/nginx';destination='/etc/nginx/conf.d/default.conf' if label!='embedding' else '/config'
        if type(state.get('Running')) is not bool or state.get('Paused') is not False or state.get('Restarting') is not False or host.get('RestartPolicy')!=dict(Name='unless-stopped',MaximumRetryCount=0) or not isinstance(mounts,list) or len(mounts)!=1 or not isinstance(mounts[0],dict) or any(mounts[0].get(key)!=item for key,item in dict(Type='bind',Source=str(source),Destination=destination,RW=False).items()):raise ValueError('入口容器状态、停止策略或只读绑定布局未确认')
        values[label]=dict(expected,running=state['Running'],bind_sha256=digest(canonical(mounts[0]).encode()),bind_kind='file' if label!='embedding' else 'directory')
    return values


def describe(node):
    home=node.root.parent
    if node.policy['role']!='head' or node.root!=home/'spark-mode' or home.resolve()!=home or node.state_dir!=home/'.local/state/sparkmanager-control' or node.component_root.resolve()!=node.component_root:raise ValueError('该节点不支持固定入口迁移预检查')
    with read_locks(node):
        first_boot=read_boot_id();deadline=time.monotonic()+10
        first=sources(node,home);observed=containers(first[1],home,deadline)
        last_boot=read_boot_id();last_observed=containers(first[1],home,deadline);last=sources(node,home)
        if first_boot!=last_boot or first[0]!=last[0] or observed!=last_observed:raise ValueError('入口预检查期间boot、来源或容器发生变化')
        raw,manifest,mode,writer,component,plans,findings=last
        scope=dict(node_id=node.policy['node_id'],generation=node.policy['generation'],boot_id=last_boot,
                   protected_sha256=digest(canonical({name:digest(value) for name,value in raw.items()}).encode()),
                   containers=observed,writer=writer,component_version=component['version'],component_digest=component['digest'])
        return dict(ok=True,result=dict(protocol_version=1,scope='ingress_migration_precheck',**scope,source_sha256=digest(canonical(scope).encode()),active_mode=mode,
                    configurations={key:dict(before_sha256=plan['before_sha256'],after_sha256=plan['after_sha256'],candidate_sha256=plan['sha256']) for key,plan in plans.items()},
                    checked_at=time.time(),host_sources_verified=True,runtime_config_confirmed=False,legacy_adapter_update_required=True,
                    ingress_migration_protocol=2 if component['version'] in ('0.14.0','0.15.0','0.16.0') and (node.component_root/'agents/ingress_migration.py').is_file() else None,
                    permission_review_required=bool(findings),permission_findings_count=findings,source_write_guards_satisfied=not findings,
                    mutations_available=False,migration_ready=False,installed=False,services_restored=False,business_verified=False))
