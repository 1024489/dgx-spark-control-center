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


if __name__=='__main__':unittest.main()
