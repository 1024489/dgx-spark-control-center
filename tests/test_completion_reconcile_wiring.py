"""收尾回执核对接入真实服务守卫；设备回执均由隔离夹具模拟。"""
import copy
import unittest
from unittest.mock import patch
import test_completion_claim_wiring as fixture


class CompletionReconcileWiringTests(unittest.TestCase):
    write=fixture.CompletionClaimWiringTests.write
    description=fixture.CompletionClaimWiringTests.description
    call=fixture.CompletionClaimWiringTests.call
    receipt=fixture.CompletionClaimWiringTests.receipt
    runner=fixture.CompletionClaimWiringTests.runner
    authority=fixture.CompletionClaimWiringTests.authority
    perform=fixture.CompletionClaimWiringTests.perform
    both=fixture.CompletionClaimWiringTests.both
    locks=fixture.CompletionClaimWiringTests.locks
    observe=fixture.CompletionClaimWiringTests.observe
    new_boot=fixture.CompletionClaimWiringTests.new_boot
    save=fixture.CompletionClaimWiringTests.save
    preview=fixture.CompletionClaimWiringTests.preview
    accept=fixture.CompletionClaimWiringTests.accept
    claim=fixture.CompletionClaimWiringTests.claim
    def setUp(self):
        fixture.CompletionClaimWiringTests.setUp(self);self.claim();self.calls.clear();self.executor.authority=self.service.maintenance_authority
        original=self.intent
        self.marker=dict(protocol_version=1,scope='power_interlock_release',**{k:original[k] for k in ('node_id','generation','task_id','action_id')},recovery_id=self.accepted['id'],recovery_boot=self.candidate['recovery_boot'],original_expected_boot=original['expected_boot'],root_receipt=copy.deepcopy(self.value),interlock_released=True,completed_at=self.now,power_confirmed=False,services_restored=False,business_verified=False)
    def reconcile(self):
        exchange=self.service.power_transport.exchange
        def wire(node,request,spec,**kwargs):
            if request['method']=='power.completion':
                self.calls.append((node,request,kwargs));return dict(ok=True,result=dict(protocol_version=1,scope='power_interlock_status',**request['params'],completion=copy.deepcopy(self.marker)))
            return exchange(node,request,spec,**kwargs)
        with patch('time.time',side_effect=lambda:self.now),patch.object(self.service.power_transport,'exchange',side_effect=wire):return self.executor.reconcile_power_completion('uid:501','request-one')
    def test_confirmed_original_receipt_is_saved_under_real_guard_without_sending(self):
        before=list(self.locks());result=self.reconcile()
        self.assertEqual(result['state'],'confirmed');self.assertEqual(result['receipt'],self.marker)
        self.assertEqual(self.service.tasks.checkpoints(self.task['id'])['maintenance-completion:worker'],self.marker)
        self.assertEqual(self.locks(),before);self.assertFalse(result['services_restored']);self.assertFalse(result['business_verified'])
        self.assertEqual([request['method'] for _,request,_ in self.calls if request['method'].startswith('power.')],['power.status','power.completion','power.status'])
    def test_pending_receipt_never_creates_checkpoint(self):
        self.marker=None;self.assertEqual(self.reconcile()['state'],'pending')
        self.assertNotIn('maintenance-completion:worker',self.service.tasks.checkpoints(self.task['id']))
    def test_wrong_recovery_identifier_is_rejected_without_checkpoint(self):
        self.marker['recovery_id']='f'*32
        with self.assertRaises(ValueError):self.reconcile()
        self.assertNotIn('maintenance-completion:worker',self.service.tasks.checkpoints(self.task['id']))
        self.assertTrue(self.locks())
    def test_revocation_during_observation_rejects_without_checkpoint(self):
        def revoke(node,method):
            if method=='power.status':self.server.roles={501:'viewer'}
        self.after=revoke
        with self.assertRaises(ValueError):self.reconcile()
        self.assertNotIn('maintenance-completion:worker',self.service.tasks.checkpoints(self.task['id']))
        self.assertTrue(self.locks())
    def test_existing_original_receipt_is_idempotent(self):
        first=self.reconcile();self.assertEqual(self.reconcile(),first)
        with self.service.tasks.connect() as db:self.assertEqual(db.execute("SELECT count(*) FROM task_checkpoints WHERE task_id=? AND name='maintenance-completion:worker'",(self.task['id'],)).fetchone()[0],1)

    def test_guard_unavailable_refuses_before_any_query(self):
        self.service.recovery_control_guard=None
        with self.assertRaises(ValueError):self.reconcile()
        self.assertEqual(self.calls,[])
    def test_gate_closed_still_reconciles_but_revoked_role_rejects(self):
        self.control['completion_recovery']=False;self.write('control.json',self.control)
        self.assertEqual(self.reconcile()['state'],'confirmed')
        self.server.roles={501:'viewer'}
        with self.assertRaises(ValueError):self.reconcile()

if __name__=='__main__':unittest.main()
