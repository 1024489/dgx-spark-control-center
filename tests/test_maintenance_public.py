"""公开维护任务沿原计划受理、撤销和身份门禁；所有设备为夹具。"""
import unittest
import sqlite3
import threading
import time
from unittest.mock import patch
from controller.rpc import Principal
import test_maintenance_power as power


class MaintenancePublicTests(unittest.TestCase):
    write=power.MaintenancePowerTests.write
    description=power.MaintenancePowerTests.description
    call=power.MaintenancePowerTests.call
    receipt=power.MaintenancePowerTests.receipt
    runner=power.MaintenancePowerTests.runner
    authority=power.MaintenancePowerTests.authority
    perform=power.MaintenancePowerTests.perform
    def setUp(self):
        power.MaintenancePowerTests.setUp(self);self.service.maintenance_store.request_cancel(self.task['id'],'uid:501',self.authority)
        self.health=dict(status='ready',alive=True);self.service.maintenance_health=lambda:dict(self.health);self.service.role_lookup=lambda actor:self.actor_role
        preview=self.call();self.assertTrue(preview['ok'],preview);self.plan=preview['result'];self.payload={k:self.plan[k] for k in ('preview_id','plan_sha256','control_generation')}
    def submit(self,key='public-maintenance',payload=None,role='admin'):
        return self.call('tasks.submit',dict(key=key,action='maintain_power',payload=self.payload if payload is None else payload),role)
    def test_public_submit_is_persistent_idempotent_and_does_not_execute_inside_rpc(self):
        value=self.submit();self.assertTrue(value['ok'],value);self.assertEqual(value['result']['status'],'queued');self.assertEqual(self.effects,[]);self.assertEqual(self.power_effects,[])
        caps=self.call('system.capabilities',{})['result'];self.assertEqual(caps['maintenance_actions'],['maintain_power']);self.assertTrue(caps['maintenance_tasks'])
        self.control['power_maintenance']=False;self.write('control.json',self.control);self.health['alive']=False
        self.assertEqual(self.submit()['result'],value['result']);self.assertEqual(self.call('tasks.find',dict(key='public-maintenance'))['result']['task'],value['result'])
    def test_no_worker_closed_switch_readonly_and_live_revocation_cannot_accept_new_task(self):
        self.health['alive']=False;self.assertFalse(self.submit()['ok']);self.health['alive']=True
        self.control['power_maintenance']=False;self.write('control.json',self.control);self.assertFalse(self.submit()['ok']);self.control['power_maintenance']=True;self.write('control.json',self.control)
        self.service.read_only=True;self.assertFalse(self.submit()['ok']);self.service.read_only=False
        self.actor_role='viewer';self.assertFalse(self.submit()['ok']);self.actor_role='admin';self.assertFalse(self.submit(role='operator')['ok']);self.assertEqual(self.power_effects,[])
    def test_withdraw_unaccepted_request_prevents_late_same_original_submission(self):
        value=self.call('tasks.withdraw',dict(key='public-maintenance',action='maintain_power',payload=self.payload));self.assertTrue(value['ok'],value);self.assertTrue(value['result']['withdrawn']);self.assertFalse(self.submit()['ok']);self.assertEqual(self.power_effects,[])
    def test_legacy_incomplete_plan_remains_readable_but_cannot_be_publicly_submitted(self):
        self.service.preparation_transport=None;preview=self.call();self.assertTrue(preview['ok'],preview);self.assertEqual(preview['result']['schema_version'],1)
        payload={k:preview['result'][k] for k in self.payload};self.assertFalse(self.submit(payload=payload)['ok'])
    def test_task_plan_details_require_current_admin_and_are_excluded_from_viewer_list(self):
        value=self.submit();self.assertTrue(value['ok'],value);task=value['result'];self.actor_role='viewer'
        for method,params in [('tasks.get',dict(task_id=task['id'])),('tasks.result',dict(task_id=task['id'])),('tasks.events',dict(task_id=task['id'])),('tasks.find',dict(key='public-maintenance'))]:
            with self.subTest(method=method):self.assertFalse(self.call(method,params,'viewer')['ok'])
        listed=self.call('tasks.list',{},'viewer');self.assertTrue(listed['ok'],listed);self.assertNotIn(task['id'],[t['id'] for t in listed['result']])
    def test_active_cancel_only_records_actual_admin_request_and_returns_without_network_effect(self):
        value=self.submit();self.assertTrue(value['ok'],value);self.task=value['result'];self.perform();self.control['power_maintenance']=False;self.write('control.json',self.control)
        before=list(self.power_effects);value=self.call('tasks.cancel',dict(task_id=self.task['id']));self.assertTrue(value['ok'],value);self.assertEqual(self.power_effects,before)
        saved=self.service.tasks.checkpoints(self.task['id']);request=saved['maintenance-cancel-request'];self.assertEqual(request['actor'],'uid:501');self.assertTrue(request['request_id']);self.assertTrue(self.service.tasks.cancel_requested(self.task['id']))
    def waiting(self,method,params):
        blocker=sqlite3.connect(self.service.tasks.path);blocker.execute('BEGIN EXCLUSIVE');started=threading.Event();results=[]
        def read():started.set();results.append(self.call(method,params))
        thread=threading.Thread(target=read);thread.start()
        try:self.assertTrue(started.wait(2));time.sleep(.06);self.assertTrue(thread.is_alive());self.actor_role='viewer'
        finally:blocker.rollback();blocker.close();thread.join(3)
        self.assertFalse(thread.is_alive());return results[0]
    def test_waiting_sensitive_reads_and_same_key_receipt_recheck_live_admin_before_delivery(self):
        task=self.submit()['result']
        for method,params in [('tasks.get',dict(task_id=task['id'])),('tasks.result',dict(task_id=task['id'])),('tasks.events',dict(task_id=task['id'])),('tasks.find',dict(key='public-maintenance')),('tasks.submit',dict(key='public-maintenance',action='maintain_power',payload=self.payload))]:
            self.actor_role='admin'
            with self.subTest(method=method):self.assertFalse(self.waiting(method,params)['ok'])
    def test_waiting_task_list_excludes_maintenance_after_live_role_revocation(self):
        task=self.submit()['result'];value=self.waiting('tasks.list',{});self.assertTrue(value['ok'],value);self.assertNotIn(task['id'],[v['id'] for v in value['result']])
    def test_waiting_withdraw_cannot_write_tombstone_after_live_admin_revocation(self):
        value=self.waiting('tasks.withdraw',dict(key='public-maintenance',action='maintain_power',payload=self.payload));self.assertFalse(value['ok'],value)
        with self.service.tasks.connect() as db:self.assertEqual(db.execute("SELECT COUNT(*) FROM submission_withdrawals WHERE action='maintain_power'").fetchone()[0],0)
    def test_preview_confirmation_availability_tracks_full_gate_and_original_consumption(self):
        value=self.call('maintenance.preview.get',dict(preview_id=self.plan['preview_id']));self.assertTrue(value['ok'],value);self.assertTrue(value['result']['execution_available']);self.assertIsNone(value['result']['task_id'])
        task=self.submit()['result'];value=self.call('maintenance.preview.get',dict(preview_id=self.plan['preview_id']))['result'];self.assertFalse(value['execution_available']);self.assertEqual(value['task_id'],task['id'])
    def test_capability_does_not_combine_two_never_ready_authority_snapshots(self):
        first=dict(role='admin',read_only=False,power_maintenance=False,execution_ready=True);second=dict(first,power_maintenance=True,execution_ready=False)
        with patch.object(self.service,'maintenance_authority',side_effect=[first,second]):self.assertEqual(self.call('system.capabilities',{})['result']['maintenance_actions'],[])
