"""继任后台沿原任务执行，中断后只查询原意图。"""
import json
import subprocess
import unittest
import test_ingress_successor_cas as fixture


class SuccessorJobsTests(unittest.TestCase):
    def setUp(self):
        self.f=fixture.SuccessorCASTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        from controller.ingress_tasks import IngressJobs
        self.store=self.f.store;self.wire=self.f.f.f.f.f;self.stopped=False
        self.jobs=IngressJobs(self.store,self.wire.transport,self.f.authority,stopping=lambda:self.stopped)

    def writes(self):return [r for r in self.wire.remote_calls if r['method'] in ('ingress.migration.prepare','ingress.migration.apply')]

    def lose(self,method):
        original=self.wire.transport.runner
        def runner(args,**kwargs):
            result=original(args,**kwargs)
            if json.loads(kwargs['input'])['method']==method:raise subprocess.TimeoutExpired(args,kwargs['timeout'])
            return result
        self.wire.transport.runner=runner;return original

    def test_run_prepares_applies_and_finishes_same_task(self):
        result=self.jobs.run_successor(self.f.task['id'])
        self.assertEqual(result['status'],'succeeded');self.assertEqual(self.f.current()['migration_id'],self.f.task['id'])
        self.assertEqual([r['method'] for r in self.writes()],['ingress.migration.prepare','ingress.migration.apply'])
        with self.store.connect() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM resource_locks WHERE task_id=?',(self.f.task['id'],)).fetchone()[0],0)

    def test_lost_apply_reconciles_original_without_any_new_writes(self):
        original=self.lose('ingress.migration.apply')
        with self.assertRaises(subprocess.TimeoutExpired):self.jobs.run_successor(self.f.task['id'])
        self.wire.transport.runner=original;self.wire.control['ingress_migration']=False;self.wire.write('control.json',self.wire.control);self.f.f.f.f.permissions['ingress_migration']=False
        before=len(self.writes());result=self.jobs.reconcile_successor(self.f.task['id'])
        self.assertEqual(result['status'],'succeeded');self.assertEqual(len(self.writes()),before)

    def test_lost_prepare_reconciles_without_auto_apply(self):
        original=self.lose('ingress.migration.prepare')
        with self.assertRaises(subprocess.TimeoutExpired):self.jobs.run_successor(self.f.task['id'])
        self.wire.transport.runner=original;before=len(self.writes());result=self.jobs.reconcile_successor(self.f.task['id'])
        self.assertEqual(result['status'],'needs_attention');self.assertEqual(len(self.writes()),before)
        with self.store.connect() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM resource_locks WHERE task_id=?',(self.f.task['id'],)).fetchone()[0],2)

    def test_stopping_after_persisted_first_intent_does_not_send(self):
        original=self.store.new_successor_command
        def issue(*args,**kwargs):
            result=original(*args,**kwargs);self.stopped=True;return result
        from unittest.mock import patch
        with patch.object(self.store,'new_successor_command',side_effect=issue),self.assertRaises(ValueError):self.jobs.run_successor(self.f.task['id'])
        self.assertEqual(self.writes(),[]);self.assertEqual(self.store.get(self.f.task['id'])['status'],'needs_attention')

    def test_legacy_recovery_cannot_take_over_successor_without_predecessor_support(self):
        original=self.lose('ingress.migration.prepare')
        with self.assertRaises(subprocess.TimeoutExpired):self.jobs.run_successor(self.f.task['id'])
        self.wire.transport.runner=original
        from controller.ingress_tasks import IngressRecoveryJobs
        recovery=IngressRecoveryJobs(self.store,self.wire.transport,self.f.authority)
        before=len(self.writes())
        with self.assertRaises(ValueError):recovery.recovery_preview('admin',self.f.task['id'],direction='apply')
        self.assertEqual(len(self.writes()),before);self.assertEqual(self.store.get(self.f.task['id'])['status'],'needs_attention')

    def test_dedicated_worker_executes_queued_successor_on_same_original_task(self):
        import tempfile,threading,time
        from pathlib import Path
        from controller.rpc import RPCService
        from controller.daemon import ControllerServer
        from controller.ingress_tasks import IngressJobs
        with tempfile.TemporaryDirectory(prefix='successor-worker-',dir='/private/tmp') as folder:
            service=RPCService(folder);service.tasks=self.store;service.ingress_store=self.store;service.ingress_transport=self.wire.transport
            service.ingress_jobs=lambda stopping:IngressJobs(self.store,self.wire.transport,self.f.authority,stopping=stopping)
            server=ControllerServer(Path(folder),service=service);thread=threading.Thread(target=server.serve_forever);thread.start()
            try:
                end=time.monotonic()+5
                while self.store.get(self.f.task['id'])['status']=='queued' and time.monotonic()<end:time.sleep(.02)
                while self.store.get(self.f.task['id'])['status'] in ('checking','running','verifying') and time.monotonic()<end:time.sleep(.02)
                self.assertEqual(self.store.get(self.f.task['id'])['status'],'succeeded')
                self.assertEqual([r['method'] for r in self.writes()],['ingress.migration.prepare','ingress.migration.apply'])
            finally:server.shutdown();thread.join(4)

    def test_worker_lost_apply_reply_reconciles_without_second_write(self):
        import tempfile,threading,time
        from pathlib import Path
        from controller.rpc import RPCService
        from controller.daemon import ControllerServer
        from controller.ingress_tasks import IngressJobs
        self.lose('ingress.migration.apply')
        with tempfile.TemporaryDirectory(prefix='successor-worker-lost-',dir='/private/tmp') as folder:
            service=RPCService(folder);service.tasks=self.store;service.ingress_store=self.store;service.ingress_transport=self.wire.transport
            service.ingress_jobs=lambda stopping:IngressJobs(self.store,self.wire.transport,self.f.authority,stopping=stopping)
            server=ControllerServer(Path(folder),service=service);thread=threading.Thread(target=server.serve_forever);thread.start()
            try:
                end=time.monotonic()+8
                while self.store.get(self.f.task['id'])['status']!='succeeded' and time.monotonic()<end:time.sleep(.02)
                self.assertEqual(self.store.get(self.f.task['id'])['status'],'succeeded')
                self.assertEqual([r['method'] for r in self.writes()],['ingress.migration.prepare','ingress.migration.apply'])
                self.assertTrue(any(r['method']=='ingress.migration.find' for r in self.wire.remote_calls))
            finally:server.shutdown();thread.join(4)


if __name__=='__main__':unittest.main()
