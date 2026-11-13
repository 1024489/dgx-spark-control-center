"""固定维护入口与辅助停止；不执行电源、任意命令或自动恢复。"""
import hashlib
import http.client
import json
import os
import re
import stat
import time

from core.database import canonical
from .model_inventory import matches
from .model_runtime import read_docker_json
from .power_control import REFERENCES, boot, read_policy, validate_policy
from .runtime_control import operation_lock
from .runtime_sandbox import require_settled

NAMES={'head':{'spark-deepseek-v4-flash','spark-vllm-dify-proxy','spark-deepseek-dify-proxy','spark-qwen38-daily','spark-production-router'},'worker':{'spark-deepseek-v4-flash','spark-production-relay','spark-qwen38-daily','spark-production-adapter','spark-production-embedding'}}
AUX={'head':('spark-production-router','spark-vllm-dify-proxy','spark-deepseek-dify-proxy'),'worker':('spark-production-relay',)}
PARAMS=REFERENCES|{'expected_boot','manifest_sha256','operation'}
MARKER='/tmp/spark-usage-embedding-maintenance'
SCHEMA='''CREATE TABLE IF NOT EXISTS maintenance_steps(action_id TEXT NOT NULL REFERENCES node_actions(action_id),name TEXT NOT NULL,request TEXT NOT NULL,status TEXT NOT NULL,result TEXT,PRIMARY KEY(action_id,name));'''


def probe_blocked():
    connection=http.client.HTTPConnection('127.0.0.1',8012,timeout=5)
    try:
        connection.request('GET','/v1/embeddings',headers={'Connection':'close'});response=connection.getresponse()
        try:return response.status==503
        finally:response.close()
    finally:connection.close()


