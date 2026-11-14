"""已批准模式候选与原父任务、节点联锁和现场状态一致性。"""
import copy
import time
import unittest
from unittest.mock import patch
from controller.maintenance_evidence import recovery_runtime_observation
import test_maintenance_recovery_plan as fixture

class RecoveryCandidateReadinessTests(unittest.TestCase):
    def setUp(self):
        self.f=fixture.RecoveryPlanTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.draft,_,_,self.mode,self.approval=self.f.candidate()
        intent=self.f.service.tasks.checkpoints(self.f.task['id'])['maintenance-intent:worker']['request']['params']
        self.f.power_values[intent['action_id']].update(phase='cancelled',execution_revoked=True,timer_stop_confirmed=True)
        self.after=lambda:None
    def summary(self,*args):
        plan=self.f.plan;roles=plan['preparation']['roles'];nodes=list(roles.values());samples=self.f.reader.collect(nodes)
        boots={node:(samples[node]['guard']['boot_id'] if role=='business' else samples[node]['resources']['boot_id']) for role,node in roles.items()}
        runtime=recovery_runtime_observation(plan,samples,boots,time.time())
        result=dict(scope='maintenance_recovery_node_interlocks',parent_task_id=self.f.task['id'],original_plan_sha256=plan['plan_sha256'],nodes={node:dict(evidence=dict(node_id=node,current_boot=boots[node],power_state='cancelled' if node=='worker' else 'no_intent')) for node in nodes},runtime=runtime,execution_available=False,services_restored=False,business_verified=False)
        self.after();return result
    def read(self):
        with patch('controller.maintenance_power.MaintenancePower.inspect_original_node_interlocks',side_effect=self.summary):
            return self.f.service.maintenance_recovery_readiness(self.f.task['id'],self.draft['draft_id'],'uid:501')
    def test_approved_candidate_and_runtime_are_bound_without_execution(self):
        result=self.read();self.assertEqual(result['candidate']['draft_id'],self.draft['draft_id']);self.assertEqual(result['runtime']['original_plan_sha256'],self.f.plan['plan_sha256'])
        self.assertEqual(len(result['evidence_sha256']),64);self.assertFalse(result['execution_available']);self.assertFalse(result['services_restored']);self.assertFalse(result['business_verified'])
    def test_revoke_approval_during_node_sampling_rejects(self):
        def revoke():self.f.service.recovery_mode_approvals.revoke('uid:501','revoke-readiness',self.approval['approval_id'],lambda _:dict(role='admin',read_only=False),expected_approval_version=1)
        self.after=revoke
        with self.assertRaises(ValueError):self.read()
    def test_boot_change_between_candidate_and_nodes_rejects(self):
        self.f.reader.values['head']['resources']['boot_id']='ffffffff-1111-4111-8111-111111111111'
        original=self.summary
        def changed(*args):
            value=original(*args);value['runtime']['current_boot_ids']['head']='00000001-1111-4111-8111-111111111111';return value
        self.summary=changed
        with self.assertRaises(ValueError):self.read()
    def test_runtime_blockers_are_exposed_without_raw_connection(self):
        self.f.reader.values['head']['guard']['gates']['qwen']='open'
        result=self.read();self.assertIn('entry_open:head:qwen',result['blockers']);self.assertNotIn('nodes',result);self.assertNotIn('source',str(result))
