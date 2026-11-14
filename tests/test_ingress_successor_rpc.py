"""继任预览可由管理员回看，执行入口在恢复接通前保持关闭。"""
import tempfile
import unittest
from pathlib import Path
from controller.rpc import RPCService,Principal
import test_ingress_successor_store as fixture


class SuccessorRPCTests(unittest.TestCase):
    def setUp(self):
        self.f=fixture.SuccessorStoreTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.f.f.f.f.m.boot='22222222-2222-4222-8222-222222222222'
        self.temp=tempfile.TemporaryDirectory(prefix='successor-preview-rpc-',dir='/private/tmp');self.addCleanup(self.temp.cleanup)
        self.service=RPCService(Path(self.temp.name));self.service.tasks=self.f.store;self.service.ingress_store=self.f.store;self.service.ingress_transport=self.f.f.f.f.transport
        self.service.role_lookup=lambda actor:'admin' if actor=='admin' else 'viewer';self.service.ingress_health=lambda:dict(status='ready',alive=True)

    def call(self,method,params=None,actor='admin',role='admin'):
        return self.service.handle(dict(version=1,id='successor',method=method,params=params or {}),Principal(actor,role))

    def test_admin_can_preview_submit_and_replay_exact_successor(self):
        response=self.call('ingress.successor.preview');self.assertTrue(response['ok'],response);plan=response['result'];self.assertEqual(plan['schema_version'],2)
        view=self.call('ingress.preview.get',dict(preview_id=plan['preview_id']));self.assertTrue(view['ok'],view);self.assertTrue(view['result']['execution_available'])
        payload={k:plan[k] for k in ('preview_id','plan_sha256','control_generation')}
        params=dict(action='migrate_ingress_successor',key='successor',payload=payload)
        result=self.call('tasks.submit',params);self.assertTrue(result['ok'],result);self.assertEqual(result['result']['status'],'queued')
        self.f.f.f.f.control['ingress_migration']=False;self.f.f.f.f.write('control.json',self.f.f.f.f.control)
        self.assertEqual(self.call('tasks.submit',params)['result'],result['result'])

    def test_explicit_successor_recovery_is_available_and_finishes_same_original(self):
        import subprocess
        plan=self.call('ingress.successor.preview')['result'];payload={k:plan[k] for k in ('preview_id','plan_sha256','control_generation')}
        submitted=self.call('tasks.submit',dict(action='migrate_ingress_successor',key='original',payload=payload));self.assertTrue(submitted['ok'],submitted);task=submitted['result']
        runner=self.f.f.f.f.transport.runner
        def lose(args,**kwargs):
            value=runner(args,**kwargs)
            if __import__('json').loads(kwargs['input'])['method']=='ingress.migration.prepare':raise subprocess.TimeoutExpired(args,kwargs['timeout'])
            return value
        self.f.f.f.f.transport.runner=lose
        with self.assertRaises(subprocess.TimeoutExpired):self.service.ingress_jobs().run_successor(task['id'])
        self.f.f.f.f.transport.runner=runner
        response=self.call('ingress.successor.recovery.preview',dict(task_id=task['id'],direction='apply'));self.assertTrue(response['ok'],response);recovery=response['result'];self.assertEqual(recovery['schema_version'],3)
        self.assertTrue(self.call('ingress.recovery.preview.get',dict(preview_id=recovery['preview_id']))['result']['execution_available'])
        request=self.call('tasks.submit',dict(action='recover_ingress',key='successor-recovery',payload={k:recovery[k] for k in ('preview_id','plan_sha256','control_generation')}));self.assertTrue(request['ok'],request)
        self.assertEqual(self.service.ingress_jobs().run_recovery(request['result']['id'])['status'],'succeeded')
        self.assertEqual(self.f.store.get(task['id'])['status'],'succeeded')

    def test_withdraw_successor_blocks_late_submit(self):
        plan=self.call('ingress.successor.preview')['result'];payload={k:plan[k] for k in ('preview_id','plan_sha256','control_generation')}
        params=dict(action='migrate_ingress_successor',key='withdrawn',payload=payload)
        self.assertTrue(self.call('tasks.withdraw',params)['result']['withdrawn']);self.assertFalse(self.call('tasks.submit',params)['ok'])

    def test_concurrent_same_key_returns_original_if_fence_fails_after_other_acceptance(self):
        import subprocess,threading
        from unittest.mock import patch
        plan=self.call('ingress.successor.preview')['result'];payload={k:plan[k] for k in ('preview_id','plan_sha256','control_generation')}
        params=dict(action='migrate_ingress_successor',key='concurrent',payload=payload);entered=threading.Event();release=threading.Event();results=[]
        original=self.f.f.f.f.transport.fence
        def fence(*args,**kwargs):
            if threading.current_thread().name=='late-retry':
                entered.set();self.assertTrue(release.wait(4));raise subprocess.TimeoutExpired('fixture',1)
            return original(*args,**kwargs)
        def retry():results.append(self.call('tasks.submit',params))
        thread=threading.Thread(target=retry,name='late-retry')
        try:
            with patch.object(self.f.f.f.f.transport,'fence',side_effect=fence):
                thread.start();self.assertTrue(entered.wait(4));first=self.call('tasks.submit',params);self.assertTrue(first['ok'],first)
                self.f.f.f.f.control['ingress_migration']=False;self.f.f.f.f.write('control.json',self.f.f.f.f.control);release.set();thread.join(4)
            self.assertFalse(thread.is_alive());self.assertEqual(results[0],first)
        finally:release.set();thread.join(4)

    def test_concurrent_retry_never_receives_different_payload_or_revoked_admin_receipt(self):
        import subprocess,threading
        from unittest.mock import patch
        original_fence=self.f.f.f.f.transport.fence;original_roles=self.service.role_lookup
        for mode in ('different-payload','revoked-role'):
            plan=self.call('ingress.successor.preview')['result'];payload={k:plan[k] for k in ('preview_id','plan_sha256','control_generation')}
            first_params=dict(action='migrate_ingress_successor',key='guard-'+mode,payload=payload)
            late_payload=dict(payload,plan_sha256='f'*64) if mode=='different-payload' else dict(payload)
            late_params=dict(action='migrate_ingress_successor',key='guard-'+mode,payload=late_payload);entered=threading.Event();release=threading.Event();results=[]
            def fence(*args,**kwargs):
                if threading.current_thread().name=='guarded-retry':
                    entered.set();self.assertTrue(release.wait(4));raise subprocess.TimeoutExpired('fixture',1)
                return original_fence(*args,**kwargs)
            thread=threading.Thread(target=lambda:results.append(self.call('tasks.submit',late_params)),name='guarded-retry')
            try:
                with patch.object(self.f.f.f.f.transport,'fence',side_effect=fence):
                    thread.start();self.assertTrue(entered.wait(4));first=self.call('tasks.submit',first_params);self.assertTrue(first['ok'],first)
                    if mode=='revoked-role':self.service.role_lookup=lambda actor:'viewer'
                    release.set();thread.join(4)
                self.assertFalse(thread.is_alive());self.assertFalse(results[0]['ok']);self.assertNotIn('result',results[0])
            finally:release.set();thread.join(4);self.service.role_lookup=original_roles

    def test_nonadmin_cannot_generate_or_read_successor_preview(self):
        self.assertEqual(self.call('ingress.successor.preview',actor='viewer',role='viewer')['error']['code'],'forbidden')

    def test_expired_fence_during_sampling_is_not_refreshed_at_storage(self):
        original=self.f.f.f.f.transport.catalog
        def slow(*args,**kwargs):
            value=original(*args,**kwargs);self.f.f.now[0]+=31;return value
        from unittest.mock import patch
        with patch.object(self.f.f.f.f.transport,'catalog',side_effect=slow):self.assertFalse(self.call('ingress.successor.preview')['ok'])
        with self.f.store.connect() as db:self.assertEqual(db.execute("SELECT COUNT(*) FROM ingress_previews WHERE json_extract(plan,'$.schema_version')=2").fetchone()[0],0)

    def test_real_unix_uid_and_dedicated_worker_complete_public_successor(self):
        import threading,time
        from controller.daemon import ControllerServer,rpc_exchange
        server=ControllerServer(Path(self.temp.name),service=self.service);thread=threading.Thread(target=server.serve_forever);thread.start()
        def rpc(method,params=None):return rpc_exchange(server.path,dict(version=1,id='unix-successor',method=method,params=params or {}))
        try:
            end=time.monotonic()+6
            while not self.service.ingress_health().get('alive') and time.monotonic()<end:time.sleep(.02)
            preview=rpc('ingress.successor.preview');self.assertTrue(preview['ok'],preview);plan=preview['result']
            payload={k:plan[k] for k in ('preview_id','plan_sha256','control_generation')}
            submitted=rpc('tasks.submit',dict(action='migrate_ingress_successor',key='uid-successor',payload=payload));self.assertTrue(submitted['ok'],submitted);task_id=submitted['result']['id']
            while self.f.store.get(task_id)['status'] not in ('succeeded','failed','needs_attention') and time.monotonic()<end:time.sleep(.02)
            result=rpc('tasks.get',dict(task_id=task_id));self.assertTrue(result['ok'],result);self.assertEqual(result['result']['status'],'succeeded')
            self.assertEqual(rpc('tasks.find',dict(key='uid-successor'))['result']['task']['id'],task_id)
        finally:server.shutdown();thread.join(4)

    def test_real_unix_uid_can_confirm_recovery_after_prepare_reply_loss(self):
        import json,subprocess,threading,time
        from controller.daemon import ControllerServer,rpc_exchange
        runner=self.f.f.f.f.transport.runner;lost=[]
        def lose(args,**kwargs):
            value=runner(args,**kwargs)
            if json.loads(kwargs['input'])['method']=='ingress.migration.prepare' and not lost:lost.append(True);raise subprocess.TimeoutExpired(args,kwargs['timeout'])
            return value
        self.f.f.f.f.transport.runner=lose
        server=ControllerServer(Path(self.temp.name),service=self.service);thread=threading.Thread(target=server.serve_forever);thread.start()
        def rpc(method,params=None):return rpc_exchange(server.path,dict(version=1,id='unix-recovery',method=method,params=params or {}))
        try:
            end=time.monotonic()+8
            while not self.service.ingress_health().get('alive') and time.monotonic()<end:time.sleep(.02)
            preview=rpc('ingress.successor.preview');self.assertTrue(preview['ok'],preview);plan=preview['result'];payload={k:plan[k] for k in ('preview_id','plan_sha256','control_generation')}
            submitted=rpc('tasks.submit',dict(action='migrate_ingress_successor',key='uid-lost',payload=payload));self.assertTrue(submitted['ok'],submitted);task_id=submitted['result']['id']
            while self.f.store.get(task_id)['status']!='needs_attention' and time.monotonic()<end:time.sleep(.02)
            self.assertEqual(self.f.store.get(task_id)['status'],'needs_attention');self.f.f.f.f.transport.runner=runner
            preview=rpc('ingress.successor.recovery.preview',dict(task_id=task_id,direction='apply'));self.assertTrue(preview['ok'],preview);recovery=preview['result']
            request=rpc('tasks.submit',dict(action='recover_ingress',key='uid-recover',payload={k:recovery[k] for k in ('preview_id','plan_sha256','control_generation')}));self.assertTrue(request['ok'],request);request_id=request['result']['id']
            while self.f.store.get(request_id)['status'] not in ('succeeded','failed','needs_attention') and time.monotonic()<end:time.sleep(.02)
            self.assertEqual(self.f.store.get(request_id)['status'],'succeeded');self.assertEqual(self.f.store.get(task_id)['status'],'succeeded')
        finally:server.shutdown();thread.join(4)


if __name__=='__main__':unittest.main()
