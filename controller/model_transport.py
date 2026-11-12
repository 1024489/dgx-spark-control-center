"""GPU模型验证只使用独立授权及原固定工作节点，不开启模式或CPU导入。"""
import re

from core.database import canonical
from core.model_validation import validate_model_validation_profile
from core.modes import identifier
from .recipes import fields
from .runtime_transport import RuntimeControlTransport


class ModelControlTransport(RuntimeControlTransport):
    def ready(self):
        try:return self.client().control.get('model_probes') is True
        except (OSError,ValueError):return False

    def capabilities(self,client,node,write):
        if node!=client.control['roles']['worker']:raise ValueError('此GPU验证协议仅支持已登记的工作节点')
        if write and client.control.get('model_probes') is not True:raise ValueError('协调GPU模型验证尚未启用')
        caps=client.capabilities(node)
        if caps.get('component_version')!='0.7.0' or type(caps.get('model_probe_protocol')) is not int or caps['model_probe_protocol']!=1 or caps.get('model_validation_bindings')!=['qwen'] or not isinstance(caps.get('component_digest'),str) or not re.fullmatch(r'[0-9a-f]{64}',caps['component_digest']):
            raise ValueError('GPU节点组件、协议或问答绑定不受支持')
        if write and (caps.get('enabled') is not True or caps.get('model_probes') is not True or caps.get('writer')!={'prepared':True,'owner':'manager','generation':client.control['generation']}):
            raise ValueError('GPU节点尚未启用或未交接')
        return caps

    def exchange(self,node,request,spec):
        fields(request,('version','id','method','params'))
        method=request['method'];params=request['params'];client=self.client()
        required=('node_id','generation','task_id','action_id')
        if method not in ('model.probe','model.recover','receipt') or type(request['version']) is not int or request['version']!=1:raise ValueError('模型传输只接受固定协议')
        fields(params,required if method=='receipt' else required+('source','expected_boot','manifest_sha256','profile'))
        if any(not identifier(params[key]) for key in required) or params['node_id']!=node or params['generation']!=client.control['generation'] or not re.fullmatch(r'[0-9a-f]{32}',params['action_id']):
            raise ValueError('原模型节点意图身份不符')
        if method!='receipt':
            validate_model_validation_profile(params['profile'])
            if params['profile']['node_id']!=node or any(canonical(params[key])!=canonical(spec[key]) for key in ('source','expected_boot','manifest_sha256','profile')):
                raise ValueError('模型传输与原计划的来源、目标或启动身份不符')
        if self.pin(client,node)!=spec['transport_pin']:raise ValueError('模型验证的控制连接或密钥身份已变化')
        caps=self.capabilities(client,node,method!='receipt')
        if caps['component_digest']!=spec['component_digest']:raise ValueError('模型验证节点组件摘要已变化')
        response=client.exchange(node,request,1800 if method=='model.probe' else 240 if method=='model.recover' else 30)
        if self.pin(self.client(),node)!=spec['transport_pin']:raise ValueError('模型回执读取期间控制连接已变化')
        return response
