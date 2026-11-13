"""续传前必须证明原协调调用已结束；旧调用不能清除新调用的占用。"""
import unittest
import sqlite3
from unittest.mock import patch
import test_download_tasks as fixture
import test_download_jobs as job_fixture


class DownloadCallOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.data=fixture.DownloadTaskTests();self.data.setUp();self.addCleanup(self.data.doCleanups);self.store=self.data.store

    def test_begin_persists_call_identity_before_returning_request(self):
        task_id=self.data.running();record=self.store.download(task_id);self.assertTrue(record['call_active']);self.assertRegex(record['call_id'],r'^[0-9a-f]{32}$')
        self.assertEqual(self.store.checkpoints(task_id)['download-intent']['call_id'],record['call_id'])

    def test_only_matching_finished_call_can_release_ownership(self):
        task_id=self.data.running();record=self.store.download(task_id);self.store.finish_download_call(task_id,'f'*32);self.assertTrue(self.store.download(task_id)['call_active'])
        self.store.finish_download_call(task_id,record['call_id']);self.assertFalse(self.store.download(task_id)['call_active']);self.assertEqual(self.data.count('resource_locks'),2)

    def test_reconcile_claims_one_call_and_old_finish_cannot_release_new_call(self):
        task_id=self.data.running();first=self.store.download(task_id)['call_id'];self.store.attention_download(task_id)
        self.assertIsNone(self.store.claim_reconcile_call(task_id));self.store.finish_download_call(task_id,first);second=self.store.claim_reconcile_call(task_id);self.assertRegex(second,r'^[0-9a-f]{32}$');self.assertNotEqual(first,second)
        self.store.finish_download_call(task_id,first);self.assertTrue(self.store.download(task_id)['call_active']);self.store.finish_download_call(task_id,second);self.assertFalse(self.store.download(task_id)['call_active'])

    def test_startup_reconciles_lost_coordinator_call_without_releasing_node_locks(self):
        task_id=self.data.running();self.store.save_download_report(task_id,self.data.report(task_id,'paused'));self.store.reconcile_download_calls()
        self.assertFalse(self.store.download(task_id)['call_active']);self.assertEqual(self.store.get(task_id)['status'],'needs_attention');self.assertEqual(self.data.count('resource_locks'),2)

    def test_completed_background_run_clears_only_call_not_history(self):
        data=job_fixture.DownloadJobsTests();data.setUp();self.addCleanup(data.doCleanups);data.jobs.run(data.task_id,poll_interval=.01)
        self.assertFalse(data.store.download(data.task_id)['call_active']);self.assertEqual(data.store.get(data.task_id)['status'],'succeeded');self.assertEqual(data.fixture.count('download_assets'),1)

    def test_local_thread_start_failure_keeps_unconfirmed_intent_but_releases_call_ownership(self):
        data=job_fixture.DownloadJobsTests();data.setUp();self.addCleanup(data.doCleanups)
        with patch('controller.download_tasks.threading.Thread.start',side_effect=RuntimeError('合成启动失败')):data.jobs.run(data.task_id,poll_interval=.01)
        self.assertFalse(data.store.download(data.task_id)['call_active']);self.assertEqual(data.store.get(data.task_id)['status'],'needs_attention');self.assertEqual(data.fixture.count('resource_locks'),2)

    def test_finished_call_sql_failure_is_retried_without_repeating_download(self):
        data=job_fixture.DownloadJobsTests();data.setUp();self.addCleanup(data.doCleanups);data.on_run=lambda:(_ for _ in ()).throw(ValueError('合成回执丢失'))
        with data.store.connect(write=True) as db:db.execute("CREATE TRIGGER fail_call_finish BEFORE UPDATE OF call_active ON download_tasks WHEN NEW.call_active=0 BEGIN SELECT RAISE(ABORT,'synthetic finish failure'); END")
        try:data.jobs.run(data.task_id,poll_interval=.01)
        except sqlite3.Error:pass
        self.assertTrue(data.store.download(data.task_id)['call_active']);self.assertEqual(data.fixture.count('resource_locks'),2)
        with data.store.connect(write=True) as db:db.execute('DROP TRIGGER fail_call_finish')
        data.latest=data.fixture.report(data.task_id);data.jobs.reconcile(data.task_id)
        self.assertFalse(data.store.download(data.task_id)['call_active']);self.assertEqual(data.store.get(data.task_id)['status'],'succeeded');self.assertEqual([r['method'] for r in data.calls].count('download.run'),1)
