"""继任明确恢复预览绑定原前驱，未投递时不得误判为独立新任务。"""
import subprocess
import unittest
import test_ingress_successor_jobs as fixture


class SuccessorRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.f=fixture.SuccessorJobsTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        from controller.ingress_tasks import IngressRecoveryJobs
        self.jobs=IngressRecoveryJobs(self.f.store,self.f.wire.transport,self.f.f.authority)

    def test_undelivered_first_command_can_preview_explicit_revoke_with_original_predecessor(self):
        original=self.f.store.new_successor_command
        def stop(*args,**kwargs):result=original(*args,**kwargs);self.f.stopped=True;return result
        from unittest.mock import patch
        with patch.object(self.f.store,'new_successor_command',side_effect=stop),self.assertRaises(ValueError):self.f.jobs.run_successor(self.f.f.task['id'])
        plan=self.jobs.successor_recovery_preview('admin',self.f.f.task['id'],direction='rollback')
        self.assertEqual(plan['schema_version'],3);self.assertEqual(plan['predecessor'],self.f.f.plan['predecessor'])
        self.assertFalse(plan['observation']['found']);self.assertIsNone(plan['observation']['command'])
        self.assertEqual(self.f.store.get_recovery_preview('admin',plan['preview_id']),plan)

    def test_lost_prepare_reply_can_preview_explicit_recovery_without_reexecuting(self):
        original=self.f.lose('ingress.migration.prepare')
        with self.assertRaises(subprocess.TimeoutExpired):self.f.jobs.run_successor(self.f.f.task['id'])
        self.f.wire.transport.runner=original;before=len(self.f.writes())
        plan=self.jobs.successor_recovery_preview('admin',self.f.f.task['id'],direction='apply')
        self.assertTrue(plan['observation']['found']);self.assertEqual(plan['predecessor'],self.f.f.plan['predecessor']);self.assertEqual(len(self.f.writes()),before)
        payload={k:plan[k] for k in ('preview_id','plan_sha256','control_generation')}
        with self.assertRaises(ValueError):self.f.store.submit_recovery('admin','unsupported',payload,self.f.f.authority)

    def test_explicit_revoke_of_undelivered_successor_fences_late_prepare(self):
        original=self.f.store.new_successor_command
        def stop(*args,**kwargs):result=original(*args,**kwargs);self.f.stopped=True;return result
        from unittest.mock import patch
        with patch.object(self.f.store,'new_successor_command',side_effect=stop),self.assertRaises(ValueError):self.f.jobs.run_successor(self.f.f.task['id'])
        plan=self.jobs.successor_recovery_preview('admin',self.f.f.task['id'],direction='rollback');payload={k:plan[k] for k in ('preview_id','plan_sha256','control_generation')}
        request=self.f.store.submit_successor_recovery('admin','revoke',payload,self.f.f.authority)
        self.assertEqual(self.jobs.run_recovery(request['id'])['status'],'succeeded');self.assertEqual(self.f.store.get(self.f.f.task['id'])['status'],'cancelled')
        original_command=self.f.store.command(self.f.f.task['id'],self.f.f.plan['command_revision']+1)
        with self.assertRaises(ValueError):self.f.wire.transport.exchange('prepare',self.f.f.spec,self.f.f.task['id'],current_boot=original_command['expected_boot'],command_revision=original_command['command_revision'],command_key=original_command['command_key'],predecessor=original_command['predecessor'])
        with self.f.store.connect() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM resource_locks WHERE task_id=?',(self.f.f.task['id'],)).fetchone()[0],0)

    def test_explicit_continue_after_lost_prepare_applies_original_plan(self):
        original=self.f.lose('ingress.migration.prepare')
        with self.assertRaises(subprocess.TimeoutExpired):self.f.jobs.run_successor(self.f.f.task['id'])
        self.f.wire.transport.runner=original;plan=self.jobs.successor_recovery_preview('admin',self.f.f.task['id'],direction='apply');payload={k:plan[k] for k in ('preview_id','plan_sha256','control_generation')}
        request=self.f.store.submit_successor_recovery('admin','continue',payload,self.f.f.authority)
        self.assertEqual(self.jobs.run_recovery(request['id'])['status'],'succeeded');self.assertEqual(self.f.store.get(self.f.f.task['id'])['status'],'succeeded')
        self.assertEqual([r['method'] for r in self.f.writes()],['ingress.migration.prepare','ingress.migration.apply'])

    def test_explicit_continue_of_undelivered_prepare_fences_original_late_command(self):
        original=self.f.store.new_successor_command
        def stop(*args,**kwargs):result=original(*args,**kwargs);self.f.stopped=True;return result
        from unittest.mock import patch
        with patch.object(self.f.store,'new_successor_command',side_effect=stop),self.assertRaises(ValueError):self.f.jobs.run_successor(self.f.f.task['id'])
        original_command=self.f.store.command(self.f.f.task['id'],self.f.f.plan['command_revision']+1)
        plan=self.jobs.successor_recovery_preview('admin',self.f.f.task['id'],direction='apply');payload={k:plan[k] for k in ('preview_id','plan_sha256','control_generation')}
        request=self.f.store.submit_successor_recovery('admin','resume-undelivered',payload,self.f.f.authority)
        self.assertEqual(self.jobs.run_recovery(request['id'])['status'],'succeeded');self.assertEqual(self.f.store.get(self.f.f.task['id'])['status'],'succeeded')
        writes=self.f.writes();self.assertEqual([r['params']['command_revision'] for r in writes],[original_command['command_revision']+1,original_command['command_revision']+2])
        with self.assertRaises(ValueError):self.f.wire.transport.exchange('prepare',self.f.f.spec,self.f.f.task['id'],current_boot=original_command['expected_boot'],command_revision=original_command['command_revision'],command_key=original_command['command_key'],predecessor=original_command['predecessor'])

    def test_stale_initial_observation_cannot_overtake_accepted_recovery(self):
        original=self.f.lose('ingress.migration.prepare')
        with self.assertRaises(subprocess.TimeoutExpired):self.f.jobs.run_successor(self.f.f.task['id'])
        self.f.wire.transport.runner=original
        stale=self.f.wire.transport.exchange('find',self.f.f.spec,self.f.f.task['id'],predecessor=self.f.f.plan['predecessor'])
        plan=self.jobs.successor_recovery_preview('admin',self.f.f.task['id'],direction='apply');payload={k:plan[k] for k in ('preview_id','plan_sha256','control_generation')}
        self.f.store.submit_successor_recovery('admin','protect-recovery',payload,self.f.f.authority)
        before=self.f.store.checkpoints(self.f.f.task['id'])['ingress-observation']
        with self.assertRaises(ValueError):self.f.store.observe(self.f.f.task['id'],stale,self.f.f.authority)
        self.assertEqual(self.f.store.checkpoints(self.f.f.task['id'])['ingress-observation'],before)

    def test_revoke_reply_loss_reconciles_same_request_after_write_gate_closes(self):
        original=self.f.store.new_successor_command
        def stop(*args,**kwargs):result=original(*args,**kwargs);self.f.stopped=True;return result
        from unittest.mock import patch
        with patch.object(self.f.store,'new_successor_command',side_effect=stop),self.assertRaises(ValueError):self.f.jobs.run_successor(self.f.f.task['id'])
        plan=self.jobs.successor_recovery_preview('admin',self.f.f.task['id'],direction='rollback');payload={k:plan[k] for k in ('preview_id','plan_sha256','control_generation')}
        request=self.f.store.submit_successor_recovery('admin','revoke-lost',payload,self.f.f.authority);runner=self.f.lose('ingress.migration.rollback')
        with self.assertRaises(subprocess.TimeoutExpired):self.jobs.run_recovery(request['id'])
        self.f.wire.transport.runner=runner;self.f.wire.control['ingress_migration']=False;self.f.wire.write('control.json',self.f.wire.control);self.f.f.f.f.f.permissions['ingress_migration']=False
        before=len([r for r in self.f.wire.remote_calls if r['method']=='ingress.migration.rollback'])
        self.assertEqual(self.jobs.reconcile_recovery(request['id'])['status'],'succeeded');self.assertEqual(self.f.store.get(self.f.f.task['id'])['status'],'cancelled')
        self.assertEqual(len([r for r in self.f.wire.remote_calls if r['method']=='ingress.migration.rollback']),before)

    def test_changed_boot_explicitly_reconfirms_only_revoke_and_preserves_original_source(self):
        original=self.f.store.new_successor_command
        def stop(*args,**kwargs):result=original(*args,**kwargs);self.f.stopped=True;return result
        from unittest.mock import patch
        with patch.object(self.f.store,'new_successor_command',side_effect=stop),self.assertRaises(ValueError):self.f.jobs.run_successor(self.f.f.task['id'])
        self.f.wire.m.boot='33333333-3333-4333-8333-333333333333'
        with self.assertRaises(ValueError):self.jobs.successor_recovery_preview('admin',self.f.f.task['id'],direction='apply')
        plan=self.jobs.successor_recovery_preview('admin',self.f.f.task['id'],direction='rollback');self.assertNotEqual(plan['unprepared_spec']['source_sha256'],self.f.f.spec['source_sha256'])
        payload={k:plan[k] for k in ('preview_id','plan_sha256','control_generation')};request=self.f.store.submit_successor_recovery('admin','reconfirm',payload,self.f.f.authority)
        self.assertEqual(self.jobs.run_recovery(request['id'])['status'],'succeeded')
        self.assertEqual(self.f.store.origin(self.f.f.spec['node_id'],self.f.f.spec['generation'])['spec'],self.f.f.spec)


if __name__=='__main__':unittest.main()
