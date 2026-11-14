"""GPU任务经认证RPC受理、后台执行及按原编号显式恢复。"""
import threading
import time
import unittest
import contextlib
import io
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from controller.daemon import ControllerServer,rpc_exchange
from controller.model_validation_tasks import ModelValidations
from controller.rpc import Principal
import test_model_workflow as workflow


class ModelValidationRPCTests(unittest.TestCase):
    setUp=workflow.ModelWorkflowTests.setUp
    call=workflow.ModelWorkflowTests.call
    state=workflow.ModelWorkflowTests.state
    entry=workflow.ModelWorkflowTests.entry
    exchange=workflow.ModelWorkflowTests.exchange
    node_result=staticmethod(workflow.ModelWorkflowTests.node_result)

    def wire(self):
        self.service.model_validation_store=self.store;self.service.model_transport=self.transport

    def request(self,key='gpu-rpc'):
        self.wire();preview=self.call('recipes.model.preview',{'recipe_id':self.recipe['id'],'revision':self.recipe['revision'],'runtime_task_id':self.runtime_id})
        self.assertTrue(preview['ok'],preview)
        payload={key:preview['result'][key] for key in ('recipe_id','revision','runtime_task_id','control_generation','plan_sha256')}
        return {'key':key,'action':'verify_recipe_model','payload':payload}

    def unknown_task(self):
        self.wire();self.unknown=True;task=self.store.submit_model(self.admin.identity,'unknown-model',
            {key:self.models.preview(self.recipe['id'],self.recipe['revision'],self.runtime_id)[key] for key in ('recipe_id','revision','runtime_task_id','control_generation','plan_sha256')},
            self.models.preview(self.recipe['id'],self.recipe['revision'],self.runtime_id))
        self.models.run(task['id']);self.assertEqual(self.store.get(task['id'])['status'],'needs_attention')
        return task

    def recovery(self,task,key='model-recovery'):
        return {'task_id':task['id'],'key':key,'control_generation':'owner-one'}

    def test_gpu_capability_and_submission_require_admin_and_independent_switch(self):
        request=self.request();caps=self.call('system.capabilities')['result']
        self.assertTrue(caps['model_verifications']);self.assertTrue(caps['verify_recipe_model']);self.assertFalse(caps['execute_modes'])
        for principal in (self.viewer,Principal('uid:503','operator')):
            self.assertEqual(self.call('tasks.submit',request,principal)['error']['code'],'forbidden')
            self.assertEqual(self.call('tasks.withdraw',request,principal)['error']['code'],'forbidden')
        self.transport.enabled=False;self.assertEqual(self.call('tasks.submit',request)['error']['code'],'unsupported')
        self.assertFalse(self.call('system.capabilities')['result']['verify_recipe_model'])

    def test_original_submission_is_returned_when_switch_closes_and_late_withdrawal_is_safe(self):
        request=self.request();first=self.call('tasks.submit',request);self.assertTrue(first['ok'],first)
        self.transport.enabled=False;self.assertEqual(self.call('tasks.submit',request)['result']['id'],first['result']['id'])
        other=dict(request,key='withdrawn-model');self.assertTrue(self.call('tasks.withdraw',other)['result']['withdrawn'])
        self.transport.enabled=True;self.assertFalse(self.call('tasks.submit',other)['ok'])
        self.assertFalse(self.call('tasks.submit',dict(request,key='bad',payload=dict(request['payload'],path='/outside')))['ok'])

    def test_explicit_recovery_has_query_withdrawal_and_closed_replay(self):
        task=self.unknown_task();params=self.recovery(task)
        first=self.call('recipes.model.recover',params);self.assertTrue(first['ok'],first);self.assertEqual(first['result']['status'],'queued')
        self.transport.enabled=False
        self.assertEqual(self.call('recipes.model.recover',params)['result'],first['result'])
        self.assertEqual(self.call('recipes.model.recovery.find',params)['result']['recovery'],first['result'])
        self.assertEqual(self.call('recipes.model.recover',dict(params,key='new'))['error']['code'],'unsupported')
        withdrawn=dict(params,key='withdrawn-recovery');self.assertTrue(self.call('recipes.model.recovery.withdraw',withdrawn)['result']['withdrawn'])
        self.transport.enabled=True;self.assertFalse(self.call('recipes.model.recover',withdrawn)['ok'])

    def test_recovery_is_admin_only_and_shares_keys_with_normal_and_cpu_recovery(self):
        task=self.unknown_task();params=self.recovery(task);self.assertTrue(self.call('recipes.model.recover',params)['ok'])
        for principal in (self.viewer,Principal('uid:503','operator')):
            self.assertEqual(self.call('recipes.model.recover',params,principal)['error']['code'],'forbidden')
            self.assertEqual(self.call('recipes.model.recovery.withdraw',params,principal)['error']['code'],'forbidden')
        with self.assertRaises(ValueError):self.store.submit(self.admin.identity,params['key'],'inspect',{})
        with self.store.connect(write=True) as db:db.execute("UPDATE tasks SET status='needs_attention' WHERE id=?",(self.runtime_id,))
        with self.assertRaises(ValueError):self.runtime_store.request_recovery(self.runtime_id,self.admin.identity,params['key'],'owner-one')
        self.runtime_store.request_recovery(self.runtime_id,self.admin.identity,'cpu-recovery-key','owner-one')
        self.assertFalse(self.call('recipes.model.recover',dict(params,key='cpu-recovery-key'))['ok'])

    def test_recovery_races_with_normal_task_and_cpu_recovery_have_one_winner(self):
        task=self.unknown_task();actor=self.admin.identity
        def race(key,left,right):
            barrier=threading.Barrier(2)
            def attempt(function):
                barrier.wait(timeout=2)
                try:function();return True
                except ValueError:return False
            with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(attempt,(left,right)))
            self.assertEqual(sum(results),1)
            with self.store.connect() as db:
                count=db.execute('SELECT COUNT(*) FROM tasks WHERE actor=? AND idem_key=?',(actor,key)).fetchone()[0]
                count+=sum(db.execute('SELECT COUNT(*) FROM '+table+' WHERE actor=? AND request_key=?',(actor,key)).fetchone()[0] for table in ('runtime_recovery_requests','model_recovery_requests'))
            self.assertEqual(count,1)
        key='model-vs-normal'
        race(key,lambda:self.store.submit(actor,key,'inspect',{}),lambda:self.store.request_model_recovery(task['id'],actor,key,'owner-one'))
        with self.store.connect(write=True) as db:
            db.execute("UPDATE model_recovery_requests SET status='completed'")
            db.execute("UPDATE tasks SET status='needs_attention' WHERE id=?",(self.runtime_id,))
        key='model-vs-cpu'
        race(key,lambda:self.runtime_store.request_recovery(self.runtime_id,actor,key,'owner-one'),lambda:self.store.request_model_recovery(task['id'],actor,key,'owner-one'))

    def test_background_recovery_only_cleans_original_and_restores_entry(self):
        task=self.unknown_task();params=self.recovery(task);self.assertTrue(self.call('recipes.model.recover',params)['ok'])
        with patch.object(ModelValidations,'_read_state',lambda instance,plan:self.state(plan)):
            self.service.model_validations.reconcile()
        self.assertEqual(self.store.get(task['id'])['status'],'failed');self.assertFalse(self.blocked)
        self.assertEqual(self.call('recipes.model.recovery.find',params)['result']['recovery']['status'],'completed')
        self.assertEqual(sum(request['method']=='model.probe' for request in self.operations),1)
        result=self.call('recipes.model.get',{'task_id':task['id']},self.viewer)
        self.assertTrue(result['ok'],result);self.assertTrue(result['result']['cleanup_confirmed']);self.assertFalse(result['result']['deployable'])

    def test_running_recovery_after_coordinator_restart_is_not_automatically_resent(self):
        task=self.unknown_task();params=self.recovery(task);self.assertTrue(self.call('recipes.model.recover',params)['ok'])
        with self.store.connect(write=True) as db:db.execute("UPDATE model_recovery_requests SET status='running'")
        count=len(self.operations);self.service.model_validations.reconcile()
        self.assertEqual(len(self.operations),count);self.assertEqual(self.store.get(task['id'])['status'],'needs_attention')
        self.assertEqual(self.call('recipes.model.recovery.find',params)['result']['recovery']['status'],'completed')

    def test_real_unix_worker_dispatches_accepted_gpu_task_and_keeps_result(self):
        request=self.request()
        with patch.object(ModelValidations,'_read_state',lambda instance,plan:self.state(plan)):
            server=ControllerServer(self.root,self.service);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            try:
                envelope={'version':1,'id':'gpu-unix','method':'tasks.submit','params':request}
                response=rpc_exchange(self.root/'control.sock',envelope);self.assertTrue(response['ok'],response);task=response['result']
                deadline=time.monotonic()+4
                while time.monotonic()<deadline:
                    current=self.store.get(task['id'])
                    if current['status'] in ('succeeded','failed','needs_attention'):break
                    time.sleep(.02)
                self.assertEqual(current['status'],'succeeded',self.store.events(task['id']))
                self.assertTrue(self.store.model(task['id'])['inference_confirmed'])
            finally:server.shutdown();thread.join(timeout=3)

    def test_daemon_main_configures_model_transport_before_starting_worker(self):
        import controller.daemon as daemon
        stopped=threading.Event();stopped.set()
        with patch.object(daemon,'configure_execution'),patch.object(daemon,'configure_runtime_transport'),patch.object(daemon,'configure_model_transport') as configure,\
             patch.object(daemon,'ControllerServer') as server,patch.object(daemon.signal,'signal'),patch.object(daemon.threading,'Event',return_value=stopped),patch.object(daemon.threading,'Thread') as thread,\
             patch('sys.argv',['spark-manager','--data-dir',str(self.root)]),contextlib.redirect_stdout(io.StringIO()):
            def construct(root,*,service_factory):
                self.assertEqual(root,self.root);server.return_value.service=service_factory();return server.return_value
            server.side_effect=construct
            thread.return_value.start.side_effect=lambda:self.assertEqual(configure.call_count,1)
            daemon.main()
        self.assertEqual(configure.call_count,1);self.assertEqual(configure.call_args.args[1],self.root)
        server.return_value.shutdown.assert_called_once()


if __name__=='__main__':unittest.main()
