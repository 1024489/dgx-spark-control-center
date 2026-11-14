"""下载任务仅经原固定控制身份，绑定完整来源、策略、目录和回执。"""
import hashlib
import json
import re

from core.database import canonical
from core.downloads import validate_download_manifest, validate_download_policy, validate_download_report
from .recipes import fields
from .runtime_transport import RuntimeControlTransport


class DownloadControlTransport(RuntimeControlTransport):
    def ready(self):
        try:return self.client().control.get('downloads') is True
        except (OSError,ValueError):return False

    def capabilities(self,client,node,write):
        if node not in (client.control['roles']['head'],client.control['roles']['worker']):raise ValueError('下载只支持登记Spark节点')
        if write and client.control.get('downloads') is not True:raise ValueError('协调下载能力尚未独立启用')
        caps=client.capabilities(node);features=caps.get('download_features')
        if caps.get('component_version') not in ('0.9.0','0.10.0','0.10.1','0.10.2','0.10.3','0.11.0','0.12.0','0.13.0','0.14.0','0.15.0','0.16.0') or type(caps.get('download_protocol')) is not int or caps['download_protocol']!=1 or type(caps.get('downloads')) is not bool or not isinstance(caps.get('component_digest'),str) or not re.fullmatch(r'[0-9a-f]{64}',caps['component_digest']) or not isinstance(features,list) or not all(isinstance(v,str) for v in features) or len(set(features))!=len(features) or not {'catalog','verify','close','ordered_reports','resume_cas'}<=set(features):raise ValueError('下载节点组件、能力或核验协议不支持')
        if write and (caps['downloads'] is not True or caps.get('enabled') is not True or caps.get('writer')!={'prepared':True,'owner':'manager','generation':client.control['generation']}):raise ValueError('下载节点尚未启用或交接')
        return caps

    def catalog(self,node,write=False):
        client=self.client();pin=self.pin(client,node);caps=self.capabilities(client,node,write)
        response=client.exchange(node,client.request('download.describe',{}),20)
        if response['ok'] is not True:raise ValueError('节点下载目录未配置或不可核对')
        value=response['result'];required={'schema_version','node_id','generation','boot_id','policy_sha256','component_digest','roots','allowed_hosts','reserve_bytes','enabled'}
        if set(value)!=required or type(value['schema_version']) is not int or value['schema_version']!=1 or value['node_id']!=node or value['generation']!=client.control['generation'] or value['component_digest']!=caps['component_digest'] or not isinstance(value['policy_sha256'],str) or not re.fullmatch(r'[0-9a-f]{64}',value['policy_sha256']) or not isinstance(value['boot_id'],str) or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}',value['boot_id']):raise ValueError('节点下载目录身份或启动代际无效')
        validate_download_policy({key:value[key] for key in ('enabled','roots','allowed_hosts','reserve_bytes','component_digest')})
        if caps.get('download_roots')!=sorted(value['roots']) or (write and value['enabled'] is not True):raise ValueError('下载根或独立开关在查询期间变化')
        if self.pin(self.client(),node)!=pin:raise ValueError('下载目录查询期间控制连接变化')
        result=json.loads(canonical(value));result.pop('schema_version');result['expected_boot']=result.pop('boot_id');result['transport_pin']=pin;return result

    def exchange(self,node,request,spec,*,cancel_event=None):
        fields(request,('version','id','method','params'));method=request['method'];params=request['params'];original=spec['request']
        methods={'download.run','download.resume','download.status','download.signal','download.verify','download.close'}
        if not isinstance(spec['root_id'],str) or spec['root_id']!=original['root_id']:raise ValueError('下载计划根编号与原请求根不符，未发送')
        if type(request['version']) is not int or request['version']!=1 or method not in methods or not isinstance(request['id'],str) or not request['id'] or not isinstance(params,dict):raise ValueError('只允许固定下载协议')
        full={'node_id','generation','task_id','action_id','expected_boot','root_id','manifest','manifest_sha256','registry_sha256','actor_key_sha256'}
        frozen={key:value for key,value in original.items() if key!='expected_boot'};frozen.update(kind='download',policy_sha256=spec['policy_sha256'],root=spec['root'])
        if hashlib.sha256(canonical(frozen).encode()).hexdigest()!=spec['request_sha256']:raise ValueError('内部下载意图指纹与完整请求不符，未发送')
        required=full|{'request_sha256'} if method=='download.close' else full|{'expected_report_revision'} if method=='download.resume' else full if method=='download.run' else {'node_id','generation','task_id','action_id','request_sha256'}|({'command'} if method=='download.signal' else {'expected_boot'} if method=='download.verify' else set())
        if set(params)!=required or any(params.get(key)!=original[key] for key in ('node_id','generation','task_id','action_id')) or params['node_id']!=node or any(not isinstance(params[k],str) or not re.fullmatch(r'[0-9a-f]{32}',params[k]) for k in ('task_id','action_id')):raise ValueError('下载请求与原任务、节点或动作不符')
        if method in ('download.run','download.resume','download.close'):
            if canonical({k:v for k,v in params.items() if k not in ('expected_boot','request_sha256','expected_report_revision')})!=canonical({k:v for k,v in original.items() if k!='expected_boot'}):raise ValueError('下载来源、目录或认证身份不能换绑')
            manifest=validate_download_manifest(params['manifest'],allowed_hosts=spec['allowed_hosts'])
            if manifest['manifest_sha256']!=params['manifest_sha256']:raise ValueError('下载完整清单指纹不符')
        if method not in ('download.run','download.resume') and params['request_sha256']!=spec['request_sha256']:raise ValueError('原下载请求指纹不符')
        if method=='download.resume' and (type(params['expected_report_revision']) is not int or not 1<=params['expected_report_revision']<=2**63-1 or params['expected_report_revision']!=spec.get('resume_report_revision')):raise ValueError('续传报告修订未经原计划确认，未发送')
        if method=='download.signal' and params['command'] not in ('pause','cancel'):raise ValueError('只支持原下载暂停或取消')
        if method=='download.status':
            client=self.client()
            if self.pin(client,node)!=spec['transport_pin'] or self.capabilities(client,node,False)['component_digest']!=spec['component_digest']:raise ValueError('原下载状态控制身份或组件改变')
            response=client.exchange(node,request,30)
            if self.pin(self.client(),node)!=spec['transport_pin']:raise ValueError('下载状态读取期间控制连接改变')
            if response['ok'] is True:validate_download_report(response['result'],spec)
            return response
        current=self.catalog(node,write=method in ('download.run','download.resume','download.verify'))
        if any(current[key]!=spec[key] for key in ('node_id','generation','component_digest','policy_sha256','transport_pin','allowed_hosts','reserve_bytes')) or current['roots'].get(spec['root_id'])!=spec['root']:raise ValueError('原下载组件、策略、目录或连接已改变')
        if 'expected_boot' in params and (params['expected_boot']!=spec['expected_boot'] or current['expected_boot']!=spec['expected_boot']):raise ValueError('下载执行启动身份未确认')
        client=self.client()
        if cancel_event is not None:
            client.runner=lambda command,**kwargs:self.runner(command,cancel_event=cancel_event,**kwargs)
        response=client.exchange(node,request,86400 if method in ('download.run','download.resume') else 7200 if method=='download.verify' else 30)
        if self.pin(self.client(),node)!=spec['transport_pin']:raise ValueError('下载回执读取期间控制连接变化')
        if response['ok'] is True:validate_download_report(response['result'],spec,verification=method=='download.verify')
        return response


def configure_download_transport(service,root,*,home=None,runner=None):
    from pathlib import Path
    service.download_transport=None
    if service.read_only or not (Path(root)/'control.json').exists():return
    try:service.download_transport=DownloadControlTransport(root,home=home,**({} if runner is None else {'runner':runner}))
    except (OSError,ValueError):return
