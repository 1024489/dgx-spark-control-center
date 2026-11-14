"""只读恢复查询必须沿持久请求，不重复发送或改变维护状态。"""
import copy
import unittest
from unittest.mock import patch
import test_maintenance_completion_claim as fixture


class CompletionQueryTests(unittest.TestCase):
    write=fixture.CompletionClaimTests.write
    description=fixture.CompletionClaimTests.description
    call=fixture.CompletionClaimTests.call
    receipt=fixture.CompletionClaimTests.receipt
    runner=fixture.CompletionClaimTests.runner
    authority=fixture.CompletionClaimTests.authority
    perform=fixture.CompletionClaimTests.perform
    both=fixture.CompletionClaimTests.both
    locks=fixture.CompletionClaimTests.locks
    observe=fixture.CompletionClaimTests.observe
    new_boot=fixture.CompletionClaimTests.new_boot
    save=fixture.CompletionClaimTests.save
    preview=fixture.CompletionClaimTests.preview
    permission=fixture.CompletionClaimTests.permission
    submit=fixture.CompletionClaimTests.submit
    claim=fixture.CompletionClaimTests.claim
    def setUp(self):
        fixture.CompletionClaimTests.setUp(self);self.claim();self.methods=[]
        self.original=self.service.power_transport.exchange
        status=self.power_values[self.intent['action_id']]
        self.marker=dict(protocol_version=1,scope='power_interlock_release',**{k:self.intent[k] for k in ('node_id','generation','task_id','action_id')},recovery_id=self.accepted['id'],recovery_boot=self.value['recovery_boot'],original_expected_boot=self.intent['expected_boot'],root_receipt=copy.deepcopy(status),interlock_released=True,completed_at=self.now,power_confirmed=False,services_restored=False,business_verified=False)
    def query(self):
        def exchange(node,request,spec,**kwargs):
            self.methods.append(request['method'])
            if request['method']=='power.completion':return dict(ok=True,result=dict(protocol_version=1,scope='power_interlock_status',**request['params'],completion=copy.deepcopy(self.marker)))
            return self.original(node,request,spec,**kwargs)
        with patch.object(self.service.power_transport,'exchange',side_effect=exchange):return self.executor.query_completion_intent('uid:501','recovery-key')
    def test_matches_original_request_after_write_permission_is_closed(self):
        before=self.locks();self.enabled=False;self.now+=100
        result=self.query()
        self.assertEqual(result['state'],'confirmed');self.assertEqual(result['recovery_id'],self.accepted['id'])
        self.assertEqual(self.methods,['power.status','power.completion','power.status'])
        self.assertEqual(self.locks(),before);self.assertFalse(result['services_restored']);self.assertFalse(result['business_verified'])
        with self.service.tasks.connect() as db:self.assertEqual(db.execute('SELECT status FROM maintenance_completion_intents').fetchone()[0],'sending')
    def test_unknown_result_stays_pending_and_other_recovery_is_rejected(self):
        self.marker=None;self.assertEqual(self.query()['state'],'pending')
        self.marker=dict(protocol_version=1,scope='power_interlock_release',**{k:self.intent[k] for k in ('node_id','generation','task_id','action_id')},recovery_id='c'*32,recovery_boot=self.value['recovery_boot'],original_expected_boot=self.intent['expected_boot'],root_receipt=copy.deepcopy(self.power_values[self.intent['action_id']]),interlock_released=True,completed_at=self.now,power_confirmed=False,services_restored=False,business_verified=False)
        with self.assertRaises(ValueError):self.query()
        self.assertTrue(self.locks())


    def test_changed_persisted_recovery_boot_is_rejected_before_query(self):
        import json
        with self.service.tasks.connect(write=True) as db:
            request=copy.deepcopy(self.accepted['request']);request['params']['recovery_boot']='bbbbbbbb-1111-4111-8111-111111111111'
            db.execute('UPDATE maintenance_completion_intents SET request=?',(json.dumps(request),))
        with self.assertRaises(ValueError):self.query()
        self.assertEqual(self.methods,[])

    def test_revoked_role_during_remote_query_cannot_return_result(self):
        original=self.service.power_transport.exchange
        def exchange(node,request,spec,**kwargs):
            if request['method']=='power.completion':
                self.actor_role='viewer'
                return dict(ok=True,result=dict(protocol_version=1,scope='power_interlock_status',**request['params'],completion=copy.deepcopy(self.marker)))
            return original(node,request,spec,**kwargs)
        with patch.object(self.service.power_transport,'exchange',side_effect=exchange):
            with self.assertRaises(ValueError):self.executor.query_completion_intent('uid:501','recovery-key')
        self.assertTrue(self.locks())

    def test_connection_changed_during_final_authority_cannot_return_result(self):
        calls=[];original=self.executor.authority
        def authority(actor):
            calls.append(actor)
            if len(calls)==6:(self.root/'ssh/known_hosts').write_text('changed trust')
            return original(actor)
        with patch.object(self.executor,'authority',side_effect=authority):
            with self.assertRaises(ValueError):self.query()
        self.assertEqual(len(calls),6)

    def test_database_is_not_held_during_node_query(self):
        original=self.service.power_transport.exchange
        def exchange(node,request,spec,**kwargs):
            with self.service.tasks.connect(write=True,exclusive=True) as db:db.execute('SELECT 1')
            if request['method']=='power.completion':return dict(ok=True,result=dict(protocol_version=1,scope='power_interlock_status',**request['params'],completion=copy.deepcopy(self.marker)))
            return original(node,request,spec,**kwargs)
        with patch.object(self.service.power_transport,'exchange',side_effect=exchange):self.executor.query_completion_intent('uid:501','recovery-key')

if __name__=='__main__':unittest.main()
