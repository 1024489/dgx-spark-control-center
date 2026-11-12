"""空闲问答绑定的GPU节点入口；入口暂停由协调任务负责，本模块不切服务。"""
import hashlib
import json
import math
import os
import re
import stat
from pathlib import Path

from core.database import canonical
from core.model_sources import source_parameters
from core.model_validation import model_validation_budget, validate_model_validation_profile
from .model_inventory import asset, model_files, declared_engine_bindings
from .model_runtime import read_boot_id
from .model_sandbox import ModelInferenceProbe
from .runtime_control import operation_lock, available_memory
from .runtime_sandbox import _DockerAPI, require_settled
from .weight_files import build_manifest, hash_busy


def system_memory():
    values={}
    for line in Path('/proc/meminfo').read_text().splitlines():
        if re.fullmatch(r'(?:MemTotal|MemAvailable):\s+[0-9]+ kB',line):
            key=line.split(':')[0]
            if key in values: raise ValueError('内存采样重复')
            values[key]=int(line.split()[1])*1024
    if set(values)!={'MemTotal','MemAvailable'}: raise ValueError('内存采样不完整')
    return {'total':values['MemTotal'],'available':values['MemAvailable']}


def validate(node,params):
    if node.policy['role']!='worker' or not isinstance(params,dict) or set(params)!={'node_id','generation','task_id','action_id','expected_boot','source','manifest_sha256','profile'}:
        raise ValueError('此GPU驱动只支持已登记的空闲工作节点')
    node.validate_params({key:params[key] for key in ('node_id','generation','task_id','action_id')},receipt=True)
    if not re.fullmatch(r'[0-9a-f]{32}',params['action_id']) or not isinstance(params['expected_boot'],str) or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}',params['expected_boot']): raise ValueError('模型节点动作或启动身份无效')
    source=params['source']
    if not isinstance(source,dict) or set(source)!={'container_id','image_id','container_config_sha256','model_config_sha256','model_config_file_identity'}: raise ValueError('模型验证只接受已固定的来源身份')
    for key,prefix in (('container_id',''),('image_id','sha256:'),('container_config_sha256',''),('model_config_sha256','')):
        if not isinstance(source[key],str) or not re.fullmatch(re.escape(prefix)+r'[0-9a-f]{64}',source[key]): raise ValueError('模型来源摘要无效')
    identity=source['model_config_file_identity']
    if not isinstance(identity,dict) or set(identity)!={'device','inode','size','mtime_ns'} or any(type(value) is not int or value<0 for value in identity.values()) or not 1<=identity['size']<=1024*1024: raise ValueError('模型配置文件身份无效')
    if not isinstance(params['manifest_sha256'],str) or not re.fullmatch(r'[0-9a-f]{64}',params['manifest_sha256']): raise ValueError('模型权重清单摘要无效')
    validate_model_validation_profile(params['profile'])
    if params['profile']['node_id']!=node.policy['node_id']: raise ValueError('模型配置不能跨节点使用')


def authority(node,params):
    """清理仍要求原权限和代码身份；来源数据变化不阻止删除自己的只读容器。"""
    path=node.state_dir/'policy.json';info=path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_mode&0o077 or info.st_nlink!=1 or info.st_size>65536 or canonical(json.loads(path.read_text()))!=canonical(node.policy) or node.policy['enabled'] is not True: raise ValueError('模型控制权限已变化')
    for name,digest in node.policy['files'].items():
        path=node.root/name
        if path.is_symlink() or hashlib.sha256(path.read_bytes()).hexdigest()!=digest: raise ValueError('模型控制代码身份变化')
    node.require_writer()
    if read_boot_id()!=params['expected_boot']: raise ValueError('模型验证节点已重启')
    return True


def source_context(node,params,api):
    node.check_pins()
    manifest_path=node.root/'manifest.json'
    if manifest_path.stat().st_size>1024*1024: raise ValueError('部署清单超过限制')
    document=json.loads(manifest_path.read_text());containers=document.get('containers');source=params['source']
    expected={'id':source['container_id'],'image':source['image_id'],'config_sha256':source['container_config_sha256']}
    if document.get('role')!='worker' or not isinstance(containers,dict): raise ValueError('模型来源节点登记无效')
    names=[name for name,value in containers.items() if value==expected]
    if len(names)!=1 or declared_engine_bindings(node.policy).get('qwen')!=names[0]: raise ValueError('此来源不属于已支持的固定问答绑定')
    observed=api.request('GET','/containers/'+source['container_id']+'/json')
    value=asset(observed,expected,'legacy_manifest')
    if value['identity_matches'] is not True or value['state']!='stopped': raise ValueError('验证来源容器须保持原身份并停止')
    base=source_parameters(value['parameters']);target=params['profile']['target_parameters'];mutable={'max_model_len','gpu_memory_utilization','distributed_executor_backend'}
    if canonical({k:v for k,v in base.items() if k not in mutable})!=canonical({k:v for k,v in target.items() if k not in mutable}): raise ValueError('模型目标改变了不允许覆盖的来源参数')
    value['model_files']=model_files(value);weights=build_manifest(value)
    if canonical(weights['source'])!=canonical(source) or weights['manifest_sha256']!=params['manifest_sha256']: raise ValueError('原模型配置或权重清单身份已变化')
    return value['model_files']['resolved_model_path'],containers


