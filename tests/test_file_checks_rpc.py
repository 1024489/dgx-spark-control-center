"""固定权重接口及真实套接字任务：提交连接不承载完整文件读取。"""
import copy
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path

from controller.daemon import ControllerServer, rpc_exchange
from controller.rpc import Principal, RPCService
from core.model_sources import resolve_model_source
from test_file_checks import FakeWeightFleet
from test_model_sources import source_nodes
from test_registry import document


class FileCheckRPCTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='sw-',dir='/tmp'); self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name); self.service=RPCService(self.root)
        registered=self.service.registry.save(document(),0); self.nodes=source_nodes()
        for node in self.nodes.values(): node['observed_at']=time.time()
        source=resolve_model_source(registered,self.nodes,'chat1')
        self.fleet=FakeWeightFleet({'chat1':source})
        def inventory(ids):
            for node in self.nodes.values(): node['observed_at']=time.time()
            return {key:self.nodes[key] for key in ids}
        self.fleet.inventory=inventory; self.service.fleet=self.fleet
        payload={'service_id':'chat1','catalog_revision':1,'source_fingerprint':source['fingerprint'],
                 'document':{'name':'真实套接字校验','description':'','overrides':{}}}
        saved=self.service.recipes.save_recipe('uid:501','recipe',payload,source)
        self.recipe=self.service.recipes.checkpoints(saved['id'])['recipe']

    def call(self,method,params=None,role='admin'):
        return self.service.handle({'version':1,'id':'weights','method':method,'params':params or {}},Principal('uid:501',role))

    def preview(self):
        result=self.call('models.weights.preview',{'recipe_id':self.recipe['id'],'revision':1})
        self.assertTrue(result['ok'],result); return result['result']

    def submission(self):
        plan=self.preview()
        return {'key':'complete','action':'verify_model_files',
                'payload':{'recipe_id':self.recipe['id'],'revision':1,'plan_sha256':plan['plan_sha256']}}

    def test_capability_is_explicit_and_independent_from_deployment(self):
        caps=self.call('system.capabilities')['result']
        self.assertTrue(caps['verify_model_files']); self.assertFalse(caps['deploy_models'])
        for role in ('viewer','operator'):
            self.assertFalse(self.call('system.capabilities',role=role)['result']['verify_model_files'])
        self.service.read_only=True
        self.assertFalse(self.call('system.capabilities')['result']['verify_model_files'])

    def test_preview_is_viewable_and_only_admin_can_submit_or_withdraw(self):
        self.assertTrue(self.call('models.weights.preview',{'recipe_id':self.recipe['id'],'revision':1},'viewer')['ok'])
        request=self.submission()
        for role in ('operator','viewer'):
            for method in ('tasks.submit','tasks.withdraw'):
                self.assertEqual(self.call(method,request,role)['error']['code'],'forbidden')
        self.service.read_only=True
        self.assertEqual(self.call('tasks.submit',request)['error']['code'],'forbidden')

    def test_retry_returns_original_task_before_recollecting_changed_source(self):
        request=self.submission(); first=self.call('tasks.submit',request)
        self.assertTrue(first['ok'],first)
        self.nodes['n1']['online']=False
        repeated=self.call('tasks.submit',request); self.assertTrue(repeated['ok'],repeated)
        self.assertEqual(first['result']['id'],repeated['result']['id'])
        changed=copy.deepcopy(request); changed['payload']['revision']=2
        self.assertFalse(self.call('tasks.submit',changed)['ok'])

    def test_withdrawn_key_cannot_later_publish_a_task(self):
        request=self.submission(); result=self.call('tasks.withdraw',request)
        self.assertTrue(result['ok'],result); self.assertTrue(result['result']['withdrawn'])
        self.assertFalse(self.call('tasks.submit',request)['ok'])
        self.assertIsNone(self.call('tasks.find',{'key':request['key']})['result']['task'])

    def test_request_rejects_caller_paths_and_baseline_without_complete_task(self):
        request=self.submission(); request['payload']['path']='/outside'
        self.assertFalse(self.call('tasks.submit',request)['ok'])
        self.assertFalse(self.call('models.weights.baseline',{'task_id':'missing'})['ok'])

    def test_baseline_picker_lists_only_complete_records_of_the_exact_source(self):
        query={'recipe_id':self.recipe['id'],'revision':1}
        empty=self.call('models.weights.baselines',query,'viewer')
        self.assertTrue(empty['ok'],empty); self.assertEqual(empty['result'],[])
        request=self.submission(); task=self.call('tasks.submit',request)['result']
        self.service.file_checks.run(task['id'])
        result=self.call('models.weights.baselines',query,'viewer')
        self.assertTrue(result['ok'],result); self.assertEqual(len(result['result']),1)
        summary=result['result'][0]
        self.assertEqual(summary['task_id'],task['id']); self.assertEqual(summary['source_id'],self.recipe['source_id'])
        self.assertTrue(summary['complete']); self.assertFalse(summary['trusted_source'])
        self.assertNotIn('nodes',summary)
        clone=self.service.recipes.clone_recipe('uid:501','clone',dict(query,name='共用来源'))
        recipe=self.service.recipes.checkpoints(clone['id'])['recipe']
        self.assertEqual(self.call('models.weights.baselines',{'recipe_id':recipe['id'],'revision':1})['result'],result['result'])
        self.assertFalse(self.call('models.weights.baselines',dict(query,source_id='outside'))['ok'])
        self.assertFalse(self.call('models.weights.baselines',{'recipe_id':'missing','revision':1})['ok'])

    def test_baseline_list_excludes_queued_failed_and_cancelled_checks(self):
        query={'recipe_id':self.recipe['id'],'revision':1}
        request=self.submission(); task=self.call('tasks.submit',request)['result']
        self.assertEqual(self.call('models.weights.baselines',query).get('result'),[])
        self.service.tasks.request_cancel(task['id'])
        request['key']='failed'; task=self.call('tasks.submit',request)['result']
        self.fleet.bad_bytes=True; self.service.file_checks.run(task['id'])
        self.assertEqual(self.service.tasks.get(task['id'])['status'],'failed')
        self.assertEqual(self.call('models.weights.baselines',query)['result'],[])

    def start_server(self):
        self.server=ControllerServer(self.root,self.service)
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True); self.thread.start()
        self.addCleanup(self.stop_server)

    def stop_server(self):
        self.server.shutdown(); self.thread.join(3)

    def socket_call(self,method,params):
        return rpc_exchange(self.server.path,{'version':1,'id':'socket','method':method,'params':params})

    def wait(self,task_id):
        deadline=time.monotonic()+4
        while time.monotonic()<deadline:
            task=self.socket_call('tasks.get',{'task_id':task_id})['result']
            if task['status'] in ('succeeded','failed','cancelled','needs_attention'): return task
            time.sleep(.02)
        self.fail('后台校验没有进入终态')

    def test_socket_submission_disconnect_does_not_stop_hash_and_receipt_survives_restart(self):
        request=self.submission(); self.start_server()
        first=self.socket_call('tasks.submit',request); self.assertTrue(first['ok'],first)
        task=first['result']; self.assertEqual(task['actor'],'uid:'+str(os.getuid()))
        self.assertEqual(self.wait(task['id'])['status'],'succeeded')
        result=self.socket_call('models.weights.baseline',{'task_id':task['id']})
        self.assertTrue(result['ok'],result); self.assertTrue(result['result']['complete'])
        self.stop_server()
        self.service=RPCService(self.root); self.server=ControllerServer(self.root,self.service)
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True); self.thread.start()
        self.assertTrue(self.socket_call('models.weights.baseline',{'task_id':task['id']})['ok'])

    def test_cancel_rpc_remains_responsive_while_reader_is_working(self):
        entered,release=threading.Event(),threading.Event(); original=self.fleet.weight_hash
        def slow(*args,**kwargs):
            entered.set(); release.wait(3); return original(*args,**kwargs)
        self.fleet.weight_hash=slow; request=self.submission(); self.start_server()
        task=self.socket_call('tasks.submit',request)['result']
        try:
            self.assertTrue(entered.wait(3))
            response=self.socket_call('tasks.cancel',{'task_id':task['id']})
            self.assertTrue(response['ok'],response); self.assertEqual(response['result']['status'],'running')
        finally: release.set()
        self.assertEqual(self.wait(task['id'])['status'],'cancelled')

    def test_worker_reconciles_unknown_reader_after_confirmed_release(self):
        self.fleet.error=True; self.fleet.busy=True; request=self.submission(); self.start_server()
        task=self.socket_call('tasks.submit',request)['result']
        self.assertEqual(self.wait(task['id'])['status'],'needs_attention')
        self.fleet.busy=False
        deadline=time.monotonic()+6
        while time.monotonic()<deadline:
            current=self.service.tasks.get(task['id'])
            if current['status']=='failed': break
            time.sleep(.03)
        self.assertEqual(current['status'],'failed')
