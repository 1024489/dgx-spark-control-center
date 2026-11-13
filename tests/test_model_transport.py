"""模型验证使用独立开关、固定工作节点和原来源/组件/连接，不扩大模式权限。"""
import copy
import json
import subprocess
import unittest

from controller.model_transport import ModelControlTransport,configure_model_transport
from controller.node_client import load_control
from controller.rpc import RPCService
from core.model_validation import model_validation_profile
import test_node_client as fixture


class ModelTransportTests(unittest.TestCase):
    write=fixture.NodeClientTests.write

    def setUp(self):
        fixture.NodeClientTests.setUp(self)
        self.control.update(enabled=False,runtime_probes=False,model_probes=True);self.write('control.json',self.control)
        self.component_version='0.8.0';self.digest='a'*64;self.enabled=True;self.protocol=1;self.bindings=['qwen']
        self.transport=ModelControlTransport(self.root,home=self.home,runner=self.runner)
        self.profile=model_validation_profile({'protected':False,'parameters':{'worker':{'model':'/models/main','max_model_len':65536,
            'gpu_memory_utilization':.65,'distributed_executor_backend':'uni'}}})
        self.source={'container_id':'c'*64,'image_id':'sha256:'+'d'*64,'container_config_sha256':'e'*64,
            'model_config_sha256':'f'*64,'model_config_file_identity':{'device':1,'inode':2,'size':100,'mtime_ns':3}}

    def runner(self,command,**kwargs):
        request=json.loads(kwargs['input']);self.calls.append((command,request,kwargs))
        node='head' if command[0]!='ssh' else {'192.0.2.12':'worker','192.0.2.13':'business'}[command[-2]]
        caps={'node_id':node,'role':node,'generation':'owner-one','enabled':self.enabled,'component_version':self.component_version,'component_digest':self.digest,
            'writer':{'prepared':True,'owner':'manager' if self.enabled else 'legacy','generation':'owner-one'},
            'model_probe_protocol':self.protocol,'model_validation_bindings':self.bindings,'model_probes':self.enabled}
        result=caps if request['method']=='capabilities' else {'done':True}
        return subprocess.CompletedProcess(command,0,json.dumps({'version':1,'id':request['id'],'ok':True,'result':result}),'')

    def request(self,method='model.probe'):
        params={'node_id':'worker','generation':'owner-one','task_id':'gpu-task','action_id':'b'*32,'expected_boot':'11111111-2222-3333-4444-555555555555',
            'source':copy.deepcopy(self.source),'manifest_sha256':'9'*64,'profile':copy.deepcopy(self.profile)}
        if method=='receipt':params={key:params[key] for key in ('node_id','generation','task_id','action_id')}
        return {'version':1,'id':'model-request','method':method,'params':params}

    def spec(self):
        return dict(self.transport.context(['worker'])['nodes']['worker'],**{key:self.request()['params'][key] for key in ('source','manifest_sha256','profile','expected_boot')})

    def test_gpu_switch_is_independent_and_strict_boolean(self):
        self.assertTrue(self.transport.ready());self.assertFalse(self.control['enabled']);self.assertFalse(self.control['runtime_probes'])
        for value in (False,None,1,'true'):
            self.control['model_probes']=value;self.write('control.json',self.control)
            self.assertFalse(self.transport.ready())
            if value is not False:
                with self.assertRaises(ValueError):load_control(self.root)

    def test_download_release_keeps_gpu_protocol_and_exact_component_pin(self):
        self.component_version='0.9.0';spec=self.spec();self.assertTrue(self.transport.exchange('worker',self.request(),spec)['ok'])
        self.digest='f'*64
        with self.assertRaises(ValueError):self.transport.exchange('worker',self.request(),spec)

    def test_old_gpu_component_only_allows_original_receipt_and_cleanup(self):
        self.component_version='0.7.0';client=self.transport.client()
        spec=dict(transport_pin=self.transport.pin(client,'worker'),component_digest=self.digest,
            **{key:self.request()['params'][key] for key in ('source','manifest_sha256','profile','expected_boot')})
        with self.assertRaises(ValueError):self.transport.context(['worker'])
        with self.assertRaises(ValueError):self.transport.exchange('worker',self.request(),spec)
        self.assertTrue(self.transport.exchange('worker',self.request('receipt'),spec)['ok'])
        self.assertTrue(self.transport.exchange('worker',self.request('model.recover'),spec)['ok'])
        self.assertFalse(any(request['method']=='model.probe' for _,request,_ in self.calls))

    def test_service_configuration_uses_independent_profile_and_readonly_is_closed(self):
        service=RPCService(self.root);configure_model_transport(service,self.root,home=self.home,runner=self.runner)
        self.assertTrue(service.verify_recipe_model);self.assertFalse(service.execute_modes);self.assertFalse(service.verify_recipe_runtime)
        self.assertEqual(self.calls,[])
        self.control['model_probes']=False;self.write('control.json',self.control);self.assertFalse(service.verify_recipe_model)
        service.read_only=True;configure_model_transport(service,self.root,home=self.home,runner=self.runner)
        self.assertIsNone(service.model_transport);self.assertFalse(service.verify_recipe_model)

    def test_cpu_switch_alone_never_grants_model_execution(self):
        self.control.pop('model_probes');self.control['runtime_probes']=True;self.write('control.json',self.control)
        self.assertFalse(self.transport.ready())
        with self.assertRaises(ValueError):self.transport.context(['worker'],write=True)
        self.assertFalse(any(value[1]['method']=='model.probe' for value in self.calls))

    def test_model_uses_dedicated_strict_ssh_and_fixed_timeout(self):
        spec=self.spec();self.assertTrue(self.transport.exchange('worker',self.request(),spec)['ok'])
        command,request,kwargs=self.calls[-1];self.assertIn(str(self.root/'ssh/control_ed25519'),command)
        self.assertIn('StrictHostKeyChecking=yes',command);self.assertEqual(kwargs['timeout'],1800);self.assertNotIn('shell',kwargs)
        self.assertEqual(request['params']['source'],self.source)

    def test_disabled_profile_allows_receipt_but_never_model_or_cleanup_write(self):
        spec=self.spec();self.control['model_probes']=False;self.write('control.json',self.control);self.enabled=False
        self.assertTrue(self.transport.exchange('worker',self.request('receipt'),spec)['ok'])
        for method in ('model.probe','model.recover'):
            with self.assertRaises(ValueError):self.transport.exchange('worker',self.request(method),spec)

    def test_only_supported_worker_component_and_binding_are_accepted(self):
        for node in ('head','business'):
            with self.assertRaises(ValueError):self.transport.context([node])
        for field,value in (('component_version','0.6.0'),('protocol',None),('protocol',True),('protocol',1.0),('bindings',[]),('bindings',['deepseek'])):
            previous=getattr(self,field);setattr(self,field,value)
            with self.subTest(field=field),self.assertRaises(ValueError):self.transport.context(['worker'])
            setattr(self,field,previous)

    def test_source_manifest_profile_boot_and_extra_parameters_cannot_rebind(self):
        spec=self.spec()
        changes=[{'source':dict(self.source,model_config_sha256='1'*64)},{'manifest_sha256':'1'*64},{'expected_boot':'old-boot'},
            {'profile':dict(self.profile,test={})},{'model_path':'/private'}]
        for change in changes:
            request=self.request();request['params'].update(change);count=len(self.calls)
            with self.subTest(change=list(change)),self.assertRaises(ValueError):self.transport.exchange('worker',request,spec)
            self.assertEqual(len(self.calls),count)

    def test_unknown_methods_nodes_and_action_identity_never_send(self):
        spec=self.spec()
        for change in ({'method':'action'},{'method':'runtime.probe'},{'params':dict(self.request()['params'],action_id='unsafe')},
                       {'params':dict(self.request()['params'],generation='other-owner')}):
            request=self.request();request.update(change);count=len(self.calls)
            with self.assertRaises(ValueError):self.transport.exchange('worker',request,spec)
            self.assertEqual(len(self.calls),count)

    def test_old_plan_refuses_key_topology_or_component_change(self):
        spec=self.spec();self.digest='f'*64
        with self.assertRaises(ValueError):self.transport.exchange('worker',self.request(),spec)
        self.digest='a'*64;(self.root/'ssh/control_ed25519').write_text('changed-only-test-key');count=len(self.calls)
        with self.assertRaises(ValueError):self.transport.exchange('worker',self.request(),spec)
        self.assertEqual(len(self.calls),count)

    def entry_request(self,operation='block'):
        params={key:self.request()['params'][key] for key in ('node_id','generation','task_id','action_id','expected_boot')}
        params.update(operation=operation,target='all',require_blocked=operation=='open')
        return {'version':1,'id':'model-entry','method':'action','params':params}

    def test_model_task_can_only_pause_and_restore_worker_entry_without_mode_flag(self):
        spec=self.spec()
        for operation in ('block','open'):
            self.assertTrue(self.transport.entry('worker',self.entry_request(operation),spec)['ok'])
            self.assertEqual(self.calls[-1][1]['params']['operation'],operation);self.assertEqual(self.calls[-1][2]['timeout'],240)
        self.assertFalse(self.control['enabled']);self.assertFalse(self.control['runtime_probes'])

    def test_model_entry_never_expands_to_service_route_or_other_target(self):
        spec=self.spec()
        for change in ({'operation':'start'},{'operation':'route'},{'target':'qwen'},{'require_blocked':True},{'expected_boot':'other-boot'}):
            request=self.entry_request();request['params'].update(change);count=len(self.calls)
            with self.subTest(change=change),self.assertRaises(ValueError):self.transport.entry('worker',request,spec)
            self.assertEqual(len(self.calls),count)
        self.control['model_probes']=False;self.write('control.json',self.control)
        with self.assertRaises(ValueError):self.transport.entry('worker',self.entry_request(),spec)


if __name__=='__main__':unittest.main()
