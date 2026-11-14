"""公开入口迁移RPC的当前管理员、持久确认和历史交付；设备为夹具。"""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from controller.rpc import RPCService,Principal
import test_ingress_transport as fixture


class IngressRPCTests(unittest.TestCase):
    def setUp(self):
        self.f=fixture.IngressTransportTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.root=Path(self.temp.name);self.root.chmod(0o700)
        self.service=RPCService(self.root);self.service.ingress_transport=self.f.transport;self.roles={'admin':'admin','other':'admin'};self.health=dict(status='ready',alive=True)
        self.service.role_lookup=lambda actor:self.roles.get(actor);self.service.ingress_health=lambda:dict(self.health)
    def call(self,method,params=None,*,actor='admin',role='admin'):
        return self.service.handle(dict(version=1,id='ingress-public',method=method,params=params or {}),Principal(actor,role))
    def ok(self,method,params=None,**kwargs):
        value=self.call(method,params,**kwargs);self.assertTrue(value['ok'],value);return value['result']
    def preview(self):return self.ok('ingress.preview')
    def submit(self,plan=None,key='migration',action='migrate_ingress'):
        plan=plan or self.preview();return self.ok('tasks.submit',dict(action=action,key=key,payload={k:plan[k] for k in ('preview_id','plan_sha256','control_generation')}))
    def writes(self):return [v for v in self.f.remote_calls if v['method'] in ('ingress.migration.prepare','ingress.migration.apply','ingress.migration.rollback')]
    def test_capabilities_advertise_raw_flag_with_worker_down_but_offer_no_execution(self):
        self.health=dict(status='not_started',alive=False);caps=self.ok('system.capabilities')
        self.assertTrue(caps['ingress_migration']);self.assertEqual(caps['ingress_actions'],[]);self.assertEqual(caps['ingress_migration_protocol'],2)
        self.health=dict(status='ready',alive=True);self.assertEqual(set(self.ok('system.capabilities')['ingress_actions']),{'migrate_ingress','recover_ingress','migrate_ingress_successor'})
    def test_preflight_only_reads_complete_source_without_tasks_or_locks(self):
        value=self.ok('ingress.preflight');self.assertTrue(value['execution_available']);self.assertEqual(value['spec']['component_version'],'0.14.0')
        with self.service.tasks.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM tasks').fetchone()[0],0);self.assertEqual(db.execute('SELECT count(*) FROM resource_locks').fetchone()[0],0)
        self.assertEqual(self.writes(),[])
    def test_preview_get_and_idempotent_submission_return_original_after_gate_closed(self):
        plan=self.preview();self.assertEqual(self.ok('ingress.preview.get',dict(preview_id=plan['preview_id']))['plan'],plan)
        task=self.submit(plan);self.f.control['ingress_migration']=False;self.f.write('control.json',self.f.control)
        self.assertEqual(self.submit(plan),task);view=self.ok('ingress.preview.get',dict(preview_id=plan['preview_id']));self.assertEqual(view['task_id'],task['id']);self.assertFalse(view['execution_available']);self.assertEqual(self.writes(),[])
    def test_operator_viewer_and_revoked_admin_cannot_get_source_or_create_preview(self):
        for role,current in (('viewer','viewer'),('operator','operator'),('admin','viewer')):
            self.roles['admin']=current
            for method in ('ingress.preflight','ingress.preview'):
                with self.subTest(role=role,current=current,method=method):self.assertEqual(self.call(method,role=role)['error']['code'],'forbidden')
        self.assertEqual(self.f.remote_calls,[])
    def test_preview_actor_cannot_be_changed_by_other_current_admin(self):
        plan=self.preview();value=self.call('ingress.preview.get',dict(preview_id=plan['preview_id']),actor='other')
        self.assertFalse(value['ok']);self.assertEqual(self.writes(),[])
    def test_history_is_hidden_from_nonadmins_across_every_unified_task_surface(self):
        task=self.submit();self.roles['admin']='operator'
        for method,params in [('tasks.get',dict(task_id=task['id'])),('tasks.events',dict(task_id=task['id'])),('tasks.result',dict(task_id=task['id'])),('tasks.cancel',dict(task_id=task['id'])),('tasks.find',dict(key='migration'))]:
            with self.subTest(method=method):self.assertEqual(self.call(method,params,role='operator')['error']['code'],'forbidden')
        self.assertEqual(self.ok('tasks.list',role='operator'),[])
    def test_result_delivery_rechecks_role_after_sensitive_database_read(self):
        task=self.submit();original=self.service.tasks.checkpoints
        def read(task_id):value=original(task_id);self.roles['admin']='viewer';return value
        with patch.object(self.service.tasks,'checkpoints',side_effect=read):self.assertEqual(self.call('tasks.result',dict(task_id=task['id']))['error']['code'],'forbidden')
    def test_preview_delivery_rechecks_current_role_after_the_plan_was_persisted(self):
        original=self.service.ingress_store.create_preview
        def save(*args,**kwargs):value=original(*args,**kwargs);self.roles['admin']='viewer';return value
        with patch.object(self.service.ingress_store,'create_preview',side_effect=save):self.assertEqual(self.call('ingress.preview')['error']['code'],'forbidden')
    def test_nonadmin_list_does_not_materialize_private_migration_task(self):
        self.submit();self.roles['admin']='viewer';original=self.service.tasks.get
        def private(task_id):raise AssertionError('非管理员列表不应展开迁移详情')
        with patch.object(self.service.tasks,'get',side_effect=private):self.assertEqual(self.ok('tasks.list',role='viewer'),[])
    def test_withdraw_blocks_late_submit_and_cancel_queued_never_sends(self):
        plan=self.preview();payload={k:plan[k] for k in ('preview_id','plan_sha256','control_generation')}
        self.assertTrue(self.ok('tasks.withdraw',dict(action='migrate_ingress',key='migration',payload=payload))['withdrawn'])
        self.assertFalse(self.call('tasks.submit',dict(action='migrate_ingress',key='migration',payload=payload))['ok'])
        task=self.submit(key='other');self.assertEqual(self.ok('tasks.cancel',dict(task_id=task['id']))['status'],'cancelled');self.assertEqual(self.writes(),[])
    def test_readonly_service_allows_history_but_rejects_new_preview_or_cancel(self):
        task=self.submit();self.service.read_only=True
        self.assertEqual(self.ok('tasks.get',dict(task_id=task['id']))['id'],task['id'])
        self.assertEqual(self.call('ingress.preview')['error']['code'],'forbidden');self.assertEqual(self.call('tasks.cancel',dict(task_id=task['id']))['error']['code'],'forbidden')
        self.assertFalse(self.ok('ingress.preview.get',dict(preview_id=self.service.tasks.checkpoints(task['id'])['ingress-plan']['preview_id']))['execution_available'])
    def test_recovery_preview_submit_result_and_cancel_use_unified_control_tasks(self):
        task=self.submit();runner=self.f.transport.runner
        def lost(command,**kwargs):
            value=runner(command,**kwargs)
            if json.loads(kwargs['input'])['method']=='ingress.migration.prepare':raise subprocess.TimeoutExpired(command,kwargs['timeout'])
            return value
        self.f.transport.runner=lost
        with self.assertRaises(subprocess.TimeoutExpired):self.service.ingress_jobs().run(task['id'])
        self.f.transport.runner=runner;plan=self.ok('ingress.recovery.preview',dict(task_id=task['id'],direction='apply'))
        self.assertEqual(self.ok('ingress.recovery.preview.get',dict(preview_id=plan['preview_id']))['plan'],plan)
        request=self.submit(plan,key='recover',action='recover_ingress');self.assertEqual(self.ok('tasks.find',dict(key='recover'))['task'],request)
        saved=self.ok('tasks.result',dict(task_id=request['id']),actor='other');self.assertEqual(saved['ingress-recovery-plan'],plan)
        with self.service.tasks.connect(write=True) as db:db.execute("DELETE FROM task_checkpoints WHERE task_id=? AND name='ingress-recovery-plan'",(request['id'],))
        self.service.read_only=True;self.assertEqual(self.ok('tasks.result',dict(task_id=request['id']),actor='other')['ingress-recovery-plan'],plan);self.service.read_only=False
        self.service.ingress_jobs().run_recovery(request['id']);result=self.ok('tasks.result',dict(task_id=request['id']))
        self.assertEqual(result['ingress-recovery-result']['recovery_request_id'],request['id']);self.assertEqual(self.ok('tasks.get',dict(task_id=task['id']))['status'],'succeeded')
    def test_unready_worker_and_bad_confirmation_never_accept_new_task(self):
        plan=self.preview();self.health=dict(status='degraded',alive=True)
        payload={k:plan[k] for k in ('preview_id','plan_sha256','control_generation')}
        self.assertFalse(self.call('tasks.submit',dict(action='migrate_ingress',key='bad',payload=payload))['ok'])
        self.health=dict(status='ready',alive=True);payload['plan_sha256']='f'*64
        self.assertFalse(self.call('tasks.submit',dict(action='migrate_ingress',key='bad',payload=payload))['ok']);self.assertIsNone(self.ok('tasks.find',dict(key='bad'))['task'])
    def test_readonly_changed_during_transport_readiness_prevents_cancel_persistence(self):
        task=self.submit()
        def ready():self.service.read_only=True;return True
        with patch.object(self.f.transport,'ready',side_effect=ready):self.assertEqual(self.call('tasks.cancel',dict(task_id=task['id']))['error']['code'],'forbidden')
        self.assertEqual(self.service.tasks.get(task['id']),task)
        with self.service.tasks.connect() as db:self.assertIsNone(db.execute('SELECT 1 FROM cancel_requests WHERE task_id=?',(task['id'],)).fetchone())
