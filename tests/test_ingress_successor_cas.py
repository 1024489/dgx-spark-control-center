"""继任首命令与当前槽位切换必须同事务，禁止绕过原屏障。"""
import copy
import sqlite3
import unittest
import test_ingress_successor_store as fixture


class SuccessorCASTests(unittest.TestCase):
    def setUp(self):
        self.f=fixture.SuccessorStoreTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.f.f.f.f.m.boot='22222222-2222-4222-8222-222222222222';self.spec=self.f.f.f.f.spec()
        self.store=self.f.store;self.authority=self.f.f.f.authority
        self.plan=self.store.create_successor_preview('admin',self.spec,self.f.fence,self.authority)
        payload={k:self.plan[k] for k in ('preview_id','plan_sha256','control_generation')}
        self.task=self.store.submit_successor('admin','successor-cas',payload,self.f.fence,self.authority)
        self.old=self.f.identity

    def current(self):return self.store.origin(self.spec['node_id'],self.spec['generation'])
    def claim(self):return self.store.claim_successor(self.task['id'],self.authority)
    def issue(self,fence=None):return self.store.new_successor_command(self.task['id'],self.f.fence if fence is None else fence,self.authority)

    def test_first_command_and_slot_commit_together_under_original_fence(self):
        self.claim();self.assertEqual(self.current()['migration_id'],self.old)
        command=self.issue();self.assertEqual(self.current()['migration_id'],self.task['id'])
        self.assertEqual(command['predecessor'],self.plan['predecessor']);self.assertEqual(command['command_revision'],self.plan['command_revision']+1)
        self.assertEqual(self.store.command(self.task['id'],command['command_revision']),command)
        self.store.admit_successor(self.task['id'],command,self.authority)
        with self.assertRaises(ValueError):self.issue()

    def test_stale_fence_and_revoked_authority_do_not_switch_or_allocate(self):
        self.claim();bad=copy.deepcopy(self.f.fence);bad['predecessor']['ledger_sha256']='f'*64
        with self.assertRaises(ValueError):self.issue(bad)
        self.f.f.f.permissions['ingress_migration']=False
        with self.assertRaises(ValueError):self.issue()
        self.assertEqual(self.current()['migration_id'],self.old)
        with self.store.connect() as db:self.assertIsNone(db.execute('SELECT 1 FROM ingress_commands WHERE task_id=?',(self.task['id'],)).fetchone())

    def test_insert_failure_rolls_back_slot_and_revision(self):
        self.claim()
        with self.store.connect(write=True) as db:db.execute("CREATE TRIGGER fixture_command_failure BEFORE INSERT ON ingress_commands BEGIN SELECT RAISE(ABORT,'fixture'); END")
        with self.assertRaises(sqlite3.IntegrityError):self.issue()
        self.assertEqual(self.current()['migration_id'],self.old)
        with self.store.connect() as db:self.assertEqual(db.execute('SELECT last_revision FROM ingress_origins WHERE migration_id=?',(self.task['id'],)).fetchone()[0],self.plan['command_revision'])

    def test_cancel_before_first_intent_keeps_old_slot_and_releases_locks(self):
        self.claim();self.store.request_cancel(self.task['id'],'admin',self.authority)
        with self.assertRaises(ValueError):self.issue()
        self.assertEqual(self.current()['migration_id'],self.old)
        with self.store.connect() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM resource_locks WHERE task_id=?',(self.task['id'],)).fetchone()[0],0)

    def test_persisted_command_reaches_real_node_with_exact_predecessor(self):
        self.claim();command=self.issue();wire=self.f.f.f.f
        result=wire.transport.exchange('prepare',self.spec,self.task['id'],current_boot=command['expected_boot'],command_revision=command['command_revision'],command_key=command['command_key'],predecessor=command['predecessor'],admit=lambda:self.store.admit_successor(self.task['id'],command,self.authority))
        self.assertEqual(result['command'],command);self.store.observe(self.task['id'],result,self.authority)
        old=wire.transport.exchange('find',self.f.spec,self.old)
        self.assertFalse(old['found']);self.assertEqual(old['command'],self.f.fence['command'])
        self.assertEqual(self.current()['migration_id'],self.task['id'])

    def test_cancel_after_persisted_intent_blocks_admission_and_retains_locks(self):
        self.claim();command=self.issue();self.store.request_cancel(self.task['id'],'admin',self.authority)
        with self.assertRaises(ValueError):self.store.admit_successor(self.task['id'],command,self.authority)
        self.assertEqual(self.store.get(self.task['id'])['status'],'needs_attention');self.assertEqual(self.current()['migration_id'],self.task['id'])
        with self.store.connect() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM resource_locks WHERE task_id=?',(self.task['id'],)).fetchone()[0],2)

    def test_confirmed_prepare_can_apply_and_complete_same_successor_task(self):
        self.claim();prepare=self.issue();wire=self.f.f.f.f
        with self.assertRaises(ValueError):self.store.new_successor_apply(self.task['id'],self.authority)
        observed=wire.transport.exchange('prepare',self.spec,self.task['id'],current_boot=prepare['expected_boot'],command_revision=prepare['command_revision'],command_key=prepare['command_key'],predecessor=prepare['predecessor'],admit=lambda:self.store.admit_successor(self.task['id'],prepare,self.authority))
        self.store.observe(self.task['id'],observed,self.authority);command=self.store.new_successor_apply(self.task['id'],self.authority)
        self.assertEqual(command['operation'],'apply');self.assertEqual(command['plan_sha256'],observed['status']['plan_sha256']);self.assertEqual(command['command_revision'],prepare['command_revision']+1)
        result=wire.transport.exchange('apply',self.spec,self.task['id'],plan_sha256=command['plan_sha256'],current_boot=command['expected_boot'],command_revision=command['command_revision'],command_key=command['command_key'],admit=lambda:self.store.admit_successor(self.task['id'],command,self.authority))
        self.store.finish(self.task['id'],result,self.authority)
        self.assertEqual(self.store.get(self.task['id'])['status'],'succeeded');self.assertEqual(self.current()['migration_id'],self.task['id'])
        with self.store.connect() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM resource_locks WHERE task_id=?',(self.task['id'],)).fetchone()[0],0)

    def test_cancel_after_prepare_forbids_apply_and_keeps_original_locks(self):
        self.claim();prepare=self.issue();wire=self.f.f.f.f
        observed=wire.transport.exchange('prepare',self.spec,self.task['id'],current_boot=prepare['expected_boot'],command_revision=prepare['command_revision'],command_key=prepare['command_key'],predecessor=prepare['predecessor'],admit=lambda:self.store.admit_successor(self.task['id'],prepare,self.authority))
        self.store.observe(self.task['id'],observed,self.authority);self.store.request_cancel(self.task['id'],'admin',self.authority)
        with self.assertRaises(ValueError):self.store.new_successor_apply(self.task['id'],self.authority)
        self.assertEqual(self.store.get(self.task['id'])['status'],'needs_attention')
        with self.store.connect() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM resource_locks WHERE task_id=?',(self.task['id'],)).fetchone()[0],2)

    def test_lost_apply_reply_is_only_queried_after_gate_closure(self):
        import json,subprocess
        self.claim();prepare=self.issue();wire=self.f.f.f.f
        observed=wire.transport.exchange('prepare',self.spec,self.task['id'],current_boot=prepare['expected_boot'],command_revision=prepare['command_revision'],command_key=prepare['command_key'],predecessor=prepare['predecessor'],admit=lambda:self.store.admit_successor(self.task['id'],prepare,self.authority))
        self.store.observe(self.task['id'],observed,self.authority);command=self.store.new_successor_apply(self.task['id'],self.authority);original=wire.transport.runner
        def lose(args,**kwargs):
            response=original(args,**kwargs)
            if json.loads(kwargs['input'])['method']=='ingress.migration.apply':raise subprocess.TimeoutExpired(args,kwargs['timeout'])
            return response
        wire.transport.runner=lose
        with self.assertRaises(subprocess.TimeoutExpired):wire.transport.exchange('apply',self.spec,self.task['id'],plan_sha256=command['plan_sha256'],current_boot=command['expected_boot'],command_revision=command['command_revision'],command_key=command['command_key'],admit=lambda:self.store.admit_successor(self.task['id'],command,self.authority))
        self.store.attention(self.task['id']);wire.transport.runner=original;wire.control['ingress_migration']=False;wire.write('control.json',wire.control);self.f.f.f.permissions['ingress_migration']=False
        before=len([r for r in wire.remote_calls if r['method']=='ingress.migration.apply'])
        result=wire.transport.exchange('find',self.spec,self.task['id'],predecessor=self.plan['predecessor']);self.store.finish(self.task['id'],result,self.authority)
        self.assertEqual(self.store.get(self.task['id'])['status'],'succeeded')
        self.assertEqual(len([r for r in wire.remote_calls if r['method']=='ingress.migration.apply']),before)

    def test_lost_prepare_reply_does_not_authorize_apply(self):
        import subprocess
        self.claim();prepare=self.issue();wire=self.f.f.f.f;original=wire.transport.runner
        def lose(args,**kwargs):original(args,**kwargs);raise subprocess.TimeoutExpired(args,kwargs['timeout'])
        wire.transport.runner=lose
        with self.assertRaises(subprocess.TimeoutExpired):wire.transport.exchange('prepare',self.spec,self.task['id'],current_boot=prepare['expected_boot'],command_revision=prepare['command_revision'],command_key=prepare['command_key'],predecessor=prepare['predecessor'],admit=lambda:self.store.admit_successor(self.task['id'],prepare,self.authority))
        self.store.attention(self.task['id']);wire.transport.runner=original
        observed=wire.transport.exchange('find',self.spec,self.task['id'],predecessor=self.plan['predecessor']);self.store.observe(self.task['id'],observed,self.authority)
        with self.assertRaises(ValueError):self.store.new_successor_apply(self.task['id'],self.authority)
        self.assertEqual(self.store.get(self.task['id'])['status'],'needs_attention')


if __name__=='__main__':unittest.main()
