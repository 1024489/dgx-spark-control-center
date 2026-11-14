"""已批准模式候选与原父任务、节点联锁和现场状态一致性。"""
import copy
import time
import unittest
from unittest.mock import patch
from controller.maintenance_evidence import recovery_runtime_observation
from controller.power_transport import fingerprint
import test_maintenance_recovery_plan as fixture

class RecoveryCandidateReadinessTests(unittest.TestCase):
    def setUp(self):
        self.f=fixture.RecoveryPlanTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.draft,_,_,self.mode,self.approval=self.f.candidate()
        intent=self.f.service.tasks.checkpoints(self.f.task['id'])['maintenance-intent:worker']['request']['params']
        self.f.power_values[intent['action_id']].update(phase='cancelled',execution_revoked=True,timer_stop_confirmed=True)
        self.after=lambda:None
        for node in ('head','worker','business'):self.f.bad[node]=dict(maintenance_recovery_interlock_protocol=1,maintenance_recovery_interlocks=True)
    def summary(self,*args):
        plan=self.f.plan;roles=plan['preparation']['roles'];nodes=list(roles.values());samples=self.f.reader.collect(nodes)
        boots={node:(samples[node]['guard']['boot_id'] if role=='business' else samples[node]['resources']['boot_id']) for role,node in roles.items()}
        runtime=recovery_runtime_observation(plan,samples,boots,time.time())
        client=self.f.service.preparation_transport.client();caps={node:client.capabilities(node) for node in nodes}
        result=dict(scope='maintenance_recovery_node_interlocks',parent_task_id=self.f.task['id'],original_plan_sha256=plan['plan_sha256'],nodes={node:dict(source=dict(node_id=node,generation=plan['control_generation'],component_version=caps[node]['component_version'],component_digest=caps[node]['component_digest'],control_sha256=fingerprint(client.control),transport_pin=self.f.service.preparation_transport.pin(client,node)),evidence=dict(node_id=node,task_id=self.f.task['id'],generation=plan['control_generation'],current_boot=boots[node],scope='maintenance_recovery_interlocks',power_state='cancelled' if node=='worker' else 'no_intent',checked_at=time.time(),runtime_ledger_checked=True,runtime_driver_verified=False,current_services_verified=False,execution_available=False,services_restored=False,business_verified=False)) for node in nodes},runtime=runtime,execution_available=False,services_restored=False,business_verified=False)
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
        result=self.read();self.assertIn('entry_open:head:qwen',result['blockers']);self.assertNotIn('nodes',result);self.assertNotIn("'source':",str(result))
    def test_power_or_service_disagreement_and_expired_samples_are_rejected(self):
        original=self.summary
        for kind in ('power','service','stale','forged'):
            def changed(*args):
                value=original(*args)
                if kind=='power':value['nodes']['worker']['evidence']['power_state']='released'
                elif kind=='service':value['runtime']['services']['video']='running'
                elif kind=='stale':value['runtime']['sampled_at']['head']=time.time()-60
                else:value['runtime']['execution_available']=True
                return value
            self.summary=changed
            with self.subTest(kind=kind),self.assertRaises(ValueError):self.read()
            self.summary=original
    def test_lost_parent_lock_during_node_sampling_is_rejected(self):
        def unlock():
            with self.f.service.tasks.connect(write=True) as db:db.execute('DELETE FROM resource_locks WHERE task_id=? AND resource=?',(self.f.task['id'],self.f.plan['impact']['required_locks'][0]))
        self.after=unlock
        with self.assertRaises(ValueError):self.read()
    def test_new_entry_or_business_activity_after_node_snapshot_is_visible(self):
        for kind in ('entry','business'):
            def change():
                if kind=='entry':self.f.reader.values['head']['guard']['gates']['qwen']='open'
                else:self.f.reader.values['business']['guard']['active_workflows']=2
            self.after=change
            value=self.read()
            self.assertIn('entry_open:head:qwen' if kind=='entry' else 'business_active:business',value['blockers'])
            self.f.reader.values['head']['guard']['gates']['qwen']='blocked';self.f.reader.values['business']['guard']['active_workflows']=0
    def test_connection_identity_change_after_node_snapshot_is_rejected(self):
        def change():
            path=self.f.root/'ssh/known_hosts';path.write_text(path.read_text()+'\n# changed\n')
        self.after=change
        with self.assertRaises(ValueError):self.read()
    def test_known_hosts_change_during_last_candidate_sampling_is_rejected(self):
        original=self.f.service.maintenance_impact_with_catalog;count=[0]
        def sample(*args,**kwargs):
            value=original(*args,**kwargs);count[0]+=1
            if count[0]==2:
                path=self.f.root/'ssh/known_hosts';path.write_text(path.read_text()+'\n# late change\n')
            return value
        with patch.object(self.f.service,'maintenance_impact_with_catalog',side_effect=sample):
            with self.assertRaises(ValueError):self.read()
    def test_nonpower_node_control_closure_after_summary_is_rejected(self):
        self.after=lambda:self.f.bad.update({'business':dict(enabled=False)})
        with self.assertRaises(ValueError):self.read()
    def test_digest_covers_final_runtime_as_well_as_node_evidence(self):
        baseline=self.read();self.after=lambda:self.f.reader.values['head']['guard']['gates'].update(qwen='open')
        changed=self.read();self.assertNotEqual(baseline['evidence_sha256'],changed['evidence_sha256'])
