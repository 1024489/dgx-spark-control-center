"""管理员下载入口及任务列表投影；实际任务仍由同一协调后台执行。"""
import copy
import os
import threading
import time
import unittest

from controller.daemon import ControllerServer,rpc_exchange
from controller.rpc import Principal,RPCService
from core.database import canonical
import test_download_tasks as fixture


class DownloadRPCTests(unittest.TestCase):
    def setUp(self):
        self.data=fixture.DownloadTaskTests();self.data.setUp();self.addCleanup(self.data.doCleanups);self.data.actor='uid:'+str(os.geteuid());self.root=self.data.path.parent
        self.service=RPCService(self.root);self.admin=Principal(self.data.actor,'admin');self.roles={self.admin.identity:'admin'};self.service.role_lookup=lambda actor:self.roles.get(actor);self.ready=True;self.calls=[];self.gate=None;self.node_complete=False
        self.node_calls=[]
        owner=self
        class Transport:
            topology={'generation':'owner-one','roles':{'head':'head','worker':'worker','business':'business'}}
            def ready(self):return owner.ready
            def catalog(self,node,write=False):return dict(copy.deepcopy(owner.data.catalog),node_id=node)
            def exchange(self,node,request,spec,*,cancel_event=None):
                owner.calls.append(request['method']);task_id=request['params']['task_id']
                owner.node_calls.append((node,request['method']))
                def report(state):return dict(owner.data.report(task_id,state),node_id=node)
                if request['method']=='download.run':
                    while owner.gate is not None and not owner.gate.wait(.01):
                        if cancel_event is not None and cancel_event.is_set():raise ValueError('本次调用已中断')
                    owner.node_complete=True;return dict(ok=True,result=report('succeeded'))
                if request['method']=='download.verify':return dict(ok=True,result=dict(owner.data.verification(task_id),node_id=node))
                state='succeeded' if owner.node_complete else 'running'
                if request['method'] in ('download.signal','download.close'):state='succeeded' if owner.node_complete else 'cancelled' if request['method']=='download.close' else 'paused'
                return dict(ok=True,result=report(state))
        self.transport=Transport();self.service.download_transport=self.transport

    def call(self,method,params=None,principal=None):
        return self.service.handle(dict(version=1,id='download-rpc',method=method,params=params or {}),principal or self.admin)

    def preview(self):
        response=self.call('downloads.preview',dict(node_id='worker',root_id='weights',manifest=self.data.manifest));self.assertTrue(response['ok'],response);return response['result']

    def submit(self,key='download'):
        plan=self.preview();response=self.call('tasks.submit',dict(key=key,action='download_model',payload=self.data.payload(plan)));self.assertTrue(response['ok'],response);return response['result']

    def test_default_closed_capability_and_unconfigured_preview_never_creates_task(self):
        self.service.download_transport=None;caps=self.call('system.capabilities')['result'];self.assertTrue(caps['download_tasks']);self.assertFalse(caps['download_models'])
        response=self.call('downloads.preview',dict(node_id='worker',root_id='weights',manifest=self.data.manifest));self.assertEqual(response['error']['code'],'unsupported');self.assertEqual(self.data.count('tasks'),0)

    def test_only_admin_can_preview_submit_or_read_download_details(self):
        task=self.submit();plan=self.preview()
        for role in ('operator','viewer'):
            principal=Principal(self.admin.identity,role)
            for method,params in [('downloads.preview',dict(node_id='worker',root_id='weights',manifest=self.data.manifest)),('downloads.assets',{}),('tasks.submit',dict(key='other',action='download_model',payload=self.data.payload(plan))),('tasks.get',dict(task_id=task['id'])),('tasks.result',dict(task_id=task['id'])),('tasks.events',dict(task_id=task['id'])),('tasks.find',dict(key='download'))]:
                with self.subTest(role=role,method=method):self.assertEqual(self.call(method,params,principal)['error']['code'],'forbidden')

    def test_rpc_rebuilds_server_plan_and_binds_authenticated_actor(self):
        task=self.submit();record=self.service.download_store.download(task['id']);self.assertEqual(task['actor'],self.admin.identity);self.assertEqual(record['plan']['actor'],self.admin.identity)
        found=self.call('tasks.find',dict(key='download'))['result']['task'];self.assertEqual(found,task)
        self.ready=False;self.assertEqual(self.call('tasks.submit',dict(key='download',action='download_model',payload=task['payload']))['result'],task)
        self.assertEqual(self.data.count('tasks'),1)

    def test_expired_or_forged_preview_and_client_actor_do_not_admit(self):
        plan=self.preview();payload=self.data.payload(plan);payload['plan_sha256']='f'*64
        self.assertFalse(self.call('tasks.submit',dict(key='bad',action='download_model',payload=payload))['ok']);self.data.now=1121.
        self.assertFalse(self.call('tasks.submit',dict(key='expired',action='download_model',payload=self.data.payload(plan)))['ok']);self.data.now=1000.
        self.assertFalse(self.call('downloads.preview',dict(node_id='worker',root_id='weights',manifest=self.data.manifest,actor_key_sha256='f'*64))['ok']);self.assertEqual(self.data.count('tasks'),0)

    def test_current_role_resolver_and_readonly_override_stale_principal(self):
        self.roles[self.admin.identity]='operator';self.assertFalse(self.call('downloads.preview',dict(node_id='worker',root_id='weights',manifest=self.data.manifest))['ok']);self.roles[self.admin.identity]='admin'
        plan=self.preview();self.service.read_only=True;self.assertFalse(self.call('tasks.submit',dict(key='readonly',action='download_model',payload=self.data.payload(plan)))['ok']);self.assertEqual(self.data.count('tasks'),0)

    def test_stale_admin_principal_cannot_read_downloads_after_live_role_revocation(self):
        task=self.submit();self.roles[self.admin.identity]='operator'
        for method,params in [('downloads.assets',{}),('downloads.manifest',dict(task_id=task['id'])),('tasks.get',dict(task_id=task['id'])),('tasks.find',dict(key='download'))]:
            with self.subTest(method=method):self.assertEqual(self.call(method,params)['error']['code'],'forbidden')
        self.assertEqual(self.call('tasks.list')['result'],[]);self.assertFalse(self.call('system.capabilities')['result']['download_models'])

    def test_catalog_remains_readable_when_new_downloads_are_closed(self):
        self.ready=False;result=self.call('downloads.catalog',dict(node_id='worker'));self.assertTrue(result['ok'],result)
        self.assertEqual(result['result']['catalog']['roots'],self.data.catalog['roots']);self.assertFalse(result['result']['can_download']);self.assertEqual(self.data.count('tasks'),0)

    def test_withdrawal_works_while_execution_closed_and_blocks_original_submit(self):
        plan=self.preview();request=dict(key='withdrawn',action='download_model',payload=self.data.payload(plan));self.ready=False
        response=self.call('tasks.withdraw',request);self.assertTrue(response['ok'],response);self.assertTrue(response['result']['withdrawn']);self.ready=True
        self.assertFalse(self.call('tasks.submit',request)['ok']);self.assertEqual(self.data.count('tasks'),0)

    def test_task_list_projects_manifest_but_original_lookup_preserves_request(self):
        manifest=copy.deepcopy(self.data.manifest);manifest['files']=[dict(self.data.manifest['files'][0],path='part-'+str(i),url='https://models.example.org/'+('a'*700)+str(i)) for i in range(500)]
        for i in range(10):self.service.tasks.submit(self.admin.identity,'large-'+str(i),'download_model',dict(node_id='worker',root_id='weights',manifest=manifest,checked_at=1000.,plan_sha256='a'*64))
        result=self.call('tasks.list',dict(limit=10));self.assertTrue(result['ok'],result);self.assertLess(len(canonical(result).encode()),65536)
        for task in result['result']:self.assertNotIn('manifest',task['payload']);self.assertEqual(task['payload']['manifest_summary']['file_count'],500)
        self.assertEqual(self.call('tasks.find',dict(key='large-0'))['result']['task']['payload']['manifest'],manifest)

    def test_pause_control_is_idempotent_audited_and_withdrawable(self):
        task=self.submit();request=dict(key='pause',action='pause_download',payload=dict(task_id=task['id']));response=self.call('tasks.submit',request);self.assertTrue(response['ok'],response);control=response['result']
        self.assertEqual(control['status'],'succeeded');self.assertEqual(self.service.tasks.get(task['id'])['status'],'paused');command=self.service.download_store.download(task['id'])['command_id']
        self.assertEqual(self.call('tasks.submit',request)['result'],control);self.assertEqual(self.service.download_store.download(task['id'])['command_id'],command)
        result=self.call('tasks.result',dict(task_id=control['id']))['result']['download-control'];self.assertEqual(result['download_task_id'],task['id']);self.assertFalse(result['download_complete'])
        withdrawn=dict(request,key='new-pause');self.assertTrue(self.call('tasks.withdraw',withdrawn)['result']['withdrawn']);self.assertFalse(self.call('tasks.submit',withdrawn)['ok'])

    def resume_plan(self,sent=False):
        task=self.submit();store=self.service.download_store
        if sent:
            store.claim_download(task['id'],self.service.download_authority);record=store.begin_download(task['id'],self.service.download_authority);store.save_download_report(task['id'],self.data.report(task['id'],'paused'));store.finish_download_call(task['id'],record['call_id']);original=self.transport.exchange
            def exchange(node,request,spec,**kwargs):
                if request['method']=='download.resume':self.node_complete=True
                if request['method']=='download.status' and not self.node_complete:
                    self.calls.append(request['method']);self.node_calls.append((node,request['method']));return dict(ok=True,result=self.data.report(task['id'],'paused'))
                return original(node,request,spec,**kwargs)
            self.transport.exchange=exchange
        else:store.signal_download(task['id'],'pause',self.service.download_authority)
        result=self.call('downloads.resume.preview',dict(task_id=task['id']));self.assertTrue(result['ok'],result)
        plan=result['result'];return task,dict(key='resume',action='resume_download',payload={k:plan[k] for k in ('task_id','checked_at','plan_sha256')})

    def test_resume_capability_follows_current_admin_and_independent_switch(self):
        self.assertTrue(self.call('system.capabilities')['result']['download_resume']);self.ready=False;self.assertFalse(self.call('system.capabilities')['result']['download_resume'])
        self.ready=True;self.roles[self.admin.identity]='operator';self.assertFalse(self.call('system.capabilities')['result']['download_resume'])

    def test_integral_timestamp_from_native_json_keeps_original_download_plan_hash(self):
        plan=self.preview();payload=self.data.payload(plan);payload['checked_at']=int(payload['checked_at']);response=self.call('tasks.submit',dict(key='integral',action='download_model',payload=payload))
        self.assertTrue(response['ok'],response)

    def test_integral_timestamp_from_native_json_keeps_original_resume_plan_hash(self):
        task,request=self.resume_plan();request['payload']['checked_at']=int(request['payload']['checked_at']);response=self.call('tasks.submit',request)
        self.assertTrue(response['ok'],response);self.assertEqual(self.service.tasks.get(task['id'])['status'],'queued')

    def test_resume_rpc_rebuilds_plan_and_replays_accepted_request_after_expiry(self):
        task,request=self.resume_plan();response=self.call('tasks.submit',request);self.assertTrue(response['ok'],response);control=response['result'];self.assertEqual(control['action'],'resume_download');self.assertEqual(self.service.tasks.get(task['id'])['status'],'queued')
        self.ready=False;self.data.now=1121.;self.assertEqual(self.call('tasks.submit',request)['result'],control);self.assertEqual(self.data.count('tasks'),2)
        for role in ('operator','viewer'):
            principal=Principal(self.admin.identity,role)
            for method,params in [('downloads.resume.preview',dict(task_id=task['id'])),('tasks.submit',request),('tasks.withdraw',request),('tasks.get',dict(task_id=control['id']))]:
                with self.subTest(role=role,method=method):self.assertEqual(self.call(method,params,principal)['error']['code'],'forbidden')

    def test_resume_rpc_withdrawal_and_forged_hash_never_enqueue_original(self):
        task,request=self.resume_plan();forged=copy.deepcopy(request);forged['payload']['plan_sha256']='f'*64;self.assertFalse(self.call('tasks.submit',forged)['ok'])
        self.ready=False;withdrawn=self.call('tasks.withdraw',request);self.assertTrue(withdrawn['ok'],withdrawn);self.assertTrue(withdrawn['result']['withdrawn']);self.ready=True
        self.assertFalse(self.call('tasks.submit',request)['ok']);self.assertEqual(self.service.tasks.get(task['id'])['status'],'paused');self.assertEqual(self.data.count('tasks'),1)

    def test_real_daemon_resumes_same_node_action_and_registers_one_asset(self):
        task,request=self.resume_plan(True);store=self.service.download_store;original=store.download(task['id']);response=self.call('tasks.submit',request);self.assertTrue(response['ok'],response)
        server=ControllerServer(self.root,self.service);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            deadline=time.monotonic()+4
            while store.get(task['id'])['status']!='succeeded' and time.monotonic()<deadline:time.sleep(.01)
            self.assertEqual(store.get(task['id'])['status'],'succeeded');self.assertEqual(store.download(task['id'])['spec']['request'],original['spec']['request']);self.assertEqual(self.calls.count('download.resume'),1);self.assertNotIn('download.run',self.calls);self.assertEqual(self.data.count('download_assets'),1);self.assertEqual(self.data.count('resource_locks'),0)
        finally:server.shutdown();thread.join(timeout=3)
        reopened=RPCService(self.root);reopened.role_lookup=lambda actor:'admin';self.assertEqual(reopened.tasks.find(self.admin.identity,'resume'),response['result']);self.assertEqual(reopened.download_store.asset(task['id'])['total_bytes'],8)

    def test_unified_cancel_uses_download_close_rule_and_keeps_sent_locks(self):
        task=self.submit();store=self.service.download_store;store.claim_download(task['id'],self.service.download_authority);store.begin_download(task['id'],self.service.download_authority)
        result=self.call('tasks.cancel',dict(task_id=task['id']));self.assertTrue(result['ok'],result);self.assertEqual(store.download(task['id'])['command'],'cancel');self.assertEqual(self.data.count('resource_locks'),2)

    def test_real_daemon_finishes_after_client_disconnect_and_retains_asset_on_reopen(self):
        self.gate=threading.Event();server=ControllerServer(self.root,self.service);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        def remote(method,params=None):return rpc_exchange(server.path,dict(version=1,id='daemon-download',method=method,params=params or {}))
        try:
            plan=remote('downloads.preview',dict(node_id='worker',root_id='weights',manifest=self.data.manifest))['result'];task=remote('tasks.submit',dict(key='daemon',action='download_model',payload=self.data.payload(plan)))['result'];self.gate.set()
            deadline=time.monotonic()+4
            while time.monotonic()<deadline:
                latest=remote('tasks.get',dict(task_id=task['id']))['result']
                if latest['status']=='succeeded':break
                time.sleep(.03)
            self.assertEqual(latest['status'],'succeeded');self.assertEqual(remote('downloads.assets')['result'][0]['asset_id'],task['id'])
        finally:self.gate.set();server.shutdown();thread.join(timeout=3)
        reopened=RPCService(self.root);self.assertEqual(reopened.download_store.asset(task['id'])['total_bytes'],8);self.assertEqual(reopened.tasks.find(self.admin.identity,'daemon')['id'],task['id'])

    def test_download_wait_does_not_block_independent_inspection(self):
        self.gate=threading.Event();self.service.inspector=lambda:{'healthy':True};server=ControllerServer(self.root,self.service);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            task=self.submit();deadline=time.monotonic()+3
            while 'download.run' not in self.calls and time.monotonic()<deadline:time.sleep(.01)
            self.assertIn('download.run',self.calls);monitor=self.call('system.capabilities')['result']['download_monitor']['nodes']['worker'];self.assertEqual(monitor['status'],'ready');self.assertEqual(monitor['active_task_id'],task['id'])
            inspection=self.call('tasks.submit',dict(key='independent',action='inspect',payload={}))['result'];deadline=time.monotonic()+3
            while time.monotonic()<deadline:
                latest=self.service.tasks.get(inspection['id'])
                if latest['status']=='succeeded':break
                time.sleep(.02)
            self.assertEqual(latest['status'],'succeeded');self.assertNotEqual(self.service.tasks.get(task['id'])['status'],'succeeded')
        finally:self.gate.set();server.shutdown();thread.join(timeout=3)

    def test_rejected_second_daemon_does_not_replace_live_authority_resolver(self):
        server=ControllerServer(self.root,self.service);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            self.assertEqual(self.service.download_authority(self.admin.identity)['role'],'admin')
            with self.assertRaises(RuntimeError):ControllerServer(self.root,self.service,roles={})
            self.assertEqual(self.service.download_authority(self.admin.identity)['role'],'admin')
        finally:server.shutdown();thread.join(timeout=3)

    def test_hidden_downloads_do_not_hide_older_visible_tasks_from_operator_list(self):
        visible=self.service.tasks.submit(self.admin.identity,'old-inspection','inspect',{});self.data.now=1001.;self.submit()
        result=self.call('tasks.list',dict(limit=1),Principal(self.admin.identity,'operator'));self.assertTrue(result['ok'],result);self.assertEqual([task['id'] for task in result['result']],[visible['id']])

    def test_paused_sent_download_cancel_is_closed_by_real_daemon(self):
        task=self.submit();store=self.service.download_store;store.claim_download(task['id'],self.service.download_authority);store.begin_download(task['id'],self.service.download_authority);store.save_download_report(task['id'],self.data.report(task['id'],'paused'))
        server=ControllerServer(self.root,self.service);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            self.assertTrue(self.call('tasks.cancel',dict(task_id=task['id']))['ok']);deadline=time.monotonic()+4
            while time.monotonic()<deadline:
                if store.get(task['id'])['status']=='cancelled':break
                time.sleep(.02)
            self.assertEqual(store.get(task['id'])['status'],'cancelled');self.assertIn('download.close',self.calls);self.assertEqual(self.data.count('resource_locks'),0)
        finally:server.shutdown();thread.join(timeout=3)

    def test_other_node_long_download_does_not_starve_original_cancel(self):
        document=copy.deepcopy(self.data.document);document['nodes']['head']=dict(label='另一下载节点',role='spark',reserved_memory_gib=4);self.data.registry.save(document,1)
        plan=self.call('downloads.preview',dict(node_id='head',root_id='weights',manifest=self.data.manifest))['result'];old=self.call('tasks.submit',dict(key='head-original',action='download_model',payload=self.data.payload(plan)))['result'];store=self.service.download_store;store.claim_download(old['id'],self.service.download_authority);store.begin_download(old['id'],self.service.download_authority);store.attention_download(old['id'])
        self.gate=threading.Event();active=self.submit('worker-active');server=ControllerServer(self.root,self.service);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            deadline=time.monotonic()+3
            while ('worker','download.run') not in self.node_calls and time.monotonic()<deadline:time.sleep(.01)
            self.assertIn(('worker','download.run'),self.node_calls);self.assertTrue(self.call('tasks.cancel',dict(task_id=old['id']))['ok']);deadline=time.monotonic()+4
            while store.get(old['id'])['status']!='cancelled' and time.monotonic()<deadline:time.sleep(.02)
            self.assertEqual(store.get(old['id'])['status'],'cancelled');self.assertIn(('head','download.close'),self.node_calls);self.assertNotIn(('worker','download.close'),self.node_calls);self.assertNotEqual(store.get(active['id'])['status'],'succeeded')
        finally:self.gate.set();server.shutdown();thread.join(timeout=3)
