"""明确恢复请求的持久身份、原锁、排序屏障及独立撤销；设备是夹具。"""
import copy
import unittest

import test_ingress_tasks as fixture


class IngressRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.f=fixture.IngressTaskTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        from controller.ingress_tasks import IngressRecoveryStore
        self.store=IngressRecoveryStore(self.f.store.path,clock=lambda:self.f.now[0]);self.f.store=self.store
        self.f.start();self.f.send('prepare');self.store.attention(self.f.task['id'])
    def preview(self,direction='apply',actor='admin'):
        value=self.f.f.transport.exchange('find',self.f.spec,self.f.plan['migration_id'])
        return self.store.create_recovery_preview(actor,self.f.task['id'],direction,value,self.f.authority,current_boot=value['status']['current_boot'] if value['found'] else self.f.plan['current_boot'])
    def submit(self,plan=None,key='recovery',actor='admin'):
        plan=plan or self.preview();payload={k:plan[k] for k in ('preview_id','plan_sha256','control_generation')}
        return self.store.submit_recovery(actor,key,payload,self.f.authority)
    def start(self,plan=None,key='recovery',actor='admin'):
        self.plan=plan or self.preview(actor=actor);self.request=self.submit(self.plan,key,actor);self.store.claim_recovery(self.request['id'],self.f.authority);return self.request
    def send(self,operation):
        command=self.store.new_recovery_command(self.request['id'],operation,self.f.authority)
        args=dict(current_boot=command['expected_boot'],command_revision=command['command_revision'],command_key=command['command_key'],admit=lambda:self.store.admit_recovery(self.request['id'],command,self.f.authority))
        if operation!='prepare':args['plan_sha256']=command['plan_sha256']
        value=self.f.f.transport.exchange(operation,self.f.spec,self.f.plan['migration_id'],**args);self.store.observe_recovery(self.request['id'],value,self.f.authority);return value
    def test_preview_persists_exact_original_and_current_confirmation_without_node_write(self):
        before=len(self.f.f.remote_calls);plan=self.preview();self.assertEqual(len(self.f.f.remote_calls),before+1)
        reopened=type(self.store)(self.store.path,clock=lambda:self.f.now[0]);self.assertEqual(reopened.get_recovery_preview('admin',plan['preview_id']),plan)
        self.assertEqual(plan['parent_task_id'],self.f.task['id']);self.assertEqual(plan['command_revision'],1);self.assertEqual(len(self.f.locks()),2)
        with self.assertRaises(ValueError):reopened.get_recovery_preview('other',plan['preview_id'])
    def test_submit_is_idempotent_after_closure_and_reuses_original_parent_locks(self):
        plan=self.preview();request=self.submit(plan);self.f.now[0]+=200;self.f.permissions.update(ingress_migration=False,execution_ready=False)
        self.assertEqual(self.submit(plan),request);self.assertEqual(len(self.f.locks()),2)
        self.assertTrue(all(v['task_id']==self.f.task['id'] for v in self.f.locks()))
        with self.assertRaises(ValueError):self.submit(plan,key='late')
    def test_recovery_uses_shared_submission_key_namespace(self):
        plan=self.preview();request=self.submit(plan)
        self.assertEqual(self.store.find('admin','recovery'),request)
        with self.assertRaises(ValueError):self.store.submit('admin','recovery','inspect',{})
        with self.assertRaises(ValueError):self.store.submit_recovery('admin',self.f.task['idem_key'],{k:plan[k] for k in ('preview_id','plan_sha256','control_generation')},self.f.authority)
    def test_only_one_queued_or_running_request_is_accepted_per_parent(self):
        first=self.preview();second=self.preview();self.submit(first)
        with self.assertRaises(ValueError):self.submit(second,key='second')
        self.assertEqual(len(self.f.locks()),2)
    def test_cancel_before_dispatch_releases_no_parent_lock_and_never_sends(self):
        request=self.submit();before=len(self.f.f.remote_calls);self.store.cancel_recovery(request['id'],'admin',self.f.authority)
        self.assertEqual(self.store.get(request['id'])['status'],'cancelled');self.assertEqual(len(self.f.locks()),2);self.assertEqual(len(self.f.f.remote_calls),before)
        with self.assertRaises(ValueError):self.store.claim_recovery(request['id'],self.f.authority)
    def test_withdraw_before_submit_persists_tombstone_for_original_key(self):
        plan=self.preview();payload={k:plan[k] for k in ('preview_id','plan_sha256','control_generation')}
        self.assertTrue(self.store.withdraw_recovery('admin','recovery',payload,self.f.authority)['withdrawn'])
        with self.assertRaises(ValueError):self.submit(plan)
        self.assertEqual(len(self.f.locks()),2)
    def test_apply_confirmation_finishes_parent_and_request_atomically(self):
        self.start();value=self.send('apply');self.assertEqual(value['command']['command_revision'],2)
        self.store.finish_recovery(self.request['id'],value,self.f.authority)
        self.assertEqual(self.store.get(self.f.task['id'])['status'],'succeeded');self.assertEqual(self.store.get(self.request['id'])['status'],'succeeded');self.assertEqual(self.f.locks(),[])
        self.assertEqual(self.store.checkpoints(self.f.task['id'])['ingress-result']['recovery_request_id'],self.request['id'])
    def test_cancelled_primary_can_be_explicitly_rolled_back_without_erasing_cancel(self):
        self.store.request_cancel(self.f.task['id'],'admin',self.f.authority);self.start(self.preview('rollback'));value=self.send('rollback')
        self.store.finish_recovery(self.request['id'],value,self.f.authority);self.assertEqual(self.store.get(self.f.task['id'])['status'],'rolled_back');self.assertEqual(self.f.locks(),[])
        with self.store.connect() as db:self.assertIsNotNone(db.execute('SELECT 1 FROM cancel_requests WHERE task_id=?',(self.f.task['id'],)).fetchone())
    def test_only_actual_complete_group_can_finish_and_wrong_old_command_keeps_locks(self):
        self.start();old=self.f.f.transport.exchange('find',self.f.spec,self.f.plan['migration_id'])
        with self.assertRaises(ValueError):self.store.finish_recovery(self.request['id'],old,self.f.authority)
        self.send('apply');wrong=copy.deepcopy(old);wrong['status']['phase']='installed_closed';wrong['status']['installed']=True
        with self.assertRaises(ValueError):self.store.finish_recovery(self.request['id'],wrong,self.f.authority)
        self.assertEqual(len(self.f.locks()),2)
    def test_lost_reply_can_finish_by_readonly_observation_with_write_gate_closed(self):
        self.start();value=self.send('apply');self.store.reconcile_interrupted();self.f.permissions.update(ingress_migration=False,execution_ready=False)
        self.store.finish_recovery(self.request['id'],value,self.f.authority)
        self.assertEqual(self.store.get(self.f.task['id'])['status'],'succeeded');self.assertEqual(self.f.locks(),[])
    def test_interrupted_request_cannot_reclaim_or_allocate_without_new_confirmation(self):
        self.start();self.send('apply');self.store.reconcile_interrupted()
        with self.assertRaises(ValueError):self.store.claim_recovery(self.request['id'],self.f.authority)
        with self.assertRaises(ValueError):self.store.new_recovery_command(self.request['id'],'rollback',self.f.authority)
        self.assertEqual(len(self.f.locks()),2)
    def test_new_request_supersedes_old_unknown_and_old_admission_cannot_send(self):
        self.start();command=self.store.new_recovery_command(self.request['id'],'apply',self.f.authority);old=self.request
        self.store.reconcile_interrupted();new=self.start(self.preview('rollback'),key='new')
        with self.assertRaises(ValueError):self.store.admit_recovery(old['id'],command,self.f.authority)
        value=self.send('rollback');self.assertEqual(value['command']['command_revision'],3);self.store.finish_recovery(new['id'],value,self.f.authority)
        self.assertEqual(self.store.get(old['id'])['status'],'needs_attention');self.assertEqual(self.f.locks(),[])
    def test_primary_admission_and_completion_stay_fenced_once_recovery_accepted(self):
        self.start();self.send('apply');value=self.f.f.transport.exchange('find',self.f.spec,self.f.plan['migration_id'])
        with self.assertRaises(ValueError):self.store.new_command(self.f.task['id'],'apply',self.plan['current_boot'],self.f.authority)
        with self.assertRaises(ValueError):self.store.finish(self.f.task['id'],value,self.f.authority)
        self.assertEqual(len(self.f.locks()),2)
    def test_current_role_expiry_and_generation_rechecked_at_command_admission(self):
        self.start();command=self.store.new_recovery_command(self.request['id'],'apply',self.f.authority);saved=dict(self.f.permissions)
        for change in (dict(role='viewer'),dict(read_only=True),dict(ingress_migration=False),dict(execution_ready=False),dict(generation='other')):
            self.f.permissions=dict(saved,**change)
            with self.subTest(change=change),self.assertRaises(ValueError):self.store.admit_recovery(self.request['id'],command,self.f.authority)
        self.f.permissions=saved;self.f.now[0]=self.plan['expires_at']+1
        with self.assertRaises(ValueError):self.store.admit_recovery(self.request['id'],command,self.f.authority)
    def test_preview_observation_cannot_become_fresh_after_slow_authority(self):
        value=self.f.f.transport.exchange('find',self.f.spec,self.f.plan['migration_id'])
        def slow(actor):self.f.now[0]+=40;return self.f.authority(actor)
        with self.assertRaises(ValueError):self.store.create_recovery_preview('admin',self.f.task['id'],'apply',value,slow,current_boot=self.f.plan['current_boot'])
    def test_cancel_after_intent_retains_unknown_and_requires_new_request(self):
        self.start();command=self.store.new_recovery_command(self.request['id'],'apply',self.f.authority);self.store.cancel_recovery(self.request['id'],'admin',self.f.authority)
        with self.assertRaises(ValueError):self.store.admit_recovery(self.request['id'],command,self.f.authority)
        self.assertEqual(self.store.get(self.request['id'])['status'],'needs_attention');self.assertEqual(len(self.f.locks()),2)
    def test_current_other_admin_may_recover_but_preview_actor_cannot_change(self):
        plan=self.preview(actor='other-admin')
        with self.assertRaises(ValueError):self.submit(plan,actor='admin')
        self.start(plan,actor='other-admin');value=self.send('apply');self.store.finish_recovery(self.request['id'],value,self.f.authority)
        self.assertEqual(self.store.get(self.f.task['id'])['status'],'succeeded')