def cpu_auxiliary(value,expected):
    """已登记辅助容器只允许普通runc、无设备权限和只读配置挂载。"""
    observed=asset(value,expected,'legacy_manifest')
    if observed['identity_matches'] is not True or observed['state']!='running' or observed['parameters'].get('model'):raise ValueError('辅助容器身份或类型未知')
    host=value['HostConfig']
    if host.get('Runtime')!='runc' or host.get('Privileged') is not False or host.get('PidMode')!='' or host.get('IpcMode')!='private' or any(host.get(key) not in (None,[]) for key in ('Devices','DeviceRequests','DeviceCgroupRules','CapAdd')):
        raise ValueError('辅助容器具有设备、额外权限或共享进程条件')
    environment=value['Config'].get('Env',[])
    if not isinstance(environment,list) or not all(isinstance(item,str) for item in environment):raise ValueError('辅助容器环境无法核对')
    for name,allowed in (('NVIDIA_VISIBLE_DEVICES',('','void','none')),('CUDA_VISIBLE_DEVICES',('','-1'))):
        values=[item.split('=',1)[1] for item in environment if item.startswith(name+'=')]
        if len(values)>1 or any(item not in allowed for item in values):raise ValueError('辅助容器声明了GPU可见设备')
    mounts=value.get('Mounts')
    if not isinstance(mounts,list) or len(mounts)>8:raise ValueError('辅助容器挂载无法核对')
    for mount in mounts:
        source,destination=mount.get('Source'),mount.get('Destination')
        if mount.get('Type')!='bind' or mount.get('RW') is not False or any(not isinstance(path,str) or not path.startswith('/') or '..' in Path(path).parts or len(path)>4096 or any(ord(char)<32 for char in path) for path in (source,destination)):
            raise ValueError('辅助容器只允许只读配置挂载')
        path=Path(source);resolved=path.resolve(strict=True);info=path.lstat()
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)) or any(target==Path('/') or any(target.is_relative_to(Path(root)) for root in ('/dev','/proc','/sys','/run')) for target in (resolved,Path(destination))):
            raise ValueError('辅助容器挂载包含设备或系统目录')
        if stat.S_ISDIR(info.st_mode):
            descriptor=os.open(path,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
            try:
                before=os.fstat(descriptor)
                with os.scandir(descriptor) as entries:
                    for count,entry in enumerate(entries):
                        child=entry.stat(follow_symlinks=False)
                        if count>=128 or not stat.S_ISREG(child.st_mode) or child.st_dev!=before.st_dev:raise ValueError('辅助配置目录仅支持128个普通配置文件，不允许socket、符号链接或子目录')
                identity=lambda value:(value.st_dev,value.st_ino,value.st_mtime_ns,value.st_ctime_ns)
                if identity(info)!=identity(before) or identity(before)!=identity(os.fstat(descriptor)) or identity(before)!=identity(path.lstat()):raise ValueError('辅助配置目录读取期间变化')
            finally:os.close(descriptor)


def idle(node,params,registered,api):
    value=node.invoke('status')
    resources=value.get('resources')
    if value.get('files_match') is not True or not isinstance(resources,dict) or resources.get('boot_id')!=params['expected_boot']: raise ValueError('模型验证状态身份未知')
    containers=value.get('containers');engines=value.get('engines');video=value.get('video')
    if not isinstance(containers,dict) or set(containers)!=set(registered) or any(not isinstance(item,dict) or item.get('identity_matches') is not True or type(item.get('running')) is not bool for item in containers.values()): raise ValueError('工作节点容器状态或身份未知')
    for name,item in containers.items():
        if item['running']:cpu_auxiliary(api.request('GET','/containers/'+registered[name]['id']+'/json'),registered[name])
    if not isinstance(engines,dict) or not engines or any(not isinstance(item,dict) or item.get('running') is not False for item in engines.values()): raise ValueError('工作节点引擎未空闲')
    if not isinstance(video,dict) or video.get('blocked') is not True or video.get('error') or video.get('service_state') not in ('active','inactive') or type(video.get('active')) is not bool or video['active']!=(video['service_state']=='active'): raise ValueError('视频入口未暂停或状态未知')
    if video['active']:
        if video.get('gate_loaded') is not True: raise ValueError('视频队列守卫未就绪')
        for key in ('running','waiting'):
            count=video.get(key)
            if type(count) not in (int,float) or not math.isfinite(count) or count!=0: raise ValueError('视频任务未排空或队列未知')


def run(node,params,*,recover=False):
    validate(node,params);params=json.loads(canonical(params));encoded=canonical(dict(params,kind='model.probe'));action=params['action_id']
    with operation_lock(node):
        authority(node,params);store=node.journal()
        with store.connect() as db:row=db.execute('SELECT * FROM node_actions WHERE action_id=?',(action,)).fetchone()
        if row is not None:
            if row['request']!=encoded: raise ValueError('原节点意图已绑定不同模型请求')
            if row['status']=='succeeded': return json.loads(row['result'])
            if not recover:return json.loads(row['result']) if row['result'] else {'ok':False,'error':{'code':'needs_attention','message':'原模型动作未确认，仅可查询或显式清理'}}
        elif recover:raise ValueError('原模型节点意图不存在，未创建或启动')
        if row is None:require_settled(node.state_dir/'runtime')
        api=_DockerAPI()
        def execution_guard():
            authority(node,params)
            try:
                _,registered=source_context(node,params,api);idle(node,params,registered,api)
                if hash_busy(Path.home()/'.local/state/sparkmanager-node'):return False
                authority(node,params);return True
            except (OSError,ValueError,TypeError,KeyError):return False
        context=None
        if row is None:
            model_path,registered=source_context(node,params,api);idle(node,params,registered,api)
            if hash_busy(Path.home()/'.local/state/sparkmanager-node'):raise ValueError('节点正在读取权重，尚未开始GPU验证')
            memory=system_memory();model_validation_budget(params['profile'],memory)
            context={'profile':params['profile'],'model_path':model_path,'config_sha256':params['source']['model_config_sha256'],'manifest_sha256':params['manifest_sha256'],'memory':memory}
        probe=ModelInferenceProbe(node.state_dir/'runtime',images=[params['source']['image_id']],guard=lambda:authority(node,params),
            context=context,source_guard=execution_guard,memory_reader=available_memory,api=api,boot_reader=read_boot_id)
        if row is None:
            if probe.record_exists(action):raise ValueError('存在原驱动记录但没有节点意图，不能重新绑定')
            with store.connect(write=True) as db:db.execute('INSERT INTO node_actions VALUES (?,?,?,NULL)',(action,encoded,'running'))
        try:
            if recover and not probe.record_exists(action):
                authority(node,params)
                if api.request('GET','/containers/spark-manager-runtime-'+action+'/json') is not None: raise ValueError('没有原驱动记录但出现同名对象，不能接管或删除')
                authority(node,params)
                value=probe._result(action,params['source']['image_id'],params['expected_boot'],
                    {'profile':params['profile'],'manifest_sha256':params['manifest_sha256']},None,{'probe':None,'reason':'driver_not_started'},True)
            else:value=(probe.recover if recover else probe.run)(action,params['source']['image_id'],params['expected_boot'])
            if value.get('origin')!='isolated_model_validation' or value.get('action_id')!=action or value.get('image_id')!=params['source']['image_id'] or value.get('boot_id')!=params['expected_boot'] or value.get('profile_sha256')!=hashlib.sha256(canonical(params['profile']).encode()).hexdigest() or value.get('manifest_sha256')!=params['manifest_sha256'] or value.get('deployment_verified') is not False or value.get('deployable') is not False: raise ValueError('模型驱动回执与原请求不符')
            complete=value.get('status') in ('succeeded','failed') and value.get('cleanup_confirmed') is True
            response={'ok':complete,'result':dict(value,node_id=params['node_id'],generation=params['generation'],task_id=params['task_id'],source=params['source'])}
            if not complete:response['error']={'code':'model_cleanup_unconfirmed','message':'原模型容器清理未确认，保留原编号及资源锁'}
        except Exception:response={'ok':False,'error':{'code':'operation_unconfirmed','message':'原模型动作未确认，未重新创建或启动'}}
        try:
            with store.connect(write=True) as db:db.execute('UPDATE node_actions SET status=?,result=? WHERE action_id=?',('succeeded' if response['ok'] else 'unconfirmed',canonical(response),action))
        except Exception:return {'ok':False,'error':{'code':'receipt_unconfirmed','message':'模型动作回执保存未确认，保留原意图'}}
        return response
