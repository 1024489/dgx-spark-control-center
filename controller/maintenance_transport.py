"""维护准备的固定通道和完整来源；查询原状态不依赖新写开关。"""
import json
import re
import time
from pathlib import Path

from core.database import canonical
from core.modes import identifier
from core.system_versions import finite
from .power_transport import boot, fingerprint, REFERENCES, SCHEDULE
from .recipes import fields
from .runtime_transport import RuntimeControlTransport
from .node_client import NodeController

AUX={'head':('spark-production-router','spark-vllm-dify-proxy','spark-deepseek-dify-proxy'),'worker':('spark-production-relay',)}
PARAMS=REFERENCES|{'expected_boot','manifest_sha256','operation'}


def sha(value):return isinstance(value,str) and re.fullmatch(r'[0-9a-f]{64}',value) is not None


def description(value,node,role,generation):
    fields(value,('protocol_version','node_id','generation','manifest_sha256','supported','enabled','operations','auxiliary','reason'))
    expected=['vector_block','auxiliary_stop'] if role=='head' else ['auxiliary_stop']
    if type(value['protocol_version']) is not int or value['protocol_version']!=1 or value['node_id']!=node or value['generation']!=generation or not sha(value['manifest_sha256']) or value['supported'] is not True or type(value['enabled']) is not bool or value['operations']!=expected or value['reason']!='ready' or not isinstance(value['auxiliary'],dict) or set(value['auxiliary'])!=set(AUX[role]):raise ValueError('维护准备清单、协议或节点范围未确认')
    ids=[]
    for spec in value['auxiliary'].values():
        fields(spec,('id','image','config_sha256'))
        if not sha(spec['id']) or not isinstance(spec['image'],str) or re.fullmatch(r'sha256:[0-9a-f]{64}',spec['image']) is None or not sha(spec['config_sha256']):raise ValueError('原辅助容器身份无效')
        ids.append(spec['id'])
    if len(set(ids))!=len(ids):raise ValueError('原辅助容器身份重复')


def validate_context(value):
    fields(value,('schema_version','generation','roles','control_sha256','boot_ids','power_nodes','operations','nodes','checked_at'))
    roles=value['roles']
    if type(value['schema_version']) is not int or value['schema_version']!=1 or not identifier(value['generation']) or not sha(value['control_sha256']) or not finite(value['checked_at']) or not isinstance(roles,dict) or set(roles)!={'head','worker','business'} or not all(identifier(n) for n in roles.values()) or len(set(roles.values()))!=3:raise ValueError('维护准备完整控制范围无效')
    nodes=set(roles.values());power=value['power_nodes']
    if not isinstance(value['boot_ids'],dict) or set(value['boot_ids'])!=nodes or not all(boot(v) for v in value['boot_ids'].values()) or not isinstance(power,list) or not power or not all(isinstance(n,str) and n in (roles['head'],roles['worker']) for n in power) or len(set(power))!=len(power) or power!=sorted(power):raise ValueError('维护准备原boot或电源节点无效')
    order=[n for n in power if n!=roles['head']]+([roles['head']] if roles['head'] in power else [])
    if value['operations']!=[dict(node_id=roles['head'],operation='vector_block')]+[dict(node_id=n,operation='auxiliary_stop') for n in order] or not isinstance(value['nodes'],dict) or set(value['nodes'])!=nodes:raise ValueError('维护准备步骤或角色集合变化')
    for role,node in roles.items():
        spec=value['nodes'][node];fields(spec,('node_id','role','generation','component_version','component_digest','transport_pin','enabled','writer','description'))
        if spec['node_id']!=node or spec['role']!=role or spec['generation']!=value['generation'] or spec['component_version'] not in ('0.11.0','0.12.0','0.13.0','0.14.0','0.15.0','0.16.0') or not sha(spec['component_digest']) or not sha(spec['transport_pin']):raise ValueError('维护准备原组件来源无效')
        fields(spec['writer'],('prepared','owner','generation'))
        if type(spec['enabled']) is not bool or type(spec['writer']['prepared']) is not bool or spec['writer']['owner'] not in (None,'legacy','handoff','manager') or spec['writer']['generation'] is not None and not identifier(spec['writer']['generation']):raise ValueError('维护准备原开关或交接字段无效')
        if role=='business':
            if spec['description'] is not None:raise ValueError('业务保护节点没有电源准备动作')
        else:description(spec['description'],node,role,value['generation'])


