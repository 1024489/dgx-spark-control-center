"""持久维护计划、锁、原意图与取消；无网络或设备调用。"""
import copy
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from core.database import canonical
from core.maintenance import maintenance_impact
from core.registry import RegistryStore
from controller.errors import UnconfirmedNodeAction
import test_maintenance_impact_rpc as impact_fixture

BOOT='11111111-1111-4111-8111-111111111111'


class MaintenanceStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='maintenance-store-');self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name).resolve();self.now=[1000.]
        from controller.maintenance_tasks import MaintenanceStore
        self.store=MaintenanceStore(self.root/'control.sqlite',clock=lambda:self.now[0]);self.registry=RegistryStore(self.store.path);self.doc=impact_fixture.document();self.registry.save(self.doc,0)
        self.request=dict(action='reboot',nodes=['worker'],registry_revision=1);self.permissions=dict(role='admin',read_only=False,power_maintenance=True,execution_ready=True,generation='gen-one')
    def authority(self,actor):return dict(self.permissions)
    def report(self):
        registry=self.registry.get();observed=impact_fixture.samples(self.doc,self.now[0]);impact=maintenance_impact(registry,self.request,observed,'head',self.now[0]);impact.update(connection_sha256='e'*64,observed_lock_conflicts=[])
        nodes={node:dict(node_id=node,generation='gen-one',component_version='0.10.3',component_digest='a'*64,transport_pin='b'*64,control_sha256='c'*64,helper_sha256='d'*64,allowed_uid=501,expected_boot=BOOT,expires_at=self.now[0]+600,sampled_at=self.now[0],enabled=True,actions=['reboot','poweroff'],reason='ready',status='available') for node in self.request['nodes']}
        return dict(schema_version=1,impact=impact,nodes=nodes,checked_at=self.now[0],transport_enabled=True,execution_available=False,drain_verified=False,power_confirmed=False,business_verified=False)
    def preview(self):return self.store.create_preview('admin',self.request,self.report(),'head')
    def payload(self,preview):return {key:preview[key] for key in ('preview_id','plan_sha256','control_generation')}
    def submit(self,preview=None,key='original'):
        return self.store.submit_maintenance('admin',key,self.payload(preview or self.preview()),self.authority)
    def baseline(self,plan):
        nodes=set(plan['impact']['affected_nodes'])|set(plan['impact']['guard_nodes'])
        return dict(registry_revision=1,entries={node:dict(boot_id=BOOT,**({'gates':dict(qwen='open',deepseek='open')} if node=='head' else {'blocked':False})) for node in nodes})
    def start(self,task):
        self.store.claim_maintenance(task['id'],self.authority);plan=self.store.checkpoints(task['id'])['maintenance-plan'];baseline=self.baseline(plan)
        self.store.begin_drain(task['id'],baseline,self.authority)
        self.store.record_drain_result(task['id'],dict(drain_verified=True,changes_confirmed=True,boot_ids={n:BOOT for n in baseline['entries']},reason=None))
    def intent(self,task,node='worker'):
        return dict(version=1,id='send-'+node,method='power.schedule',params=dict(node_id=node,generation='gen-one',task_id=task['id'],action_id=('2' if node=='worker' else '3')*32,action=self.request['action'],expected_boot=BOOT))
    def receipt(self,request,phase='cancelled',stopped=True):
        p=request['params'];return dict(p,protocol_version=1,phase=phase,unit='spark-maint-'+hashlib.sha256((p['node_id']+':'+p['action_id']).encode()).hexdigest(),created_at=self.now[0],not_before=self.now[0]+60,cancel_before=self.now[0]+55,current_boot=BOOT,execution_revoked=phase=='cancelled',timer_stop_confirmed=stopped,power_confirmed=False,business_verified=False)
    def locks(self):
        with self.store.connect() as db:return [dict(row) for row in db.execute('SELECT * FROM resource_locks')]
    def test_preview_is_persistent_actor_bound_and_does_not_create_tasks_or_locks(self):
        p=self.preview();self.assertEqual(self.store.get_preview('admin',p['preview_id']),p)
        with self.assertRaises(ValueError):self.store.get_preview('other',p['preview_id'])
        with self.store.connect() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0],0)
        self.assertEqual(self.locks(),[])
    def test_one_preview_creates_one_task_and_same_key_survives_expiry_and_closed_flag(self):
        p=self.preview();task=self.submit(p);self.now[0]+=1000;self.permissions['power_maintenance']=False
        self.assertEqual(self.submit(p),task)
        with self.assertRaises(ValueError):self.submit(p,'different-key')
        with self.store.connect() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0],1)
    def test_preview_cannot_be_confirmed_by_other_actor_or_with_changed_hash(self):
        p=self.preview()
        with self.assertRaises(ValueError):self.store.submit_maintenance('other','key',self.payload(p),self.authority)
        with self.assertRaises(ValueError):self.store.submit_maintenance('admin','key',dict(self.payload(p),plan_sha256='f'*64),self.authority)
    def test_expired_preview_or_changed_registry_or_control_generation_is_not_accepted(self):
        p=self.preview();self.now[0]=p['expires_at']+1
        with self.assertRaises(ValueError):self.submit(p)
        self.now[0]=1000.;self.registry.save(self.doc,1)
        with self.assertRaises(ValueError):self.submit(p)
    def test_closed_or_revoked_authority_cannot_submit_or_claim(self):
        p=self.preview()
        for changes in [dict(role='viewer'),dict(read_only=True),dict(power_maintenance=False),dict(execution_ready=False),dict(generation='other')]:
            before=dict(self.permissions);self.permissions.update(changes)
            with self.subTest(changes=changes),self.assertRaises(ValueError):self.submit(p)
            self.permissions=before
        task=self.submit(p);self.permissions['power_maintenance']=False
        with self.assertRaises(ValueError):self.store.claim_maintenance(task['id'],self.authority)
        self.assertEqual(self.locks(),[])
    def test_claim_uses_whole_impact_locks_and_real_conflict_is_atomic(self):
        task=self.submit();plan=self.store.checkpoints(task['id'])['maintenance-plan']
        blocker=self.store.submit('other','blocking','inspect',{});self.store.claim(blocker['id'],['node:head'])
        before=self.locks()
        with self.assertRaises(ValueError):self.store.claim_maintenance(task['id'],self.authority)
        self.assertEqual(self.locks(),before)
        self.store.transition(blocker['id'],'failed','结束隔离冲突');self.store.claim_maintenance(task['id'],self.authority)
        self.assertEqual({row['resource'] for row in self.locks()},set(plan['impact']['required_locks']))
    def test_cancel_before_claim_cannot_later_acquire_locks_or_record_node_intent(self):
        task=self.submit();self.store.request_cancel(task['id'],'admin',self.authority)
        self.assertEqual(self.store.get(task['id'])['status'],'cancelled')
        with self.assertRaises(ValueError):self.store.claim_maintenance(task['id'],self.authority)
        with self.assertRaises(ValueError):self.store.record_power_intent(task['id'],'worker',self.intent(task),self.authority)
        self.assertEqual(self.locks(),[])
    def test_power_intent_requires_confirmed_drain_and_exact_original_request(self):
        task=self.submit();self.store.claim_maintenance(task['id'],self.authority)
        with self.assertRaises(ValueError):self.store.record_power_intent(task['id'],'worker',self.intent(task),self.authority)
        plan=self.store.checkpoints(task['id'])['maintenance-plan'];base=self.baseline(plan);self.store.begin_drain(task['id'],base,self.authority)
        self.store.record_drain_result(task['id'],dict(drain_verified=True,changes_confirmed=True,boot_ids={n:BOOT for n in base['entries']},reason=None))
        intent=self.intent(task);self.assertTrue(self.store.record_power_intent(task['id'],'worker',intent,self.authority));self.assertFalse(self.store.record_power_intent(task['id'],'worker',intent,self.authority))
        for change in [dict(action='poweroff'),dict(task_id='f'*32),dict(node_id='head'),dict(expected_boot='22222222-2222-4222-8222-222222222222')]:
            with self.subTest(change=change),self.assertRaises(ValueError):self.store.record_power_intent(task['id'],'worker',dict(intent,params=dict(intent['params'],**change)),self.authority)
    def test_cancel_with_unknown_drain_or_node_keeps_locks_until_original_negative_receipts(self):
        task=self.submit();self.start(task);intent=self.intent(task);self.store.record_power_intent(task['id'],'worker',intent,self.authority)
        self.store.request_cancel(task['id'],'admin',self.authority);self.permissions['power_maintenance']=False
        with self.assertRaises(UnconfirmedNodeAction):self.store.finish_cancel(task['id'],'admin',self.authority)
        self.assertTrue(self.locks());self.store.record_power_result(task['id'],'worker',self.receipt(intent,stopped=False))
        with self.assertRaises(UnconfirmedNodeAction):self.store.finish_cancel(task['id'],'admin',self.authority)
        self.store.record_power_result(task['id'],'worker',self.receipt(intent));self.store.finish_cancel(task['id'],'admin',self.authority)
        self.assertEqual(self.store.get(task['id'])['status'],'cancelled');self.assertEqual(self.locks(),[])
        report=self.store.checkpoints(task['id'])['maintenance-result'];self.assertTrue(report['service_recovery_required']);self.assertFalse(report['services_restored']);self.assertFalse(report['power_confirmed'])
    def test_cancel_during_drain_never_advances_to_power_and_unknown_changes_retain_locks(self):
        task=self.submit();self.store.claim_maintenance(task['id'],self.authority);plan=self.store.checkpoints(task['id'])['maintenance-plan'];base=self.baseline(plan);self.store.begin_drain(task['id'],base,self.authority)
        self.store.request_cancel(task['id'],'admin',self.authority)
        with self.assertRaises(UnconfirmedNodeAction):self.store.finish_cancel(task['id'],'admin',self.authority)
        self.store.record_drain_result(task['id'],dict(drain_verified=True,changes_confirmed=True,boot_ids={n:BOOT for n in base['entries']},reason=None))
        with self.assertRaises(ValueError):self.store.record_power_intent(task['id'],'worker',self.intent(task),self.authority)
        self.store.finish_cancel(task['id'],'admin',self.authority);self.assertEqual(self.locks(),[])
    def test_sent_receipt_or_new_boot_is_never_cancel_confirmation(self):
        task=self.submit();self.start(task);intent=self.intent(task);self.store.record_power_intent(task['id'],'worker',intent,self.authority);self.store.request_cancel(task['id'],'admin',self.authority)
        value=self.receipt(intent,phase='sent',stopped=False);value['current_boot']='22222222-2222-4222-8222-222222222222';self.store.record_power_result(task['id'],'worker',value)
        with self.assertRaises(UnconfirmedNodeAction):self.store.finish_cancel(task['id'],'admin',self.authority)
        self.assertTrue(self.locks());self.assertNotEqual(self.store.get(task['id'])['status'],'succeeded')
    def test_closed_receipt_cannot_regress_to_an_old_arranged_response(self):
        task=self.submit();self.start(task);intent=self.intent(task);self.store.record_power_intent(task['id'],'worker',intent,self.authority);self.store.record_power_result(task['id'],'worker',self.receipt(intent))
        with self.assertRaises(ValueError):self.store.record_power_result(task['id'],'worker',self.receipt(intent,phase='arranged',stopped=False))
    def test_coordinator_intent_is_last_and_only_after_previous_node_acceptance(self):
        self.request['nodes']=['head','worker'];task=self.submit();self.start(task)
        with self.assertRaises(ValueError):self.store.record_power_intent(task['id'],'head',self.intent(task,'head'),self.authority)
        worker=self.intent(task);self.store.record_power_intent(task['id'],'worker',worker,self.authority)
        with self.assertRaises(ValueError):self.store.record_power_intent(task['id'],'head',self.intent(task,'head'),self.authority)
        self.store.record_power_result(task['id'],'worker',self.receipt(worker,phase='arranged',stopped=False));self.assertTrue(self.store.record_power_intent(task['id'],'head',self.intent(task,'head'),self.authority))
    def test_interruption_reopens_original_intent_and_retains_all_locks(self):
        task=self.submit();self.start(task);intent=self.intent(task);self.store.record_power_intent(task['id'],'worker',intent,self.authority);before=self.locks()
        self.store.reconcile_interrupted()
        from controller.maintenance_tasks import MaintenanceStore
        reopened=MaintenanceStore(self.store.path,clock=lambda:self.now[0]);self.assertEqual(reopened.get(task['id'])['status'],'needs_attention');self.assertEqual(reopened.checkpoints(task['id'])['maintenance-intent:worker']['request'],intent);self.assertEqual(self.locks(),before)
        with self.assertRaises(ValueError):reopened.record_power_intent(task['id'],'worker',intent,self.authority)
    def test_preview_structural_scope_missing_lock_or_unavailable_node_is_rejected(self):
        for kind in ('lock','node','action'):
            report=self.report()
            if kind=='lock':report['impact']['required_locks'].remove('entry:managed')
            elif kind=='node':report['nodes']['worker']['enabled']=False
            else:report['impact']['action']='poweroff'
            with self.subTest(kind=kind),self.assertRaises(ValueError):self.store.create_preview('admin',self.request,report,'head')
    def test_sqlite_wait_cannot_use_expired_preview_or_revoked_write_authority(self):
        p=self.preview();ready=threading.Event();errors=[]
        def submit():
            ready.set()
            try:self.submit(p)
            except BaseException as error:errors.append(error)
        blocker=sqlite3.connect(self.store.path);blocker.execute('BEGIN EXCLUSIVE');thread=threading.Thread(target=submit);thread.start()
        try:self.assertTrue(ready.wait(2));time.sleep(.06);self.assertTrue(thread.is_alive());self.now[0]=p['expires_at']+1
        finally:blocker.rollback();blocker.close();thread.join(3)
        self.assertFalse(thread.is_alive());self.assertEqual(len(errors),1);self.assertIsInstance(errors[0],ValueError)
        with self.store.connect() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0],0)
    def test_preview_sqlite_wait_cannot_publish_stale_node_description(self):
        report=self.report();request=copy.deepcopy(self.request);ready=threading.Event();errors=[]
        def preview():
            ready.set()
            try:self.store.create_preview('admin',request,report,'head')
            except BaseException as error:errors.append(error)
        blocker=sqlite3.connect(self.store.path);blocker.execute('BEGIN EXCLUSIVE');thread=threading.Thread(target=preview);thread.start()
        try:self.assertTrue(ready.wait(2));time.sleep(.06);self.assertTrue(thread.is_alive());self.now[0]+=40
        finally:blocker.rollback();blocker.close();thread.join(3)
        self.assertFalse(thread.is_alive());self.assertEqual(len(errors),1);self.assertIsInstance(errors[0],ValueError)
        with self.store.connect() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM maintenance_previews').fetchone()[0],0)
    def test_authority_read_cannot_outlive_submit_confirmation_window(self):
        p=self.preview();calls=[]
        def authority(actor):
            calls.append(1)
            if len(calls)==2:self.now[0]=p['expires_at']+1
            return self.authority(actor)
        with self.assertRaises(ValueError):self.store.submit_maintenance('admin','late',self.payload(p),authority)
        with self.store.connect() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0],0)
    def test_authority_read_cannot_outlive_claim_confirmation_window(self):
        p=self.preview();task=self.submit(p)
        def authority(actor):self.now[0]=p['expires_at']+1;return self.authority(actor)
        with self.assertRaises(ValueError):self.store.claim_maintenance(task['id'],authority)
        self.assertEqual(self.locks(),[]);self.assertEqual(self.store.get(task['id'])['status'],'queued')
    def test_negative_drain_cannot_invent_confirmed_changes_without_original_boots(self):
        task=self.submit();self.store.claim_maintenance(task['id'],self.authority);plan=self.store.checkpoints(task['id'])['maintenance-plan'];base=self.baseline(plan);self.store.begin_drain(task['id'],base,self.authority);self.store.request_cancel(task['id'],'admin',self.authority)
        original={n:BOOT for n in base['entries']};wrong=dict(original,worker='22222222-2222-4222-8222-222222222222')
        for boot_ids,reason in [({},'failed'),(wrong,'failed'),(original,'not_confirmed')]:
            with self.subTest(reason=reason,boot_ids=boot_ids),self.assertRaises(ValueError):self.store.record_drain_result(task['id'],dict(drain_verified=False,changes_confirmed=True,boot_ids=boot_ids,reason=reason))
        with self.assertRaises(UnconfirmedNodeAction):self.store.finish_cancel(task['id'],'admin',self.authority)
        self.assertTrue(self.locks())
        self.store.record_drain_result(task['id'],dict(drain_verified=False,changes_confirmed=True,boot_ids=original,reason='failed'));self.store.finish_cancel(task['id'],'admin',self.authority);self.assertEqual(self.store.get(task['id'])['status'],'cancelled')
    def assert_reader_wait_cannot_publish_send_permission(self,change):
        task=self.submit();self.start(task);intent=self.intent(task);begun=threading.Event();committing=threading.Event();values=[];errors=[]
        reader=sqlite3.connect(self.store.path,isolation_level=None);reader.execute('BEGIN');reader.execute('SELECT * FROM tasks').fetchall();connect=sqlite3.connect
        def tracked(*args,**kwargs):
            db=connect(*args,**kwargs)
            def trace(sql):
                if sql in ('BEGIN IMMEDIATE','BEGIN EXCLUSIVE'):begun.set()
                if sql=='COMMIT':committing.set()
            db.set_trace_callback(trace);return db
        def record():
            try:values.append(self.store.record_power_intent(task['id'],'worker',intent,self.authority))
            except BaseException as error:errors.append(error)
        with patch('core.database.sqlite3.connect',side_effect=tracked):
            thread=threading.Thread(target=record);thread.start()
            try:self.assertTrue(begun.wait(2));time.sleep(.06);self.assertTrue(thread.is_alive());change()
            finally:reader.rollback();reader.close();thread.join(3)
        self.assertFalse(thread.is_alive());self.assertEqual(values,[],f'等待读者释放后错误允许发送；COMMIT等待={committing.is_set()}');self.assertEqual(len(errors),1);self.assertIsInstance(errors[0],ValueError)
        self.assertNotIn('maintenance-intent:worker',self.store.checkpoints(task['id']));self.assertTrue(self.locks())
    def test_shared_reader_commit_wait_cannot_outlive_revoked_power_permission(self):
        self.assert_reader_wait_cannot_publish_send_permission(lambda:self.permissions.update(power_maintenance=False))
    def test_shared_reader_commit_wait_cannot_outlive_original_root_window(self):
        self.assert_reader_wait_cannot_publish_send_permission(lambda:self.now.__setitem__(0,2000.))
