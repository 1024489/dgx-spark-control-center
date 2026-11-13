"""续传申请复用原下载实体、锁和节点动作，单独审计申请并拒绝旧确认。"""
import copy
import threading
import unittest
from controller.download_tasks import Downloads
import test_download_tasks as fixture

NEW_BOOT='aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'


class DownloadResumeTests(unittest.TestCase):
    def setUp(self):
        self.data=fixture.DownloadTaskTests();self.data.setUp();self.addCleanup(self.data.doCleanups);self.store=self.data.store;self.actor=self.data.actor;self.authority=self.data.authority;self.calls=[];self.node_report=None
        owner=self
        class Transport:
            def catalog(self,node,write=False):return copy.deepcopy(owner.data.catalog)
            def exchange(self,node,request,spec,**kwargs):
                owner.calls.append(copy.deepcopy(request));return dict(ok=True,result=copy.deepcopy(owner.node_report))
        self.jobs=Downloads(self.store,Transport(),self.authority)

    def paused(self,dispatched=True):
        task=self.data.submit();self.task_id=task['id']
        if dispatched:
            self.store.claim_download(self.task_id,self.authority);record=self.store.begin_download(self.task_id,self.authority);self.node_report=self.data.report(self.task_id,'paused');self.store.save_download_report(self.task_id,self.node_report);self.store.finish_download_call(self.task_id,record['call_id'])
        else:self.store.signal_download(self.task_id,'pause',self.authority)
        return self.task_id

    def preview(self):return self.jobs.resume_preview(self.actor,self.task_id)
    def payload(self,plan):return {key:plan[key] for key in ('task_id','checked_at','plan_sha256')}
    def submit(self,plan,key='resume'):
        return self.store.perform_resume(self.actor,key,self.payload(plan),plan,self.authority)

    def test_preview_binds_current_boot_report_and_original_request(self):
        self.paused();original=self.store.download(self.task_id);self.data.catalog['expected_boot']=NEW_BOOT;plan=self.preview()
        self.assertEqual(plan['expected_boot'],NEW_BOOT);self.assertEqual(plan['report_revision'],self.node_report['report_revision']);self.assertEqual(plan['request_sha256'],original['spec']['request_sha256']);self.assertEqual(plan['method'],'download.resume');self.assertEqual(plan['committed_bytes'],4)
        self.assertEqual([request['method'] for request in self.calls],['download.status']);self.assertEqual(self.store.get(self.task_id)['status'],'paused')

    def test_resume_requeues_same_download_and_keeps_original_node_locks(self):
        self.paused();original=self.store.get(self.task_id);before=self.store.download(self.task_id);self.data.catalog['expected_boot']=NEW_BOOT;plan=self.preview();control=self.submit(plan);after=self.store.download(self.task_id)
        self.assertEqual(control['action'],'resume_download');self.assertEqual(control['status'],'succeeded');self.assertEqual(self.store.get(self.task_id)['status'],'queued');self.assertEqual(self.store.get(self.task_id)['payload'],original['payload'])
        self.assertEqual(after['spec']['request'],before['spec']['request']);self.assertEqual(after['spec']['request_sha256'],before['spec']['request_sha256']);self.assertEqual(after['spec']['expected_boot'],NEW_BOOT);self.assertEqual(after['spec']['resume_report_revision'],3);self.assertEqual(self.data.count('resource_locks'),2)
        self.store.claim_download(self.task_id,self.authority);active=self.store.begin_download(self.task_id,self.authority);self.assertTrue(active['call_active']);self.assertNotEqual(active['call_id'],before['call_id'])
        intent=self.store.checkpoints(control['id'])['download-node-intent'];self.assertEqual(intent['method'],'download.resume');self.assertEqual(intent['expected_report_revision'],3)

    def test_replay_accepted_resume_does_not_requeue_again_or_require_fresh_preview(self):
        self.paused();plan=self.preview();first=self.submit(plan);events=self.store.events(self.task_id);self.data.now=2000.;self.data.state['downloads']=False
        self.assertEqual(self.submit(plan),first);self.assertEqual(self.store.events(self.task_id),events);self.assertEqual(self.data.count('tasks'),2)

    def test_resume_withdrawal_blocks_late_acceptance(self):
        self.paused();plan=self.preview();payload=self.payload(plan);self.assertTrue(self.store.withdraw(self.actor,'resume','resume_download',payload)['withdrawn'])
        with self.assertRaises(ValueError):self.submit(plan)
        self.assertEqual(self.store.get(self.task_id)['status'],'paused');self.assertEqual(self.data.count('tasks'),1);self.assertEqual(self.data.count('resource_locks'),2)

    def test_resume_uses_shared_idempotency_namespace(self):
        self.paused();plan=self.preview();self.store.submit(self.actor,'resume','inspect',{})
        with self.assertRaises(ValueError):self.submit(plan)
        self.assertEqual(self.store.get(self.task_id)['status'],'paused')

    def test_live_coordinator_call_blocks_preview_and_acceptance(self):
        self.paused();plan=self.preview();call_id=self.store.claim_reconcile_call(self.task_id);self.assertIsNotNone(call_id);count=len(self.calls)
        with self.assertRaises(ValueError):self.preview()
        self.assertEqual(len(self.calls),count)
        with self.assertRaises(ValueError):self.submit(plan)
        self.assertEqual(self.store.get(self.task_id)['status'],'paused');self.store.finish_download_call(self.task_id,call_id)

    def test_new_pause_after_preview_invalidates_old_confirmation(self):
        self.paused();plan=self.preview();self.store.signal_download(self.task_id,'pause',self.authority)
        with self.assertRaises(ValueError):self.submit(plan)
        self.assertEqual(self.store.download(self.task_id)['command'],'pause')

    def test_cancel_is_not_revived_by_resume(self):
        self.paused();plan=self.preview();self.store.signal_download(self.task_id,'cancel',self.authority)
        with self.assertRaises(ValueError):self.submit(plan)
        with self.assertRaises(ValueError):self.preview()
        self.assertEqual(self.store.download(self.task_id)['command'],'cancel')

    def test_current_authority_and_expiry_rechecked_on_acceptance(self):
        self.paused();plan=self.preview()
        for changes in (dict(role='operator'),dict(read_only=True),dict(downloads=False),dict(generation='other')):
            original=copy.deepcopy(self.data.state);self.data.state.update(changes)
            with self.subTest(changes=changes),self.assertRaises(ValueError):self.submit(plan)
            self.data.state=original
        self.data.now=1121.
        with self.assertRaises(ValueError):self.submit(plan)
        self.assertEqual(self.data.count('tasks'),1)

    def test_sources_root_policy_or_transport_cannot_change_during_resume_preview(self):
        self.paused()
        for field,value in [('component_digest','f'*64),('policy_sha256','f'*64),('transport_pin','f'*64),('reserve_bytes',2*1024**3),('allowed_hosts',['other.example.org'])]:
            original=copy.deepcopy(self.data.catalog);self.data.catalog[field]=value
            with self.subTest(field=field),self.assertRaises(ValueError):self.preview()
            self.data.catalog=original

    def test_pause_before_any_node_intent_resumes_as_first_run_with_same_task(self):
        self.paused(False);plan=self.preview();self.assertEqual(plan['method'],'download.run');self.assertIsNone(plan['report_revision']);self.assertEqual(self.calls,[]);self.submit(plan)
        self.store.claim_download(self.task_id,self.authority);record=self.store.begin_download(self.task_id,self.authority);self.assertTrue(record['dispatched']);self.assertEqual(record['resume']['plan']['method'],'download.run');self.assertEqual(self.data.count('resource_locks'),2)

    def test_expired_requeued_resume_keeps_existing_node_locks_and_does_not_run(self):
        self.paused();plan=self.preview();self.submit(plan);self.data.now=1121.;before=len(self.calls);self.jobs.run(self.task_id,poll_interval=.01)
        self.assertEqual(self.store.get(self.task_id)['status'],'needs_attention');self.assertEqual(self.data.count('resource_locks'),2);self.assertEqual(len(self.calls),before)

    def test_late_old_progress_cannot_overwrite_resume_queue(self):
        self.paused();old=copy.deepcopy(self.node_report);plan=self.preview();self.submit(plan);self.store.save_download_report(self.task_id,old)
        self.assertEqual(self.store.get(self.task_id)['status'],'queued');self.assertEqual(self.data.count('resource_locks'),2)

    def test_pause_after_resume_queued_is_delivered_without_starting_new_attempt(self):
        self.paused();self.submit(self.preview());self.store.signal_download(self.task_id,'pause',self.authority)
        self.assertEqual(self.store.get(self.task_id)['status'],'needs_attention');self.assertIn(self.task_id,self.store.pending_downloads());self.assertEqual(self.store.queued_downloads(),[])
        with self.assertRaises(ValueError):self.preview()
        self.jobs.run(self.task_id);self.assertEqual([r['method'] for r in self.calls],['download.status'])

    def test_paused_report_with_unacknowledged_pause_remains_pending_for_node_fence(self):
        self.paused();self.store.signal_download(self.task_id,'pause',self.authority);self.store.save_download_report(self.task_id,self.node_report)
        self.assertEqual(self.store.get(self.task_id)['status'],'paused');self.assertIn(self.task_id,self.store.pending_downloads())
        self.store.ack_download_signal(self.task_id,self.store.download(self.task_id)['command_id']);self.assertNotIn(self.task_id,self.store.pending_downloads())

    def test_pause_after_claim_before_node_intent_reuses_exact_original_locks(self):
        task=self.data.submit();self.task_id=task['id'];self.store.claim_download(self.task_id,self.authority);self.store.signal_download(self.task_id,'pause',self.authority)
        plan=self.preview();self.assertEqual(plan['method'],'download.run');self.submit(plan);self.store.claim_download(self.task_id,self.authority);record=self.store.begin_download(self.task_id,self.authority)
        self.assertTrue(record['dispatched']);self.assertEqual(self.data.count('resource_locks'),2);self.assertEqual(self.calls,[])

    def test_incomplete_original_locks_cannot_be_repaired_by_resume(self):
        task=self.data.submit();self.task_id=task['id'];self.store.claim_download(self.task_id,self.authority);self.store.signal_download(self.task_id,'pause',self.authority)
        with self.store.connect(write=True) as db:db.execute("DELETE FROM resource_locks WHERE task_id=? AND resource='node:worker'",(self.task_id,))
        with self.assertRaises(ValueError):self.preview()
        self.assertEqual(self.data.count('resource_locks'),1);self.assertEqual(self.data.count('tasks'),1)

    def late_pause_reply(self,start_new_call):
        self.paused();self.store.signal_download(self.task_id,'pause',self.authority);old_call=self.store.claim_reconcile_call(self.task_id);entered=threading.Event();release=threading.Event();original=self.jobs.transport.exchange
        def exchange(node,request,spec,**kwargs):
            if request['method']=='download.signal':
                entered.set();release.wait(3)
                if not start_new_call:raise ValueError('合成旧暂停调用失败')
            return original(node,request,spec,**kwargs)
        self.jobs.transport.exchange=exchange;thread=threading.Thread(target=lambda:self.jobs.reconcile(self.task_id));thread.start()
        try:
            self.assertTrue(entered.wait(2));self.store.ack_download_signal(self.task_id,self.store.download(self.task_id)['command_id']);self.store.finish_download_call(self.task_id,old_call);self.submit(self.preview())
            if start_new_call:self.store.claim_download(self.task_id,self.authority);self.store.begin_download(self.task_id,self.authority)
        finally:release.set();thread.join(4)
        self.assertFalse(thread.is_alive());self.assertEqual(self.store.get(self.task_id)['status'],'running' if start_new_call else 'queued')

    def test_old_parallel_pause_failure_cannot_overwrite_new_resume_queue(self):self.late_pause_reply(False)

    def test_old_parallel_pause_report_cannot_overwrite_new_resume_call(self):self.late_pause_reply(True)

    def revoked_resume_actor(self,at_verify):
        self.paused();resumer='uid:502';state=copy.deepcopy(self.data.state)
        def authority(actor):return copy.deepcopy(self.data.state if actor==self.actor else state if actor==resumer else {})
        self.jobs.authority=authority;plan=self.jobs.resume_preview(resumer,self.task_id);self.store.perform_resume(resumer,'resume',self.payload(plan),plan,authority)
        def exchange(node,request,spec,**kwargs):
            self.calls.append(request)
            if request['method']=='download.resume':
                if not at_verify:state['role']='operator'
                return dict(ok=True,result=self.data.report(self.task_id))
            if request['method']=='download.verify':state['role']='operator';return dict(ok=True,result=self.data.verification(self.task_id))
            return dict(ok=True,result=self.node_report)
        self.jobs.transport.exchange=exchange;self.jobs.run(self.task_id,poll_interval=.01)
        self.assertEqual(self.data.count('download_assets'),0);self.assertEqual(self.data.count('resource_locks'),2);self.assertEqual(self.store.get(self.task_id)['status'],'needs_attention')
        if not at_verify:self.assertNotIn('download.verify',[request['method'] for request in self.calls])

    def test_resume_actor_revoked_before_verify_cannot_publish_asset(self):self.revoked_resume_actor(False)

    def test_resume_actor_revoked_at_asset_commit_cannot_publish_asset(self):self.revoked_resume_actor(True)
