"""协调电源固定通道；新安排绑定授权窗口，原查询及取消不依赖写开关。"""
import hashlib
from pathlib import Path
import re
import time

from core.database import canonical
from core.modes import identifier
from core.system_versions import finite
from .recipes import fields
from .runtime_transport import RuntimeControlTransport

REFERENCES={'node_id','generation','task_id','action_id'}
SCHEDULE=REFERENCES|{'action','expected_boot'}


def boot(value):
    return isinstance(value,str) and re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}',value) is not None


def fingerprint(value):return hashlib.sha256(canonical(value).encode()).hexdigest()


def checked_receipt(value,original):
    required=SCHEDULE|{'protocol_version','phase','unit','created_at','not_before','cancel_before','current_boot','execution_revoked','timer_stop_confirmed','power_confirmed','business_verified'}
    unit='spark-maint-'+hashlib.sha256((original['node_id']+':'+original['action_id']).encode()).hexdigest()
    if not isinstance(value,dict) or set(value)!=required or any(value[key]!=original[key] for key in SCHEDULE) or type(value['protocol_version']) is not int or value['protocol_version']!=1 or value['unit']!=unit or value['phase'] not in ('prepared','arranged','unconfirmed','cancelled','rejected','firing','sent') or not finite(value['created_at']) or value['not_before']!=value['created_at']+60 or value['cancel_before']!=value['created_at']+55 or not boot(value['current_boot']) or type(value['execution_revoked']) is not bool or value['execution_revoked']!=(value['phase']=='cancelled') or type(value['timer_stop_confirmed']) is not bool or value['power_confirmed'] is not False or value['business_verified'] is not False:raise ValueError('原电源回执身份、阶段或成功边界不符')


def checked_completion(value,original,expected=None):
    fields(value,('protocol_version','scope',*REFERENCES,'recovery_id','recovery_boot','original_expected_boot','root_receipt','interlock_released','completed_at','power_confirmed','services_restored','business_verified'))
    if type(value['protocol_version']) is not int or value['protocol_version']!=1 or value['scope']!='power_interlock_release' or any(value[key]!=original[key] for key in REFERENCES) or not isinstance(value['recovery_id'],str) or re.fullmatch(r'[0-9a-f]{32}',value['recovery_id']) is None or not boot(value['recovery_boot']) or value['recovery_boot']==original['expected_boot'] or value['original_expected_boot']!=original['expected_boot'] or value['interlock_released'] is not True or not finite(value['completed_at']) or any(value[key] is not False for key in ('power_confirmed','services_restored','business_verified')) or expected is not None and any(value[key]!=item for key,item in expected.items()):raise ValueError('原电源保护收尾身份或成功边界无效')
    checked_receipt(value['root_receipt'],original)
    if value['root_receipt']['phase'] not in ('firing','sent') or value['root_receipt']['current_boot']!=value['recovery_boot']:raise ValueError('原电源保护收尾的新启动或发送阶段不符')


