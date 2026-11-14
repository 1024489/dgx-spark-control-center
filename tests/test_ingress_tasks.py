"""迁移持久预览、原记录、资源锁与发出前命令意图；设备为夹具。"""
import copy
import sqlite3
import threading
import time
import unittest
from unittest.mock import patch

from core.database import canonical
import test_ingress_transport as wire


class IngressTaskTests(unittest.TestCase):
    def setUp(self):
        self.f=wire.IngressTransportTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.spec=self.f.spec();self.now=[time.time()];self.permissions=dict(role='admin',read_only=False,ingress_migration=True,execution_ready=True,generation=self.spec['generation'])
        from controller.ingress_tasks import IngressStore
        self.cls=IngressStore;self.store=self.cls(self.f.root/'ingress-tests.sqlite',clock=lambda:self.now[0])
    def authority(self,actor):return dict(self.permissions)
    def preview(self,**extra):return self.store.create_preview('admin',self.spec,self.authority,**extra)
    def payload(self,plan):return {k:plan[k] for k in ('preview_id','plan_sha256','control_generation')}
    def submit(self,plan=None,key='migration'):return self.store.submit_migration('admin',key,self.payload(plan or self.preview()),self.authority)
    def locks(self):
        with self.store.connect() as db:return [dict(v) for v in db.execute('SELECT * FROM resource_locks')]
    def start(self):
        self.plan=self.preview();self.task=self.submit(self.plan);self.store.claim_migration(self.task['id'],self.authority);return self.task
    def send(self,operation):
        command=self.store.new_command(self.task['id'],operation,self.plan['current_boot'],self.authority)
        args=dict(current_boot=command['expected_boot'],command_revision=command['command_revision'],command_key=command['command_key'],admit=lambda:self.store.admit(self.task['id'],command,self.authority))
        if operation!='prepare':args['plan_sha256']=command['plan_sha256']
        value=self.f.transport.exchange(operation,self.spec,self.plan['migration_id'],**args);self.store.observe(self.task['id'],value,self.authority);return value
    def complete(self):
        self.start();self.send('prepare');value=self.send('apply');self.store.finish(self.task['id'],value,self.authority);return value
    def test_preview_is_persistent_actor_bound_and_has_no_task_or_node_effect(self):
        plan=self.preview();reopened=self.cls(self.store.path,clock=lambda:self.now[0]);self.assertEqual(reopened.get_preview('admin',plan['preview_id']),plan)
        with self.assertRaises(ValueError):reopened.get_preview('other',plan['preview_id'])
        with self.store.connect() as db:self.assertEqual(db.execute('SELECT count(*) FROM tasks').fetchone()[0],0)
        self.assertEqual(self.locks(),[]);self.assertFalse(self.f.m.plan_path.exists())
    def test_original_submit_is_idempotent_after_expiry_and_gate_closure(self):
        plan=self.preview();task=self.submit(plan);self.now[0]+=500;self.permissions.update(ingress_migration=False,execution_ready=False)
        self.assertEqual(self.submit(plan),task)
        with self.assertRaises(ValueError):self.submit(plan,'other-key')
        self.assertFalse(self.f.m.plan_path.exists())
    def test_new_submission_requires_current_authority_generation_and_fresh_confirmation(self):
        plan=self.preview();original=dict(self.permissions)
        for change in [dict(role='viewer'),dict(read_only=True),dict(ingress_migration=False),dict(execution_ready=False),dict(generation='other')]:
            self.permissions=dict(original,**change)
            with self.subTest(change=change),self.assertRaises(ValueError):self.submit(plan)
        self.permissions=original;self.now[0]=plan['expires_at']+1
        with self.assertRaises(ValueError):self.submit(plan)
        with self.store.connect() as db:self.assertEqual(db.execute('SELECT count(*) FROM tasks').fetchone()[0],0)
    def test_wrong_confirmation_or_other_actor_never_consumes_preview(self):
        plan=self.preview()
        for change in [dict(plan_sha256='f'*64),dict(control_generation='other')]:
            with self.assertRaises(ValueError):self.store.submit_migration('admin','key',dict(self.payload(plan),**change),self.authority)
        with self.assertRaises(ValueError):self.store.submit_migration('other','key',self.payload(plan),self.authority)
        self.assertEqual(self.submit(plan)['status'],'queued')
    def test_withdrawn_original_key_cannot_be_accepted_late(self):
        plan=self.preview();value=self.store.withdraw_migration('admin','migration',self.payload(plan),self.authority);self.assertTrue(value['withdrawn'])
        with self.assertRaises(ValueError):self.submit(plan)
        self.assertEqual(self.locks(),[])
    def test_claim_takes_all_impact_locks_atomically_and_conflicts_leave_it_queued(self):
        plan=self.preview();task=self.submit(plan);other=self.store.submit('other','blocking','inspect',{});self.store.claim(other['id'],['node:head'])
        before=self.locks()
        with self.assertRaises(ValueError):self.store.claim_migration(task['id'],self.authority)
        self.assertEqual(self.locks(),before);self.assertEqual(self.store.get(task['id'])['status'],'queued')
        self.store.transition(other['id'],'failed','结束夹具占用');self.store.claim_migration(task['id'],self.authority)
        self.assertEqual({v['resource'] for v in self.locks()},set(plan['required_locks']))
    def test_command_identity_is_durable_before_node_and_each_step_only_allocates_once(self):
        self.start();command=self.store.new_command(self.task['id'],'prepare',self.plan['current_boot'],self.authority)
        self.assertFalse(self.f.m.plan_path.exists());self.assertEqual(command['command_revision'],1)
        with self.assertRaises(ValueError):self.store.new_command(self.task['id'],'prepare',self.plan['current_boot'],self.authority)
        reopened=self.cls(self.store.path,clock=lambda:self.now[0]);self.assertEqual(reopened.command(self.plan['migration_id'],1),command)
        with self.assertRaises(ValueError):reopened.new_command(self.task['id'],'apply',self.plan['current_boot'],self.authority)
    def test_only_known_node_commands_can_bind_a_node_plan_or_observation(self):
        self.start();command=self.store.new_command(self.task['id'],'prepare',self.plan['current_boot'],self.authority)
        value=self.f.transport.exchange('prepare',self.spec,self.plan['migration_id'],current_boot=self.plan['current_boot'],command_revision=command['command_revision'],command_key=command['command_key'])
        wrong=copy.deepcopy(value);wrong['command']['command_key']='f'*32
        with self.assertRaises(ValueError):self.store.observe(self.task['id'],wrong,self.authority)
        self.assertIsNone(self.store.origin(self.spec['node_id'],self.spec['generation'])['node_plan_sha256']);self.assertEqual(len(self.locks()),2)
        self.store.observe(self.task['id'],value,self.authority)
        self.assertEqual(self.store.origin(self.spec['node_id'],self.spec['generation'])['node_plan_sha256'],value['status']['plan_sha256'])
    def test_success_requires_actual_closed_group_and_releases_locks_without_business_claim(self):
        value=self.complete();self.assertEqual(self.store.get(self.task['id'])['status'],'succeeded');self.assertEqual(self.locks(),[])
        result=self.store.checkpoints(self.task['id'])['ingress-result'];self.assertEqual(result['observation'],value)
        for key in ('services_restored','business_verified','runtime_config_confirmed'):self.assertFalse(value['status'][key])
    def test_cancel_before_any_intent_is_terminal_but_after_intent_keeps_locks(self):
        self.start();self.store.request_cancel(self.task['id'],'admin',self.authority)
        self.assertEqual(self.store.get(self.task['id'])['status'],'cancelled');self.assertEqual(self.locks(),[])
        self.plan=self.preview(migration_id=self.plan['migration_id'],observed=None);self.task=self.submit(self.plan,key='second');self.store.claim_migration(self.task['id'],self.authority)
        command=self.store.new_command(self.task['id'],'prepare',self.plan['current_boot'],self.authority);self.store.request_cancel(self.task['id'],'admin',self.authority)
        self.assertEqual(self.store.get(self.task['id'])['status'],'needs_attention');self.assertEqual(len(self.locks()),2)
        with self.assertRaises(ValueError):self.store.admit(self.task['id'],command,self.authority)
    def test_cancelled_primary_cannot_finish_even_if_its_original_node_apply_finishes(self):
        self.start();self.send('prepare');value=self.send('apply');self.store.request_cancel(self.task['id'],'admin',self.authority)
        with self.assertRaises(ValueError):self.store.finish(self.task['id'],value,self.authority)
        self.assertEqual(self.store.get(self.task['id'])['status'],'needs_attention');self.assertEqual(len(self.locks()),2)
    def test_new_rollback_task_reuses_original_backup_and_monotonic_origin_sequence(self):
        self.complete();first=self.task;before=canonical(self.store.checkpoints(first['id']))
        observation=self.f.transport.exchange('find',self.spec,self.plan['migration_id'])
        self.plan=self.preview(direction='rollback',migration_id=self.plan['migration_id'],observed=observation)
        self.task=self.submit(self.plan,key='rollback');self.assertNotEqual(self.task['id'],first['id']);self.store.claim_migration(self.task['id'],self.authority)
        value=self.send('rollback');self.assertEqual(value['command']['command_revision'],3);self.store.finish(self.task['id'],value,self.authority)
        self.assertEqual(self.store.get(self.task['id'])['status'],'rolled_back');self.assertEqual(canonical(self.store.checkpoints(first['id'])),before)
    def test_unfinished_origin_cannot_be_replaced_by_a_new_preview_or_task(self):
        self.start()
        with self.assertRaises(ValueError):self.preview(migration_id=self.plan['migration_id'])
        self.assertEqual(len(self.locks()),2)
    def test_waiting_sql_exclusive_rechecks_live_role_before_acceptance(self):
        plan=self.preview();waiting=threading.Event();errors=[];original=sqlite3.connect
        locker=original(self.store.path,isolation_level=None);locker.execute('BEGIN IMMEDIATE')
        def connect(*args,**kwargs):
            db=original(*args,**kwargs);db.set_trace_callback(lambda sql:waiting.set() if sql=='BEGIN EXCLUSIVE' else None);return db
        def submit():
            try:self.submit(plan)
            except Exception as error:errors.append(error)
        try:
            with patch('core.database.sqlite3.connect',side_effect=connect):
                thread=threading.Thread(target=submit);thread.start();self.assertTrue(waiting.wait(2));self.permissions['role']='viewer';locker.rollback();thread.join(3)
            self.assertFalse(thread.is_alive());self.assertTrue(errors);self.assertIsInstance(errors[0],ValueError)
        finally:locker.close()
        with self.store.connect() as db:self.assertEqual(db.execute('SELECT count(*) FROM tasks').fetchone()[0],0)

    def test_preview_waiting_sql_never_reuses_source_freshness_from_before_the_lock(self):
        waiting=threading.Event();errors=[];original=sqlite3.connect;locker=original(self.store.path,isolation_level=None);locker.execute('BEGIN IMMEDIATE')
        def connect(*args,**kwargs):
            db=original(*args,**kwargs);db.set_trace_callback(lambda sql:waiting.set() if sql=='BEGIN EXCLUSIVE' else None);return db
        def create():
            try:self.preview()
            except Exception as error:errors.append(error)
        try:
            with patch('core.database.sqlite3.connect',side_effect=connect):
                thread=threading.Thread(target=create);thread.start();self.assertTrue(waiting.wait(2));self.now[0]+=40;locker.rollback();thread.join(3)
            self.assertFalse(thread.is_alive());self.assertTrue(errors);self.assertIsInstance(errors[0],ValueError)
        finally:locker.close()
        with self.store.connect() as db:
            for table in ('ingress_previews','ingress_origins','tasks'):self.assertEqual(db.execute('SELECT count(*) FROM '+table).fetchone()[0],0)

    def test_slow_authority_cannot_mint_a_new_preview_from_expired_source(self):
        def slow(actor):self.now[0]+=40;return self.authority(actor)
        with self.assertRaises(ValueError):self.store.create_preview('admin',self.spec,slow)
        with self.store.connect() as db:self.assertEqual(db.execute('SELECT count(*) FROM ingress_previews').fetchone()[0],0)

    def test_interrupted_check_without_any_intent_can_still_be_cancelled_safely(self):
        self.start();self.store.reconcile_interrupted();self.assertEqual(self.store.get(self.task['id'])['status'],'needs_attention')
        self.store.request_cancel(self.task['id'],'admin',self.authority)
        self.assertEqual(self.store.get(self.task['id'])['status'],'cancelled');self.assertEqual(self.locks(),[]);self.assertFalse(self.f.m.plan_path.exists())

    def test_unissued_source_refresh_needs_confirmation_and_rejects_stale_rebind_preview(self):
        self.start();self.store.request_cancel(self.task['id'],'admin',self.authority);original=self.plan['migration_id']
        self.f.m.fixture.paths['qwen'].touch();source_b=self.f.transport.catalog();plan_b=self.store.create_preview('admin',source_b,self.authority,migration_id=original)
        self.f.m.fixture.paths['qwen'].touch();source_c=self.f.transport.catalog();plan_c=self.store.create_preview('admin',source_c,self.authority,migration_id=original)
        task_b=self.submit(plan_b,key='source-b');self.store.request_cancel(task_b['id'],'admin',self.authority)
        with self.assertRaises(ValueError):self.submit(plan_c,key='stale-source-c')
        self.assertEqual(self.store.origin(self.spec['node_id'],self.spec['generation'])['spec'],source_b)

    def test_unissued_origin_cannot_mint_another_preview_from_its_stale_cached_source(self):
        self.start();self.store.request_cancel(self.task['id'],'admin',self.authority);self.now[0]+=40
        with self.assertRaises(ValueError):self.preview(migration_id=self.plan['migration_id'])

    def test_issued_origin_observation_ages_during_authority_wait_and_is_not_retimestamped(self):
        self.complete();observation=self.f.transport.exchange('find',self.spec,self.plan['migration_id'])
        def slow(actor):self.now[0]+=40;return self.authority(actor)
        with self.assertRaises(ValueError):self.store.create_preview('admin',self.spec,slow,direction='rollback',migration_id=self.plan['migration_id'],observed=observation)
