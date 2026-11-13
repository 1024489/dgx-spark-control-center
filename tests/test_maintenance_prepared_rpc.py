"""公开v2准备预览保存完整原来源，不接通设备写执行。"""
import copy
import hashlib
import json
import subprocess
import time
import unittest
from unittest.mock import patch
from controller.rpc import RPCService,Principal
from controller.power_transport import PowerControlTransport
from controller.maintenance_transport import MaintenanceControlTransport
import test_node_client as base
import test_legacy as legacy
import test_maintenance_transport as preparation


class PreparedRPCTests(unittest.TestCase):
    write=base.NodeClientTests.write
    description=preparation.MaintenanceTransportTests.description
    def setUp(self):
        base.NodeClientTests.setUp(self);self.tasks.transition(self.task['id'],'failed','结束隔离模式夹具');self.control.update(enabled=False,power_maintenance=True);self.write('control.json',self.control)
        self.calls=[];self.bad={};self.after=lambda node,method:None;self.reply=None;self.now=time.time();self.service=RPCService(self.root);self.service.role_lookup=lambda actor:'admin'
        self.doc=legacy.registry();self.doc.pop('revision');self.doc['services'].pop('vector');self.service.registry.save(self.doc,0);self.reader=legacy.Reader()
        for node,value in self.reader.values.items():
            if node=='business':value['guard']['boot_id']=preparation.BOOTS[node]
            else:value['resources']['boot_id']=preparation.BOOTS[node]
        self.service.power_transport=PowerControlTransport(self.root,home=self.home,runner=self.runner);self.service.preparation_transport=MaintenanceControlTransport(self.root,home=self.home,runner=self.runner)
    def runner(self,command,**kwargs):
        request=json.loads(kwargs['input']);node='head' if command[0]!='ssh' else 'worker' if command[-2]=='192.0.2.12' else 'business'
        if request['method']=='power.describe':
            self.calls.append((node,request,kwargs));root=dict(protocol_version=1,node_id=node,generation='owner-one',enabled=True,actions=['reboot'],reason='ready',allowed_uid=501,expires_at=self.now+600,sampled_at=time.time(),boot_id=preparation.BOOTS[node],helper_sha256='e'*64)
            value=dict(version=1,id=request['id'],ok=True,result=dict(protocol_version=1,node_id=node,generation='owner-one',enabled=True,actions=['reboot'],reason='ready',root=root));self.after(node,request['method']);return subprocess.CompletedProcess(command,0,json.dumps(value),'')
        result=preparation.MaintenanceTransportTests.runner(self,command,**kwargs)
        if request['method']=='capabilities':
            value=json.loads(result.stdout);value['result'].update(power_protocol=1,power_maintenance=True);result=subprocess.CompletedProcess(command,0,json.dumps(value),'')
        return result
    def call(self,method='maintenance.preview',params=None,role='admin'):
        with patch.object(self.service.fleet,'collect',side_effect=lambda nodes,**kwargs:self.reader.collect(nodes)):
            return self.service.handle(dict(version=1,id='prepared-v2',method=method,params=params if params is not None else dict(action='reboot',nodes=['worker'],registry_revision=1)),Principal('uid:501',role))
    def test_complete_public_preview_is_v2_and_survives_service_reopen(self):
        v=self.call();self.assertTrue(v['ok'],v);plan=v['result'];self.assertEqual(plan['schema_version'],2);self.assertEqual(plan['preparation']['boot_ids'],preparation.BOOTS)
        self.service=RPCService(self.root);self.service.role_lookup=lambda actor:'admin';v=self.call('maintenance.preview.get',dict(preview_id=plan['preview_id']));self.assertTrue(v['ok'],v);self.assertEqual(v['result']['plan'],plan);self.assertFalse(v['result']['execution_available'])
    def test_preflight_reads_whole_scope_without_task_event_or_power(self):
        with self.service.tasks.connect() as db:before={t:db.execute('SELECT COUNT(*) FROM '+t).fetchone()[0] for t in ('tasks','task_events','resource_locks','maintenance_previews')}
        v=self.call('maintenance.preparation.preflight',role='viewer');self.assertTrue(v['ok'],v);self.assertEqual(v['result']['preparation']['operations'],[dict(node_id='head',operation='vector_block'),dict(node_id='worker',operation='auxiliary_stop')])
        self.assertTrue(all(r['method'] in ('capabilities','power.describe','maintenance.describe') for _,r,_ in self.calls))
        with self.service.tasks.connect() as db:self.assertEqual(before,{t:db.execute('SELECT COUNT(*) FROM '+t).fetchone()[0] for t in before})
    def test_unknown_nonpower_boot_or_unsupported_node_cannot_create_v2_plan(self):
        self.reader.values['head']['resources']['boot_id']=None;self.assertFalse(self.call()['ok']);self.reader.values['head']['resources']['boot_id']=preparation.BOOTS['head'];self.bad={'business':dict(component_version='0.10.3')};self.assertFalse(self.call()['ok'])
        with self.service.tasks.connect() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM maintenance_previews').fetchone()[0],0)
    def test_prepare_handshake_cannot_hide_directory_change(self):
        changed=[False]
        def change(node,method):
            if method=='maintenance.describe' and not changed[0]:
                changed[0]=True;doc=copy.deepcopy(self.doc);doc['nodes']['head']['label']='变化';self.service.registry.save(doc,1)
        self.after=change;self.assertFalse(self.call()['ok'])
    def test_no_preparation_transport_keeps_historical_v1_readonly_preview(self):
        self.service.preparation_transport=None;v=self.call();self.assertTrue(v['ok'],v);self.assertEqual(v['result']['schema_version'],1)
    def test_saved_v2_still_does_not_expose_public_power_execution(self):
        v=self.call();self.assertTrue(v['ok'],v);p=v['result'];submitted=self.call('tasks.submit',dict(key='not-enabled',action='maintain_power',payload={k:p[k] for k in ('preview_id','plan_sha256','control_generation')}));self.assertFalse(submitted['ok']);caps=self.call('system.capabilities',{})['result'];self.assertEqual(caps['maintenance_actions'],[]);self.assertEqual(caps['maintenance_plan_versions'],[1,2]);self.assertTrue(caps['maintenance_preparation_preflight'])