def manifest(node):
    read_policy(node);node.check_pins();descriptor=os.open(node.root/'manifest.json',os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    try:
        info=os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size>1024*1024:raise ValueError('维护清单文件类型或大小无效')
        raw=os.read(descriptor,1024*1024+1)
        if len(raw)!=info.st_size or hashlib.sha256(raw).hexdigest()!=node.policy['manifest_sha256']:raise ValueError('维护清单读取内容与原摘要不符')
    finally:os.close(descriptor)
    value=json.loads(raw);containers=value.get('containers');role=node.policy['role']
    if role not in NAMES or value.get('role')!=role or not isinstance(containers,dict) or set(containers)!=NAMES[role]:raise ValueError('维护只支持明确登记的既有容器组合')
    ids=[]
    for name,spec in containers.items():
        if not isinstance(spec,dict) or set(spec)!={'id','image','config_sha256'} or any(not isinstance(spec[k],str) or re.fullmatch(pattern,spec[k]) is None for k,pattern in (('id',r'[0-9a-f]{64}'),('image',r'sha256:[0-9a-f]{64}'),('config_sha256',r'[0-9a-f]{64}'))):raise ValueError('维护容器身份不完整')
        ids.append(spec['id'])
    if len(set(ids))!=len(ids):raise ValueError('维护容器身份重复')
    return containers


def describe(node):
    role=node.policy['role'];supported=True;containers={}
    try:containers=manifest(node)
    except ValueError:supported=False
    writer=node.writer_state()
    return dict(ok=True,result=dict(protocol_version=1,node_id=node.policy['node_id'],generation=node.policy['generation'],manifest_sha256=node.policy['manifest_sha256'],supported=supported,enabled=supported and node.policy['enabled'] is True and node.policy.get('power',{}).get('enabled') is True and writer==dict(prepared=True,owner='manager',generation=node.policy['generation']),operations=(['vector_block','auxiliary_stop'] if role=='head' else ['auxiliary_stop']) if supported else [],auxiliary={name:containers[name] for name in AUX.get(role,())} if supported else {},reason='ready' if supported else 'unsupported_manifest'))


def validate(node,params,reference=False):
    if node.policy['role'] not in NAMES or not isinstance(params,dict) or set(params)!=(REFERENCES if reference else PARAMS):raise ValueError('维护节点或请求字段无效')
    node.validate_params({k:params[k] for k in REFERENCES},receipt=True)
    if not reference and (not boot(params['expected_boot']) or params['manifest_sha256']!=node.policy['manifest_sha256'] or params['operation'] not in ('vector_block','auxiliary_stop') or params['operation']=='vector_block' and node.policy['role']!='head'):raise ValueError('维护原启动身份、清单或阶段无效')


def authority(node):
    current=read_policy(node);validate_policy(current.get('power'))
    if current['enabled'] is not True or current['power']['enabled'] is not True:raise ValueError('维护独立开关未开放')
    node.check_pins();node.require_writer();read_policy(node)


def observed(node,params,containers):
    authority(node);raw=node.invoke('status');resources=raw.get('resources');values=raw.get('containers');engines=raw.get('engines');role=node.policy['role']
    if raw.get('role')!=role or raw.get('files_match') is not True or not isinstance(resources,dict) or resources.get('boot_id')!=params['expected_boot'] or not isinstance(values,dict) or set(values)!=set(containers) or any(not isinstance(v,dict) or v.get('identity_matches') is not True or type(v.get('running')) is not bool for v in values.values()) or not isinstance(engines,dict) or not engines:raise ValueError('维护当前清单身份、boot或状态未知')
    if params['operation']=='auxiliary_stop':
        if any(not isinstance(v,dict) or v.get('running') is not False for v in engines.values()) or any(values[name]['running'] for name in set(containers)-set(AUX[role])):raise ValueError('逻辑服务尚未停止，拒绝辅助停止')
    if role=='head':
        gates=raw.get('gates')
        if not isinstance(gates,dict) or set(gates)!={'qwen','deepseek'} or any(gates[k]!='blocked' and values[proxy]['running'] for k,proxy in (('qwen','spark-vllm-dify-proxy'),('deepseek','spark-deepseek-dify-proxy'))):raise ValueError('问答入口未保持关闭')
        if params['operation']=='vector_block':
            route=raw.get('route')
            if not isinstance(route,dict) or route.get('verified') is not True or route.get('mode') not in ('head','production') or not values['spark-production-router']['running']:raise ValueError('向量路由来源未确认')
        elif values['spark-production-router']['running'] and not probe_blocked():raise ValueError('向量入口未保持关闭')
    else:
        video=raw.get('video')
        if not isinstance(video,dict) or video.get('active') is not False or video.get('service_state')!='inactive' or video.get('blocked') is not True or video.get('error'):raise ValueError('视频未停止或入口未知')
    authority(node);return raw


def inspect(node,params,containers,name):
    value=read_docker_json('container',containers[name]['id'],deadline=time.monotonic()+10)
    state=value.get('State') if isinstance(value,dict) else None
    if not isinstance(value,dict) or value.get('Name')!='/'+name or not matches(value,containers[name]) or not isinstance(state,dict) or type(state.get('Running')) is not bool or state.get('Paused') is not False or state.get('Restarting') is not False or state.get('Status')!=('running' if state['Running'] else 'exited') and (state['Running'] or state.get('Status')!='created'):raise ValueError('固定辅助容器实际身份或状态改变')
    observed(node,params,containers);return state['Running']


def original(store,params):
    with store.connect() as db:row=db.execute('SELECT * FROM node_actions WHERE action_id=?',(params['action_id'],)).fetchone()
    if row is None:raise ValueError('原维护节点意图不存在')
    request=json.loads(row['request'])
    if request.get('kind')!='maintenance.prepare' or any(request.get(k)!=v for k,v in params.items()):raise ValueError('原维护意图绑定不符')
    return row


def status(node,params):
    validate(node,params,True);row=original(node.journal(),params)
    return dict(ok=True,result=dict(action_id=params['action_id'],status=row['status'],response=json.loads(row['result']) if row['result'] is not None else None))


def run(node,params):
    validate(node,params);params=json.loads(canonical(params));encoded=canonical(dict(params,kind='maintenance.prepare'))
    with operation_lock(node,power_action=params['action_id']):
        store=node.journal()
        with store.connect() as db:row=db.execute('SELECT * FROM node_actions WHERE action_id=?',(params['action_id'],)).fetchone()
        if row is not None:
            original(store,params)
            return json.loads(row['result']) if row['result'] is not None else dict(ok=False,error=dict(code='needs_attention',message='原维护步骤未确认，未重发'))
        with store.connect() as db:
            if db.execute("SELECT 1 FROM node_actions WHERE status IS NOT 'succeeded' LIMIT 1").fetchone():raise ValueError('节点有未确认原动作，拒绝维护准备')
        containers=manifest(node);raw=observed(node,params,containers);require_settled(node.state_dir/'runtime');role=node.policy['role']
        for name in AUX[role]:inspect(node,params,containers,name)
        if params['operation']=='auxiliary_stop' and role=='head':
            with store.connect() as db:rows=db.execute("SELECT request,result FROM node_actions WHERE status='succeeded'").fetchall()
            if not any((request:=json.loads(row['request'])).get('kind')=='maintenance.prepare' and request.get('operation')=='vector_block' and all(request.get(k)==params[k] for k in ('node_id','generation','task_id','expected_boot','manifest_sha256')) and json.loads(row['result']).get('result',{}).get('vector_ingress_closed') is True for row in rows):raise ValueError('没有原任务向量入口关闭回执')
        observed(node,params,containers)
        with store.connect(write=True,exclusive=True) as db:
            authority(node);db.execute('INSERT INTO node_actions VALUES (?,?,?,NULL)',(params['action_id'],encoded,'running'));db.execute(SCHEMA)
        completed=[]
        def current():
            value=observed(node,params,containers)
            if params['operation']=='vector_block' and value['route']['mode']!=raw['route']['mode']:raise ValueError('原维护向量路由模式发生变化')
            return value
        def step(name,request,effect,verify,check):
            current()
            with store.connect(write=True,exclusive=True) as db:
                authority(node);db.execute('INSERT INTO maintenance_steps VALUES (?,?,?,?,NULL)',(params['action_id'],name,canonical(request),'running'))
            current()
            if not check():raise ValueError('维护写入前最后容器身份或运行状态改变')
            effect()
            if not verify():raise ValueError('维护原步骤完成状态未确认')
            current()
            with store.connect(write=True,exclusive=True) as db:
                current();db.execute("UPDATE maintenance_steps SET status='confirmed',result=? WHERE action_id=? AND name=?",(canonical(dict(confirmed=True)),params['action_id'],name))
            completed.append(name)
        def command(args,timeout):
            result=node.runner(['/usr/bin/docker','--host=unix:///var/run/docker.sock',*args],capture_output=True,text=True,timeout=timeout,env={'PATH':'/usr/sbin:/usr/bin:/sbin:/bin','LC_ALL':'C'})
            if result.returncode:raise ValueError('固定维护命令回执未确认')
            if not isinstance(result.stdout,str) or len(result.stdout.encode())>65536:raise ValueError('固定维护命令输出无效')
            return result.stdout
        def publish(response,state):
            with store.connect(write=True,exclusive=state=='succeeded') as db:
                if state=='succeeded':
                    if params['operation']=='auxiliary_stop':
                        for name in AUX[role]:
                            if inspect(node,params,containers,name):raise ValueError('原辅助容器重新运行，不能确认整组停止')
                        latest=current()
                        if any(latest['containers'][name]['running'] for name in AUX[role]):raise ValueError('末次整组辅助停止回读未确认')
                    else:
                        if not probe_blocked():raise ValueError('最终向量入口关闭未确认')
                        current()
                db.execute('UPDATE node_actions SET status=?,result=? WHERE action_id=?',(state,canonical(response),params['action_id']))
        try:
            if params['operation']=='vector_block':
                identity=containers['spark-production-router']['id']
                def check():
                    running=inspect(node,params,containers,'spark-production-router');current();return running
                step('vector-marker',dict(container_id=identity,marker=MARKER),lambda:command(['exec',identity,'touch',MARKER],10),probe_blocked,check)
                def workers():
                    text=command(['top',identity,'-eo','pid,args'],10);values=set()
                    for line in text.splitlines()[1:]:
                        if 'nginx: worker process' in line:
                            first=line.split(None,1)[0]
                            if not first.isdigit() or int(first)<=0:raise ValueError('原nginx进程身份无效')
                            values.add(int(first))
                    if not values or len(values)>128:raise ValueError('nginx工作进程未知')
                    return values
                previous=workers();mode=raw['route']['mode']
                def reload():
                    command(['exec',identity,'nginx','-t','-c','/config/nginx.conf'],15)
                    if not check():raise ValueError('重载前原入口已停止')
                    command(['exec',identity,'nginx','-s','reload','-c','/config/nginx.conf'],15)
                def drained():
                    deadline=time.monotonic()+120
                    while True:
                        current()
                        if not previous.intersection(workers()) and probe_blocked():return True
                        if time.monotonic()>=deadline:return False
                        time.sleep(1)
                step('vector-route-drain',dict(mode=mode,container_id=identity,old_workers=sorted(previous)),reload,drained,check)
            else:
                for name in AUX[role]:
                    if not inspect(node,params,containers,name):continue
                    identity=containers[name]['id'];signal='SIGQUIT' if name in ('spark-production-router','spark-production-relay') else 'SIGTERM'
                    step('stop:'+name,dict(container_id=identity,signal=signal,timeout=-1),lambda:command(['stop','--signal',signal,'--timeout','-1',identity],120),lambda:not inspect(node,params,containers,name),lambda:inspect(node,params,containers,name))
            result=dict(protocol_version=1,**params,phase='prepared',steps=completed,vector_ingress_closed=role=='head',auxiliary_stopped=params['operation']=='auxiliary_stop',services_restored=False,power_confirmed=False,business_verified=False);response=dict(ok=True,result=result)
            publish(response,'succeeded');return response
        except Exception:
            response=dict(ok=False,error=dict(code='needs_attention',message='原维护步骤或回执未确认，保留原意图；未重发或恢复'),result=dict(protocol_version=1,**params,phase='unconfirmed',steps=completed,vector_ingress_closed=False,auxiliary_stopped=False,services_restored=False,power_confirmed=False,business_verified=False))
        publish(response,'unconfirmed')
        return response