def checked_preparation(value,original,role):
    fields(value,('protocol_version',*PARAMS,'phase','steps','vector_ingress_closed','auxiliary_stopped','services_restored','power_confirmed','business_verified'))
    operation=original['operation'];steps=['vector-marker','vector-route-drain'] if operation=='vector_block' else ['stop:'+name for name in AUX[role]]
    if type(value['protocol_version']) is not int or value['protocol_version']!=1 or any(value[k]!=original[k] for k in PARAMS) or value['phase'] not in ('prepared','unconfirmed') or not isinstance(value['steps'],list) or not all(isinstance(step,str) and step in steps for step in value['steps']) or len(set(value['steps']))!=len(value['steps']) or any(value[k] is not False for k in ('services_restored','power_confirmed','business_verified')) or type(value['vector_ingress_closed']) is not bool or type(value['auxiliary_stopped']) is not bool:raise ValueError('维护准备原回执字段或成功边界无效')
    if value['phase']=='prepared':
        if value['vector_ingress_closed']!=(role=='head') or value['auxiliary_stopped']!=(operation=='auxiliary_stop') or operation=='vector_block' and value['steps']!=steps:raise ValueError('维护准备完成步骤未确认')
    elif value['vector_ingress_closed'] or value['auxiliary_stopped']:raise ValueError('未知维护准备不能宣称已完成')
    return value


