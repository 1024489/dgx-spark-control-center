"""恢复候选必须沿用批准模式和原维护，并展示真正影响与阻断。"""
import copy
import time
import unittest

import test_maintenance_recovery_draft as fixture


class RecoveryPlanTests(unittest.TestCase):
    setUp=fixture.RecoveryDraftTests.setUp
    write=fixture.RecoveryDraftTests.write
    description=fixture.RecoveryDraftTests.description
    call=fixture.RecoveryDraftTests.call
    receipt=fixture.RecoveryDraftTests.receipt
    runner=fixture.RecoveryDraftTests.runner
    authority=fixture.RecoveryDraftTests.authority
    perform=fixture.RecoveryDraftTests.perform
    both=fixture.RecoveryDraftTests.both
    locks=fixture.RecoveryDraftTests.locks
    add_mode=fixture.RecoveryDraftTests.add_mode
    draft=fixture.RecoveryDraftTests.draft
    def candidate(self):
        self.service.fleet.collect=lambda nodes:self.reader.collect(nodes)
        mode=self.add_mode('第四种模式',approved=True)
        approval=self.service.recovery_mode_approvals.active(mode['id'],1)
        choice=dict(policy='approved_mode',mode_id=mode['id'],revision=1,approval_id=approval['approval_id'],mode_sha256=approval['mode_sha256'])
        result=self.draft(choice,key='plan-fixture');self.assertTrue(result['ok'],result)
        draft=result['result'];preflight=copy.deepcopy(draft['preflight']);catalog=self.service.snapshot()
        for node in catalog['nodes'].values():node.update(online=True,memory_gib=100000,sampled_at=time.time())
        for key,service in catalog['services'].items():
            service['state']='stopped' if key in mode['desired'] else 'running'
            service['allocations']={node:1 for node in service['allocations']}
        return draft,preflight,catalog,mode,approval

    def test_plan_shows_order_additional_locks_and_pending_power(self):
        from core.maintenance_recovery_plan import plan_recovery
        draft,preflight,catalog,mode,approval=self.candidate()
        result=plan_recovery(self.plan,draft,preflight,catalog,mode,approval)
        self.assertEqual([step['service'] for step in result['steps']],['embedding','pair','replica','route','video'])
        self.assertIn('service:chat',result['additional_locks'])
        self.assertIn('pending_power:worker',result['blockers'])
        self.assertFalse(result['execution_available']);self.assertFalse(result['services_restored']);self.assertFalse(result['business_verified'])

    def test_plan_rejects_changed_approval_mode_and_foreign_preflight(self):
        from core.maintenance_recovery_plan import plan_recovery
        draft,preflight,catalog,mode,approval=self.candidate()
        for name in ('approval','mode','preflight'):
            a,m,p=copy.deepcopy(approval),copy.deepcopy(mode),copy.deepcopy(preflight)
            if name=='approval':a['status']='revoked'
            if name=='mode':m['desired']['video']='stopped'
            if name=='preflight':p['parent_task_id']='f'*32
            with self.subTest(name=name),self.assertRaises(ValueError):plan_recovery(self.plan,draft,p,catalog,m,a)

    def test_stale_and_unknown_evidence_cannot_look_ready(self):
        from core.maintenance_recovery_plan import plan_recovery
        draft,preflight,catalog,mode,approval=self.candidate()
        preflight['power_interlocks']=None
        with self.assertRaises(ValueError):plan_recovery(self.plan,draft,preflight,catalog,mode,approval)
        preflight=copy.deepcopy(draft['preflight']);preflight['current_impact']['checked_at']=time.time()-60
        with self.assertRaises(ValueError):plan_recovery(self.plan,draft,preflight,catalog,mode,approval)
