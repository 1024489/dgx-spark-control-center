"""隔离任务只经原固定控制身份，连接与组件变更拒绝旧请求。"""
import json
import subprocess
import unittest
from pathlib import Path

from controller.runtime_transport import RuntimeControlTransport, configure_runtime_transport
from controller.rpc import RPCService
import test_node_client as fixture


class RuntimeTransportTests(unittest.TestCase):
    write=fixture.NodeClientTests.write

    def setUp(self):
        fixture.NodeClientTests.setUp(self)
        self.control.update(enabled=False,runtime_probes=True); self.write('control.json',self.control)
        self.enabled=True; self.digest='a'*64; self.component_version='0.6.0'
        self.transport=RuntimeControlTransport(self.root,home=self.home,runner=self.runner)

    def runner(self,command,**kwargs):
        request=json.loads(kwargs['input']); self.calls.append((command,request,kwargs))
        node='head' if command[0]!='ssh' else {'192.0.2.12':'worker','192.0.2.13':'business'}[command[-2]]
        result={'node_id':node,'role':node,'generation':'owner-one','enabled':self.enabled,'component_version':self.component_version,'component_digest':self.digest,
                'writer':{'prepared':True,'owner':'manager' if self.enabled else 'legacy','generation':'owner-one'},
                'runtime_probe_protocol':None if node=='business' else 1,'runtime_probes':self.enabled and node!='business'} if request['method']=='capabilities' else {'done':True}
        return subprocess.CompletedProcess(command,0,json.dumps({'version':1,'id':request['id'],'ok':True,'result':result}),'')

    def request(self,method='runtime.probe'):
        return {'version':1,'id':'r','method':method,'params':{'node_id':'worker','generation':'owner-one','task_id':'runtime-task','action_id':'b'*32,
                    'expected_boot':'11111111-2222-3333-4444-555555555555','source':{'container_id':'c'*64,'image_id':'sha256:'+'d'*64,'container_config_sha256':'e'*64}}}

    def spec(self):
        params=self.request()['params']
        return dict(self.transport.context(['worker'])['nodes']['worker'],source=params['source'],expected_boot=params['expected_boot'])

    def test_runtime_profile_is_explicit_and_does_not_enable_mode_execution(self):
        self.assertTrue(self.transport.ready()); self.assertFalse(self.control['enabled'])
        service=RPCService(self.root); configure_runtime_transport(service,self.root,home=self.home,runner=self.runner)
        self.assertTrue(service.verify_recipe_runtime); self.assertFalse(service.execute_modes)
        self.control['runtime_probes']=False; self.write('control.json',self.control)
        self.assertFalse(service.verify_recipe_runtime)

    def test_gpu_control_release_preserves_pinned_cpu_protocol(self):
        self.component_version='0.7.0'
        spec=self.spec()
        self.assertTrue(self.transport.exchange('worker',self.request(),spec)['ok'])
        self.digest='f'*64
        with self.assertRaises(ValueError):self.transport.exchange('worker',self.request(),spec)

    def test_gpu_runtime_fix_preserves_cpu_protocol_without_relaxing_component_pin(self):
        self.component_version='0.8.0';spec=self.spec()
        self.assertTrue(self.transport.exchange('worker',self.request(),spec)['ok'])
        self.digest='f'*64
        with self.assertRaises(ValueError):self.transport.exchange('worker',self.request(),spec)

    def test_download_release_keeps_cpu_protocol_and_exact_component_pin(self):
        self.component_version='0.9.0';spec=self.spec();self.assertTrue(self.transport.exchange('worker',self.request(),spec)['ok'])
        self.digest='f'*64
        with self.assertRaises(ValueError):self.transport.exchange('worker',self.request(),spec)

    def test_context_pins_source_component_and_uses_dedicated_ssh(self):
        context=self.transport.context(['worker'],write=True); self.assertEqual(context['generation'],'owner-one')
        spec=self.spec(); self.assertEqual(spec['component_digest'],'a'*64)
        self.assertTrue(self.transport.exchange('worker',self.request(),spec)['ok'])
        command,_,_=self.calls[-1]; self.assertIn(str(self.root/'ssh/control_ed25519'),command)
        self.assertIn('StrictHostKeyChecking=yes',command); self.assertNotIn('shell',self.calls[-1][2])

    def test_endpoint_role_or_key_change_is_rejected_before_network(self):
        spec=self.spec(); before=len(self.calls)
        self.fleet['peers']['worker']['host']='192.0.2.99'; self.write('fleet.json',self.fleet)
        with self.assertRaises(ValueError): self.transport.exchange('worker',self.request(),spec)
        self.assertEqual(len(self.calls),before)

    def test_key_identity_change_rejects_old_pin(self):
        spec=self.spec(); before=len(self.calls)
        (self.root/'ssh/control_ed25519').write_text('changed-test-only-key')
        with self.assertRaises(ValueError): self.transport.exchange('worker',self.request(),spec)
        self.assertEqual(len(self.calls),before)

    def test_component_drift_and_business_target_never_receive_probe(self):
        spec=self.spec(); self.digest='f'*64
        with self.assertRaises(ValueError): self.transport.exchange('worker',self.request(),spec)
        with self.assertRaises(ValueError): self.transport.context(['business'])
        self.assertFalse(any(request['method']=='runtime.probe' for _,request,_ in self.calls))

    def test_disabled_profile_allows_original_receipt_but_not_cleanup_write(self):
        spec=self.spec()
        self.control['runtime_probes']=False; self.write('control.json',self.control); self.enabled=False
        request=self.request('receipt'); request['params']={key:request['params'][key] for key in ('node_id','generation','task_id','action_id')}
        self.assertTrue(self.transport.exchange('worker',request,spec)['ok'])
        with self.assertRaises(ValueError): self.transport.exchange('worker',self.request('runtime.recover'),spec)

    def test_unknown_method_target_and_generation_are_rejected(self):
        spec=self.spec(); before=len(self.calls)
        for change in ('method','node_id','generation'):
            request=self.request()
            if change=='method': request['method']='action'
            else: request['params'][change]='other'
            with self.assertRaises(ValueError): self.transport.exchange('worker',request,spec)
        self.assertEqual(len(self.calls),before)