class MaintenanceControlTransport(RuntimeControlTransport):
    def ready(self):
        try:return self.client().control.get('power_maintenance') is True
        except (OSError,ValueError):return False

    def capabilities(self,client,node,write):
        role=next((r for r,n in client.control['roles'].items() if n==node),None)
        if role is None or write and client.control.get('power_maintenance') is not True:raise ValueError('维护角色或独立开关未就绪')
        caps=client.capabilities(node)
        if caps.get('component_version') not in ('0.11.0','0.12.0','0.13.0','0.14.0','0.15.0','0.16.0') or not sha(caps.get('component_digest')) or type(caps.get('enabled')) is not bool or role!='business' and (type(caps.get('maintenance_protocol')) is not int or caps['maintenance_protocol']!=1 or type(caps.get('maintenance_preparation')) is not bool):raise ValueError('维护准备组件或协议未支持')
        if write and (caps['enabled'] is not True or caps.get('writer')!=dict(prepared=True,owner='manager',generation=client.control['generation']) or role!='business' and caps['maintenance_preparation'] is not True):raise ValueError('维护准备节点尚未交接或未启用')
        return caps

    def _source(self,context,write=False):
        client=self.client()
        if write and fingerprint(client.control)!=context['control_sha256']:raise ValueError('原维护控制配置已变化')
        for node,spec in context['nodes'].items():
            caps=self.capabilities(client,node,write)
            if caps['component_version']!=spec['component_version'] or caps['component_digest']!=spec['component_digest'] or self.pin(self.client(),node)!=spec['transport_pin']:raise ValueError('原维护节点或控制身份来源改变')
        return self.local_source(context,write)

    def local_source(self,context,write=False):
        client=self.client()
        for node,spec in context['nodes'].items():
            if self.pin(client,node)!=spec['transport_pin']:raise ValueError('末次本机维护连接身份或信任库改变')
        latest=self.client()
        if write and (fingerprint(latest.control)!=context['control_sha256'] or latest.control.get('power_maintenance') is not True):raise ValueError('末次维护来源核验后原控制配置或开关改变')
        return latest

    def context(self,boot_ids,power_nodes,write=False):
        client=self.client();control=fingerprint(client.control);nodes={}
        for role,node in client.control['roles'].items():
            pin=self.pin(client,node);caps=self.capabilities(client,node,write);value=None
            if role!='business':
                response=client.exchange(node,client.request('maintenance.describe',{}),30)
                if response['ok'] is not True:raise ValueError('维护准备描述未确认')
                value=response['result'];description(value,node,role,client.control['generation'])
                if write and value['enabled'] is not True:raise ValueError('维护准备独立开关尚未开放')
            nodes[node]=dict(node_id=node,role=role,generation=client.control['generation'],component_version=caps['component_version'],component_digest=caps['component_digest'],transport_pin=pin,enabled=caps['enabled'],writer=caps.get('writer'),description=value)
        roles=client.control['roles'];power=sorted(power_nodes);order=[n for n in power if n!=roles['head']]+([roles['head']] if roles['head'] in power else [])
        result=dict(schema_version=1,generation=client.control['generation'],roles=dict(roles),control_sha256=control,boot_ids=dict(boot_ids),power_nodes=power,operations=[dict(node_id=roles['head'],operation='vector_block')]+[dict(node_id=n,operation='auxiliary_stop') for n in order],nodes=nodes,checked_at=time.time())
        validate_context(result);latest=self._source(result,write)
        for node,spec in nodes.items():
            if spec['description'] is None:continue
            response=latest.exchange(node,latest.request('maintenance.describe',{}),30)
            if response['ok'] is not True or response['result']!=spec['description']:raise ValueError('维护准备描述在采样期间改变')
        self._source(result,write)
        if fingerprint(self.client().control)!=control:raise ValueError('维护准备控制来源在采样期间变化')
        result['checked_at']=time.time();return result

    def check_context(self,context):
        current=self.context(context['boot_ids'],context['power_nodes'],write=True)
        if canonical({k:v for k,v in current.items() if k!='checked_at'})!=canonical({k:v for k,v in context.items() if k!='checked_at'}):raise ValueError('维护准备原来源或清单发生变化')
        return self._source(context,True)

    def recovery_interlocks(self,node,task_id,current_boot,actions,*,clock=time.time,monotonic=time.monotonic):
        """按当前固定通道只读原意图；返回证据，不授予恢复动作权限。"""
        client=self.client();generation=client.control['generation']
        if node not in client.control['roles'].values() or not isinstance(task_id,str) or re.fullmatch(r'[0-9a-f]{32}',task_id) is None or not boot(current_boot) or not isinstance(actions,list) or len(actions)>64:raise ValueError('恢复联锁节点或原任务范围无效')
        actions=json.loads(canonical(actions));states={};power=[]
        action_fields=REFERENCES|{'operation','target','expected_boot','require_blocked'}
        for item in actions:
            if not isinstance(item,dict) or set(item)!={'kind','params'} or item['kind'] not in ('action','maintenance.prepare','power.schedule') or not isinstance(item['params'],dict):raise ValueError('恢复原意图格式无效')
            params=item['params'];kind=item['kind'];expected=action_fields if kind=='action' else PARAMS if kind=='maintenance.prepare' else SCHEDULE
            if set(params)!=expected or params.get('node_id')!=node or params.get('generation')!=generation or params.get('task_id')!=task_id or not isinstance(params.get('action_id'),str) or re.fullmatch(r'[0-9a-f]{32}',params['action_id']) is None or params['action_id'] in states:raise ValueError('恢复原意图身份或编号无效')
            states[params['action_id']]='confirmed' if kind=='action' else 'prepared' if kind=='maintenance.prepare' else None
            if kind=='power.schedule':power.append(params['action_id'])
        if len(power)>1:raise ValueError('恢复节点电源意图重复')
        def source():
            current=self.client();control_sha=fingerprint(current.control);pin=self.pin(current,node);caps=current.capabilities(node)
            if caps.get('component_version')!='0.16.0' or not sha(caps.get('component_digest')) or caps.get('enabled') is not True or caps.get('writer')!=dict(prepared=True,owner='manager',generation=generation) or type(caps.get('maintenance_recovery_interlock_protocol')) is not int or caps['maintenance_recovery_interlock_protocol']!=1 or caps.get('maintenance_recovery_interlocks') is not True:raise ValueError('节点恢复联锁来源或协议不可用')
            latest=self.client()
            if fingerprint(latest.control)!=control_sha or self.pin(latest,node)!=pin:raise ValueError('节点恢复联锁本地来源已变化')
            return latest,dict(node_id=node,generation=generation,component_version=caps['component_version'],component_digest=caps['component_digest'],transport_pin=pin,control_sha256=control_sha)
        before=clock();started=monotonic()
        if not finite(before) or not finite(started):raise ValueError('恢复联锁采样时间无效')
        client,origin=source();sampled=monotonic()
        if not finite(sampled) or sampled<started or sampled-started>=45:raise ValueError('恢复联锁采样已超时')
        request=client.request('maintenance.recovery.interlocks',dict(task_id=task_id,expected_boot=current_boot,actions=actions))
        response=client.exchange(node,request,45-(sampled-started));_,after_source=source();after=clock();ended=monotonic()
        if origin!=after_source or not finite(after) or after<before or after-before>45 or not finite(ended) or ended<sampled or ended-started>45:raise ValueError('恢复联锁采样期间来源或时间改变')
        if response['ok'] is not True:raise ValueError('节点恢复联锁未确认')
        value=response['result'];fields(value,('node_id','generation','task_id','current_boot','power_state','action_states','runtime_driver_verified','current_services_verified','execution_available','services_restored','business_verified','scope','checked_at','runtime_ledger_checked'))
        if any(value[k]!=v for k,v in (('node_id',node),('generation',generation),('task_id',task_id),('current_boot',current_boot),('scope','maintenance_recovery_interlocks'))) or not finite(value['checked_at']) or not before-30<=value['checked_at']<=after+30 or value['runtime_ledger_checked'] is not True or any(value[k] is not False for k in ('runtime_driver_verified','current_services_verified','execution_available','services_restored','business_verified')):raise ValueError('恢复联锁回执来源、时间或结果边界无效')
        found=value['action_states'];power_state=value['power_state']
        if not isinstance(found,dict) or set(found)!=set(states) or (power_state not in ('cancelled','rejected','released') if power else power_state!='no_intent'):raise ValueError('恢复联锁动作或电源范围不符')
        if any(found[k]!=(power_state if k in power else expected) for k,expected in states.items()):raise ValueError('恢复联锁动作状态不符')
        return dict(source=origin,evidence=value)

    def action_client(self,store,task_id,context,admit):
        return _MaintenanceActionClient(self,store,task_id,context,admit)

    def exchange(self,node,request,context,*,original=None,admit=None):
        validate_context(context);fields(request,('version','id','method','params'));method=request['method'];params=request['params'];original=params if method=='maintenance.prepare' else original
        if node not in context['nodes'] or context['nodes'][node]['role']=='business' or type(request['version']) is not int or request['version']!=1 or not identifier(request['id']) or method not in ('maintenance.prepare','maintenance.status') or not isinstance(original,dict) or set(original)!=PARAMS or original['node_id']!=node or original['generation']!=context['generation'] or original['expected_boot']!=context['boot_ids'][node] or original['manifest_sha256']!=context['nodes'][node]['description']['manifest_sha256'] or dict(node_id=node,operation=original['operation']) not in context['operations'] or any(not isinstance(original[k],str) or re.fullmatch(r'[0-9a-f]{32}',original[k]) is None for k in ('task_id','action_id')):raise ValueError('维护准备只接受冻结的原节点、步骤和请求')
        if not isinstance(params,dict) or set(params)!=(PARAMS if method=='maintenance.prepare' else REFERENCES) or any(params[k]!=original[k] for k in params):raise ValueError('维护原请求不匹配')
        client=self._source(context,method=='maintenance.prepare')
        if method=='maintenance.prepare':
            client=self.check_context(context)
            if admit is not None:admit()
            client=self.local_source(context,True)
        response=client.exchange(node,request,600 if method=='maintenance.prepare' else 45);self._source(context,False);role=context['nodes'][node]['role']
        if method=='maintenance.prepare':
            if 'result' in response:checked_preparation(response['result'],original,role)
            if response['ok'] is True and response.get('result',{}).get('phase')!='prepared':raise ValueError('维护准备正回执未完成')
        elif response['ok'] is True:
            value=response['result'];fields(value,('action_id','status','response'))
            if value['action_id']!=original['action_id'] or value['status'] not in ('running','succeeded','unconfirmed') or value['response'] is not None and not isinstance(value['response'],dict):raise ValueError('维护原状态身份或阶段无效')
            if value['response'] is not None:
                saved=value['response']
                if type(saved.get('ok')) is not bool:raise ValueError('维护原状态回执无效')
                if 'result' in saved:checked_preparation(saved['result'],original,role)
                if value['status']=='succeeded' and (saved['ok'] is not True or saved.get('result',{}).get('phase')!='prepared'):raise ValueError('维护原状态不能冒认为已完成')
            elif value['status']=='succeeded':raise ValueError('维护成功状态没有原回执')
        return response


class _MaintenanceActionClient(NodeController):
    def __init__(self,transport,store,task_id,context,admit):
        super().__init__(transport.root,store,task_id,home=transport.home,runner=transport.runner)
        self.transport,self.context,self.admit=transport,context,admit

    def exchange(self,node,request,timeout):
        if request['method']=='action':
            self.transport.check_context(self.context);self.admit();client=self.transport.local_source(self.context,True)
        else:client=self.transport._source(self.context,False)
        value=client.exchange(node,request,timeout);self.transport._source(self.context,False);return value


def configure_maintenance_transport(service,root,*,home=None,runner=None):
    service.preparation_transport=None
    if service.read_only or not (Path(root)/'control.json').exists():return
    try:service.preparation_transport=MaintenanceControlTransport(root,home=home,**({} if runner is None else {'runner':runner}))
    except (OSError,ValueError):return
