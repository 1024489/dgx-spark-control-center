"""只读核对原电源和保护收尾，不下发节点写入。"""
import copy
import time
import unittest
from unittest.mock import patch
import test_maintenance_power as fixture

NEW_BOOT='aaaaaaaa-1111-4111-8111-111111111111'


class RecoveryInterlockTests(unittest.TestCase):
    write=fixture.MaintenancePowerTests.write
    description=fixture.MaintenancePowerTests.description
    call=fixture.MaintenancePowerTests.call
    receipt=fixture.MaintenancePowerTests.receipt
    runner=fixture.MaintenancePowerTests.runner
    authority=fixture.MaintenancePowerTests.authority
    perform=fixture.MaintenancePowerTests.perform
    both=fixture.MaintenancePowerTests.both
    locks=fixture.MaintenancePowerTests.locks
    def setUp(self):
        fixture.MaintenancePowerTests.setUp(self);self.perform();self.service.tasks.reconcile_interrupted()
        self.intent=self.service.tasks.checkpoints(self.task['id'])['maintenance-intent:worker']['request']['params']
        self.status=self.power_values[self.intent['action_id']];self.status.update(phase='sent',current_boot=NEW_BOOT)
        self.exchange=self.service.power_transport.exchange;self.methods=[];self.marker=None
    def inspect(self):
        def exchange(node,request,spec,**kwargs):
            self.methods.append(request['method'])
            if request['method']=='power.completion':
                return dict(ok=True,result=dict(protocol_version=1,scope='power_interlock_status',**request['params'],completion=copy.deepcopy(self.marker)))
            return self.exchange(node,request,spec,**kwargs)
        with patch.object(self.service.power_transport,'exchange',side_effect=exchange):return self.executor.inspect_recovery_interlocks(self.task['id'],'uid:501')
    def make_marker(self):
        return dict(protocol_version=1,scope='power_interlock_release',**{key:self.intent[key] for key in ('node_id','generation','task_id','action_id')},recovery_id='c'*32,recovery_boot=NEW_BOOT,original_expected_boot=self.intent['expected_boot'],root_receipt=copy.deepcopy(self.status),interlock_released=True,completed_at=time.time(),power_confirmed=False,services_restored=False,business_verified=False)
    def test_sent_with_no_completion_is_pending_and_never_sends_write(self):
        value=self.inspect();self.assertEqual(value['nodes']['worker']['state'],'completion_required');self.assertEqual(self.methods,['power.status','power.completion','power.status'])
        self.assertFalse(value['services_restored']);self.assertFalse(value['business_verified']);self.assertTrue(self.locks())
    def test_sampling_time_is_not_refreshed_after_slow_node_read(self):
        now=[time.time()];start=now[0];self.service.maintenance_store.clock=lambda:now[0];calls=[]
        def exchange(node,request,spec,**kwargs):
            if not calls:now[0]+=25
            calls.append(request['method'])
            if request['method']=='power.completion':return dict(ok=True,result=dict(protocol_version=1,scope='power_interlock_status',**request['params'],completion=None))
            return self.exchange(node,request,spec,**kwargs)
        with patch.object(self.service.power_transport,'exchange',side_effect=exchange):result=self.executor.inspect_recovery_interlocks(self.task['id'],'uid:501')
        self.assertEqual(result['checked_at'],start)
    def test_completion_must_match_original_and_current_boot(self):
        self.marker=self.make_marker();self.assertEqual(self.inspect()['nodes']['worker']['state'],'released')
        self.marker['recovery_boot']='bbbbbbbb-1111-4111-8111-111111111111'
        self.assertNotEqual(self.inspect()['nodes']['worker']['state'],'released')
    def test_arranged_is_waiting_and_cannot_be_misreported_released(self):
        self.status.update(phase='arranged',current_boot=self.intent['expected_boot']);self.assertEqual(self.inspect()['nodes']['worker']['state'],'pending_power');self.assertEqual(self.methods,['power.status'])
    def test_role_revoked_or_original_locks_missing_rejects_read(self):
        self.actor_role='viewer'
        with self.assertRaises(ValueError):self.inspect()
        self.actor_role='admin'
        with self.service.tasks.connect(write=True) as db:db.execute('DELETE FROM resource_locks WHERE task_id=? AND resource=?',(self.task['id'],self.plan['impact']['required_locks'][0]))
        with self.assertRaises(ValueError):self.inspect()
    def test_no_separate_checkpoint_read_after_final_authority(self):
        store=self.service.maintenance_store;original=store.checkpoints;calls=[]
        def tracked(task_id):
            result=original(task_id);calls.append(task_id)
            if len(calls)>1:self.actor_role='viewer'
            return result
        with patch.object(store,'checkpoints',side_effect=tracked):
            value=self.inspect()
        self.assertEqual(len(calls),1);self.assertEqual(value['nodes']['worker']['state'],'completion_required')
    def test_normal_observation_refresh_does_not_invalidate_original_intent(self):
        report=self.executor.reconcile(self.task['id']);original=self.service.power_transport.exchange;updated=[]
        def exchange(node,request,spec,**kwargs):
            if request['method']=='power.completion':return dict(ok=True,result=dict(protocol_version=1,scope='power_interlock_status',**request['params'],completion=None))
            value=original(node,request,spec,**kwargs)
            if not updated:
                self.service.maintenance_store.record_observation(self.task['id'],report,source=self.executor.evidence_source);updated.append(True)
            return value
        with patch.object(self.service.power_transport,'exchange',side_effect=exchange):
            result=self.executor.inspect_recovery_interlocks(self.task['id'],'uid:501')
        self.assertTrue(updated);self.assertEqual(result['nodes']['worker']['state'],'completion_required');self.assertTrue(self.locks())


if __name__=='__main__':unittest.main()
