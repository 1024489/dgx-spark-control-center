"""恢复预检查只读原任务及实时影响，不提供执行授权。"""
import unittest
import time
from unittest.mock import patch
from controller.rpc import Principal
import test_maintenance_power as fixture


class RecoveryPreflightTests(unittest.TestCase):
    write=fixture.MaintenancePowerTests.write
    description=fixture.MaintenancePowerTests.description
    call=fixture.MaintenancePowerTests.call
    receipt=fixture.MaintenancePowerTests.receipt
    runner=fixture.MaintenancePowerTests.runner
    authority=fixture.MaintenancePowerTests.authority
    perform=fixture.MaintenancePowerTests.perform
    both=fixture.MaintenancePowerTests.both
    locks=fixture.MaintenancePowerTests.locks
    def setUp(self):fixture.MaintenancePowerTests.setUp(self)
    def preflight(self,role='admin'):
        return self.call('maintenance.recovery.preflight',dict(task_id=self.task['id'],version=2),role=role)
    def test_default_remains_v1_for_old_clients(self):
        self.perform();self.service.tasks.reconcile_interrupted()
        value=self.call('maintenance.recovery.preflight',dict(task_id=self.task['id']))
        self.assertTrue(value['ok'],value);self.assertEqual(value['result']['schema_version'],1);self.assertNotIn('power_interlocks',value['result'])
        for version in (True,0,3):self.assertFalse(self.call('maintenance.recovery.preflight',dict(task_id=self.task['id'],version=version))['ok'])
    def test_capabilities_declare_readonly_recovery_preflight(self):
        value=self.call('system.capabilities',{})
        self.assertTrue(value['ok'],value);self.assertIs(value['result']['maintenance_recovery_preflight'],True)
    def test_interrupted_parent_reports_current_scope_without_authorizing(self):
        self.perform();self.service.tasks.reconcile_interrupted()
        with self.service.tasks.connect() as db:before=[db.execute('SELECT count(*) FROM '+name).fetchone()[0] for name in ('tasks','task_events','resource_locks','maintenance_previews')]
        value=self.preflight();self.assertTrue(value['ok'],value);result=value['result']
        self.assertEqual(result['parent_task_id'],self.task['id']);self.assertEqual(result['original_plan_sha256'],self.plan['plan_sha256'])
        self.assertEqual(result['lock_mode'],'parent');self.assertEqual(result['current_impact']['required_locks'],self.plan['impact']['required_locks'])
        self.assertEqual(result['schema_version'],2);self.assertEqual(result['power_interlocks']['nodes']['worker']['state'],'pending_power')
        self.assertFalse(result['execution_available']);self.assertEqual(result['reason'],'recovery_protocol_unavailable')
        with self.service.tasks.connect() as db:self.assertEqual(before,[db.execute('SELECT count(*) FROM '+name).fetchone()[0] for name in ('tasks','task_events','resource_locks','maintenance_previews')])
    def test_cancelled_parent_reports_reacquire(self):
        self.perform();self.perform('cancel','uid:501');value=self.preflight();self.assertTrue(value['ok'],value);self.assertEqual(value['result']['lock_mode'],'reacquire');self.assertFalse(value['result']['execution_available'])
        self.assertEqual(value['result']['power_interlocks']['nodes']['worker']['state'],'closed')
    def test_unconfigured_transport_is_explicitly_unknown(self):
        self.perform();self.service.tasks.reconcile_interrupted();self.service.power_transport=None
        value=self.preflight();self.assertTrue(value['ok'],value);self.assertIsNone(value['result']['power_interlocks']);self.assertFalse(value['result']['execution_available'])
    def test_nonadmin_and_unstarted_task_are_rejected(self):
        self.assertFalse(self.preflight()['ok']);self.perform();self.service.tasks.reconcile_interrupted()
        self.assertEqual(self.preflight('viewer')['error']['code'],'forbidden')
        self.service.role_lookup=lambda actor:'viewer';self.assertEqual(self.preflight()['error']['code'],'forbidden')
    def test_parent_state_changed_during_sampling_cannot_return_old_context(self):
        self.perform();self.service.tasks.reconcile_interrupted();original=self.reader.collect
        def changed(nodes):
            value=original(nodes)
            with self.service.tasks.connect(write=True) as db:db.execute('DELETE FROM resource_locks WHERE task_id=? AND resource=?',(self.task['id'],self.plan['impact']['required_locks'][0]))
            return value
        with patch.object(self.reader,'collect',side_effect=changed):self.assertFalse(self.preflight()['ok'])
    def test_samples_expiring_during_last_parent_read_are_rejected(self):
        self.perform();self.service.tasks.reconcile_interrupted();now=[time.time()];original=self.service.maintenance_store.recovery_parent;calls=[0]
        def delayed(*args,**kwargs):
            value=original(*args,**kwargs);calls[0]+=1
            if calls[0]==2:now[0]+=40
            return value
        with patch('time.time',side_effect=lambda:now[0]),patch.object(self.service.maintenance_store,'recovery_parent',side_effect=delayed):
            self.assertFalse(self.preflight()['ok'])
    def test_connection_change_before_final_parent_read_is_rejected(self):
        self.perform();self.service.tasks.reconcile_interrupted();original=self.service.maintenance_store.recovery_parent;calls=[0]
        def changed(*args,**kwargs):
            calls[0]+=1
            if calls[0]==2:
                self.fleet['peers']['worker']['host']='192.0.2.99';self.write('fleet.json',self.fleet)
            return original(*args,**kwargs)
        with patch.object(self.service.maintenance_store,'recovery_parent',side_effect=changed):self.assertFalse(self.preflight()['ok'])
    def test_connection_change_during_final_authority_check_is_rejected(self):
        self.perform();self.service.tasks.reconcile_interrupted();original=self.service.maintenance_authority;calls=[0]
        def changed(actor):
            calls[0]+=1
            if calls[0]==4:
                self.fleet['peers']['worker']['host']='192.0.2.99';self.write('fleet.json',self.fleet)
            return original(actor)
        with patch.object(self.service,'maintenance_authority',side_effect=changed):self.assertFalse(self.preflight()['ok'])


if __name__=='__main__':unittest.main()