class PowerControlTransport(RuntimeControlTransport):
    def deadline_client(self,deadline):
        client=self.client()
        if deadline is None:return client
        if not finite(deadline):raise ValueError('原电源调用截止时间无效')
        runner=client.runner
        def bounded(*args,**kwargs):
            remaining=deadline-time.monotonic()
            if remaining<=0:raise TimeoutError('原电源共同调用预算已耗尽')
            kwargs['timeout']=min(kwargs['timeout'],remaining);value=runner(*args,**kwargs)
            if time.monotonic()>=deadline:raise TimeoutError('原电源调用返回时共同预算已耗尽')
            return value
        client.runner=bounded;return client

    def ready(self):
        try:return self.client().control.get('power_maintenance') is True
        except (OSError,ValueError):return False

    def capabilities(self,client,node,write):
        if node not in (client.control['roles']['head'],client.control['roles']['worker']):raise ValueError('电源通道只能针对登记Spark控制节点')
        if write and client.control.get('power_maintenance') is not True:raise ValueError('协调电源独立开关未启用')
        caps=client.capabilities(node)
        if caps.get('component_version') not in ('0.10.1','0.10.2','0.10.3','0.11.0','0.12.0','0.13.0','0.14.0','0.15.0','0.16.0') or type(caps.get('power_protocol')) is not int or caps['power_protocol']!=1 or type(caps.get('power_maintenance')) is not bool or not isinstance(caps.get('component_digest'),str) or re.fullmatch(r'[0-9a-f]{64}',caps['component_digest']) is None:raise ValueError('电源节点组件或撤销恢复协议不受支持')
        if write and caps['component_version'] not in ('0.10.3','0.11.0','0.12.0','0.13.0','0.14.0','0.15.0','0.16.0'):raise ValueError('新电源安排需要支持完整原请求撤销的修正版Node组件')
        if write and (caps['enabled'] is not True or caps['power_maintenance'] is not True or caps.get('writer')!={'prepared':True,'owner':'manager','generation':client.control['generation']}):raise ValueError('电源节点未独立启用或交接')
        return caps

    def catalog(self,node,write=False,*,deadline=None):
        client=self.deadline_client(deadline);pin=self.pin(client,node);control=fingerprint(client.control);caps=self.capabilities(client,node,write)
        response=client.exchange(node,client.request('power.describe',{}),30)
        if response['ok'] is not True:raise ValueError('电源授权描述未确认')
        value=response['result'];required={'protocol_version','node_id','generation','enabled','actions','reason','root'}
        if set(value)!=required or type(value['protocol_version']) is not int or value['protocol_version']!=1 or value['node_id']!=node or value['generation']!=client.control['generation'] or type(value['enabled']) is not bool or not isinstance(value['actions'],list) or not all(isinstance(action,str) and action in ('reboot','poweroff') for action in value['actions']) or len(set(value['actions']))!=len(value['actions']) or value['reason'] not in ('ready','closed','generation_mismatch','window_too_short'):raise ValueError('电源授权描述范围或协议无效')
        root=value['root'];identity=dict(helper_sha256=None,allowed_uid=None,expected_boot=None,expires_at=None,sampled_at=None)
        if root is None:
            if value['enabled'] or value['actions'] or value['reason']!='closed':raise ValueError('关闭的电源描述不完整')
        else:
            keys={'protocol_version','node_id','generation','allowed_uid','enabled','actions','reason','expires_at','sampled_at','boot_id','helper_sha256'}
            now=time.time()
            if not isinstance(root,dict) or set(root)!=keys or type(root['protocol_version']) is not int or root['protocol_version']!=1 or root['node_id']!=node or not identifier(root['generation']) or type(root['allowed_uid']) is not int or not 1<=root['allowed_uid']<=2**31-1 or type(root['enabled']) is not bool or any(root[key]!=value[key] for key in ('enabled','actions','reason')) or not isinstance(root['helper_sha256'],str) or re.fullmatch(r'[0-9a-f]{64}',root['helper_sha256']) is None or not boot(root['boot_id']) or not finite(root['sampled_at']) or not -5<=now-root['sampled_at']<=30 or not finite(root['expires_at']):raise ValueError('电源授权来源、启动身份或时间不符')
            if value['enabled'] and (root['generation']!=client.control['generation'] or value['reason']!='ready' or now+90>root['expires_at']) or not value['enabled'] and value['actions']:raise ValueError('电源窗口或允许动作不完整')
            identity.update(helper_sha256=root['helper_sha256'],allowed_uid=root['allowed_uid'],expected_boot=root['boot_id'],expires_at=root['expires_at'],sampled_at=root['sampled_at'])
        if write and (not value['enabled'] or not value['actions']):raise ValueError('root电源授权窗口尚未开放')
        latest=self.deadline_client(deadline)
        current_caps=self.capabilities(latest,node,write)
        if current_caps['component_digest']!=caps['component_digest'] or current_caps['component_version']!=caps['component_version']:raise ValueError('读取电源描述期间节点组件改变')
        latest=self.client()
        if self.pin(latest,node)!=pin or fingerprint(latest.control)!=control:raise ValueError('读取电源授权期间控制连接或开关变化')
        return dict(node_id=node,generation=client.control['generation'],component_version=caps['component_version'],component_digest=caps['component_digest'],transport_pin=pin,control_sha256=control,enabled=value['enabled'],actions=list(value['actions']),reason=value['reason'],**identity)

    def exchange(self,node,request,spec,*,admit=None,deadline=None):
        fields(request,('version','id','method','params'));method=request['method'];params=request['params'];original=spec['request'];client=self.deadline_client(deadline)
        if type(request['version']) is not int or request['version']!=1 or not identifier(request['id']) or method not in ('power.schedule','power.status','power.cancel','power.complete','power.completion'):raise ValueError('只支持固定电源安排、原状态、取消或保护收尾')
        if not isinstance(original,dict) or set(original)!=SCHEDULE or any(not identifier(original[key]) for key in REFERENCES) or any(re.fullmatch(r'[0-9a-f]{32}',original[key]) is None for key in ('task_id','action_id')) or original['node_id']!=node or original['generation']!=client.control['generation'] or original['action'] not in ('reboot','poweroff') or not boot(original['expected_boot']):raise ValueError('持久原电源意图无效')
        required=SCHEDULE if method=='power.schedule' else REFERENCES|{'recovery_id','recovery_boot'} if method=='power.complete' else REFERENCES
        if not isinstance(params,dict) or set(params)!=required or any(params[key]!=original[key] for key in params if key in original) or spec['node_id']!=node or spec['generation']!=original['generation'] or spec['expected_boot']!=original['expected_boot']:raise ValueError('电源请求与冻结的原节点、任务或动作不符')
        if method=='power.complete' and (not isinstance(params['recovery_id'],str) or re.fullmatch(r'[0-9a-f]{32}',params['recovery_id']) is None or not boot(params['recovery_boot']) or params['recovery_boot']==original['expected_boot']):raise ValueError('原电源保护收尾的恢复请求或新启动无效')
        if self.pin(client,node)!=spec['transport_pin']:raise ValueError('原电源控制连接或密钥变化')
        caps=self.capabilities(client,node,method=='power.schedule')
        if caps['component_digest']!=spec['component_digest'] or caps['component_version']!=spec['component_version']:raise ValueError('原电源组件来源或版本改变')
        if method in ('power.complete','power.completion'):
            if caps['component_version'] not in ('0.12.0','0.13.0','0.14.0','0.15.0','0.16.0') or type(caps.get('power_completion_protocol')) is not int or caps['power_completion_protocol']!=1 or type(caps.get('power_completion')) is not bool:raise ValueError('原电源保护收尾需要受支持的节点固定协议')
            if method=='power.complete':
                if type(caps.get('power_completion_cancel_fence')) is not int or caps['power_completion_cancel_fence']!=1:raise ValueError('节点缺少原取消与收尾互斥能力')
                if client.control['enabled'] is not True or client.control.get('completion_recovery') is not True or caps['enabled'] is not True or caps['power_completion'] is not True or caps.get('writer')!=dict(prepared=True,owner='manager',generation=original['generation']):raise ValueError('原电源保护收尾需要当前模式控制和manager授权')
                if admit is not None:admit()
                client=self.deadline_client(deadline)
                if client.control['enabled'] is not True or client.control.get('completion_recovery') is not True or fingerprint(client.control)!=spec.get('recovery_control_sha256') or self.pin(client,node)!=spec['transport_pin']:raise ValueError('恢复发送前控制来源、开关或信任已经变化')
        if method=='power.schedule':
            current=self.catalog(node,write=True,deadline=deadline)
            if any(current[key]!=spec[key] for key in ('node_id','generation','component_version','component_digest','transport_pin','control_sha256','helper_sha256','allowed_uid','expected_boot','expires_at')) or original['action'] not in current['actions']:raise ValueError('电源原来源、授权窗口或启动身份改变')
            if admit is not None:admit()
            client=self.deadline_client(deadline)
            if self.pin(client,node)!=spec['transport_pin'] or fingerprint(client.control)!=spec['control_sha256'] or client.control.get('power_maintenance') is not True:raise ValueError('电源发送前控制配置已变化')
        wire=dict(request,params=dict(original)) if method=='power.cancel' and caps['component_version'] in ('0.10.3','0.11.0','0.12.0','0.13.0','0.14.0','0.15.0','0.16.0') else request
        response=client.exchange(node,wire,45)
        latest=self.deadline_client(deadline)
        latest_caps=self.capabilities(latest,node,False)
        if self.pin(latest,node)!=spec['transport_pin'] or latest_caps['component_digest']!=spec['component_digest'] or latest_caps['component_version']!=spec['component_version']:raise ValueError('电源回执返回期间控制连接或组件变化')
        if self.pin(self.client(),node)!=spec['transport_pin']:raise ValueError('核对电源回执期间控制连接变化')
        if response['ok'] is True:
            if method=='power.complete':checked_completion(response['result'],original,params)
            elif method=='power.completion':
                value=response['result'];fields(value,('protocol_version','scope',*REFERENCES,'completion'))
                if type(value['protocol_version']) is not int or value['protocol_version']!=1 or value['scope']!='power_interlock_status' or any(value[key]!=original[key] for key in REFERENCES):raise ValueError('原电源保护收尾查询关联不符')
                if value['completion'] is not None:checked_completion(value['completion'],original)
            else:checked_receipt(response['result'],original)
        return response


def configure_power_transport(service,root,*,home=None,runner=None):
    service.power_transport=None
    if service.read_only or not (Path(root)/'control.json').exists():return
    try:service.power_transport=PowerControlTransport(root,home=home,**({} if runner is None else {'runner':runner}))
    except (OSError,ValueError):return
