"""隔离任务复用原固定控制身份，独立开关不启用模式控制。"""
import re
from pathlib import Path

from core.database import canonical
from core.modes import identifier
from .file_checks import sha
from .fleet import private_file, run_isolated
from .node_client import NodeController
from .recipes import fields


class RuntimeControlTransport:
    def __init__(self,root,*,home=None,runner=run_isolated):
        self.root=Path(root); self.home=Path.home() if home is None else Path(home); self.runner=runner
        client=NodeController(self.root,home=self.home,runner=runner)
        self.topology=self._topology(client)

    @staticmethod
    def _topology(client):
        return {'generation':client.control['generation'],'roles':client.control['roles'],'fleet':client.fleet}

    def client(self):
        client=NodeController(self.root,home=self.home,runner=self.runner)
        if canonical(self._topology(client))!=canonical(self.topology): raise ValueError('原隔离控制拓扑或代际已变化')
        return client

    def ready(self):
        try: return self.client().control.get('runtime_probes') is True
        except (OSError,ValueError): return False

    def pin(self,client,node):
        target={'home':str(self.home.resolve()),'control_root':str(self.root.resolve()),'topology':self.topology,'node':node}
        if node!=client.fleet['local_node']:
            key,hosts=self.root/'ssh/control_ed25519',self.root/'ssh/known_hosts'
            private_file(key); private_file(hosts); info=key.stat()
            target.update(key_path=str(key.resolve()),key_identity=[info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns],hosts_sha256=sha(hosts.read_text()))
        return sha(target)

    def capabilities(self,client,node,write):
        if node not in {client.control['roles']['head'],client.control['roles']['worker']}: raise ValueError('隔离任务只能使用已登记Spark控制节点')
        if write and client.control.get('runtime_probes') is not True: raise ValueError('协调隔离控制开关尚未启用')
        caps=client.capabilities(node)
        if caps.get('component_version') not in ('0.6.0','0.7.0','0.8.0','0.9.0','0.10.0','0.10.1','0.10.2','0.10.3','0.11.0','0.12.0','0.13.0','0.14.0','0.15.0','0.16.0') or caps.get('runtime_probe_protocol')!=1 or not isinstance(caps.get('component_digest'),str) or not re.fullmatch(r'[0-9a-f]{64}',caps['component_digest']): raise ValueError('隔离节点组件或协议不受支持')
        if write and (caps.get('runtime_probes') is not True or caps.get('writer')!={'prepared':True,'owner':'manager','generation':client.control['generation']}): raise ValueError('隔离节点尚未启用或未交接')
        return caps

    def context(self,nodes,write=False):
        client=self.client(); result={}
        for node in nodes:
            caps=self.capabilities(client,node,write)
            result[node]={'transport_pin':self.pin(client,node),'component_digest':caps['component_digest']}
        return {'generation':client.control['generation'],'nodes':result}

    def exchange(self,node,request,spec):
        fields(request,('version','id','method','params'))
        method=request['method']; params=request['params']; client=self.client()
        required=('node_id','generation','task_id','action_id')
        if method not in ('runtime.probe','runtime.recover','receipt') or type(request['version']) is not int or request['version']!=1: raise ValueError('隔离传输只支持固定协议')
        fields(params,required if method=='receipt' else required+('source','expected_boot'))
        if any(not identifier(params[key]) for key in required) or params['node_id']!=node or params['generation']!=client.control['generation'] or not re.fullmatch(r'[0-9a-f]{32}',params['action_id']): raise ValueError('原隔离节点意图身份不符')
        if method!='receipt' and (canonical(params['source'])!=canonical(spec['source']) or params['expected_boot']!=spec['expected_boot']): raise ValueError('隔离传输与原计划来源或启动身份不符')
        if self.pin(client,node)!=spec['transport_pin']: raise ValueError('隔离控制密钥、主机身份或目标已变化')
        caps=self.capabilities(client,node,method!='receipt')
        if caps['component_digest']!=spec['component_digest']: raise ValueError('隔离组件摘要已变化')
        response=client.exchange(node,request,400 if method=='runtime.probe' else 240 if method=='runtime.recover' else 30)
        if self.pin(self.client(),node)!=spec['transport_pin']: raise ValueError('隔离回执读取期间控制连接已变化')
        return response


def configure_runtime_transport(service,root,*,home=None,runner=run_isolated):
    service.runtime_transport=None
    if service.read_only or not (Path(root)/'control.json').exists(): return
    try: service.runtime_transport=RuntimeControlTransport(root,home=home,runner=runner)
    except (OSError,ValueError): return
