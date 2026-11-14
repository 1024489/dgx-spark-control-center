"""协调收尾授权从当前控制配置和身份取得；节点均为隔离夹具。"""
import unittest
import copy
from contextlib import nullcontext
import test_maintenance_completion_source as source_fixture
from controller.power_transport import fingerprint
from controller.node_client import load_control
import test_power_transport as fixture


class CompletionAuthorityTests(unittest.TestCase):
    write=fixture.PowerTransportTests.write
    runner=fixture.PowerTransportTests.runner
    def setUp(self):
        fixture.PowerTransportTests.setUp(self)
        from controller.rpc import RPCService
        self.service=RPCService(self.root)
        self.service.power_transport=self.transport
        self.role='admin';self.service.role_lookup=lambda actor:self.role if actor=='uid:501' else None
        self.health={'alive':True,'status':'ready'};self.service.maintenance_health=lambda:dict(self.health)
        self.control.update(enabled=True,power_maintenance=False,completion_recovery=True);self.write('control.json',self.control)
    def authority(self):return self.service.completion_authority('uid:501','worker')
    def test_authority_binds_actual_control_and_original_node_pin(self):
        value=self.authority();client=self.transport.client()
        self.assertEqual(value,dict(role='admin',read_only=False,completion_recovery_enabled=True,execution_ready=True,generation='owner-one',control_sha256=fingerprint(client.control),transport_pin=self.transport.pin(client,'worker')))
    def test_revocation_closed_switch_or_worker_failure_are_reflected(self):
        self.role='viewer';self.assertEqual(self.authority()['role'],'viewer');self.role='admin'
        for field in ('enabled','completion_recovery'):
            self.control[field]=False;self.write('control.json',self.control);self.assertFalse(self.authority()['completion_recovery_enabled']);self.control[field]=True
        self.write('control.json',self.control);self.health['alive']=False;self.assertFalse(self.authority()['execution_ready'])
        self.health.update(alive=True,status='degraded');self.assertFalse(self.authority()['execution_ready'])
        self.service.read_only=True;self.assertTrue(self.authority()['read_only']);self.assertFalse(self.authority()['completion_recovery_enabled']);self.assertFalse(self.authority()['execution_ready'])
    def test_changed_trust_changes_pin_and_non_spark_node_is_rejected(self):
        before=self.authority()['transport_pin'];(self.root/'ssh/known_hosts').write_text('different trust')
        self.assertNotEqual(before,self.authority()['transport_pin'])
        with self.assertRaises(ValueError):self.service.completion_authority('uid:501','business')
    def test_unknown_or_changed_control_fails_closed(self):
        self.control['completion_recovery']=1;self.write('control.json',self.control)
        with self.assertRaises(ValueError):self.authority()
        self.control['completion_recovery']=True;self.control['generation']='other';self.write('control.json',self.control)
        with self.assertRaises(ValueError):self.authority()



class CompletionAuthorityIntegrationTests(unittest.TestCase):
    write=source_fixture.CompletionSourceTests.write
    description=source_fixture.CompletionSourceTests.description
    call=source_fixture.CompletionSourceTests.call
    receipt=source_fixture.CompletionSourceTests.receipt
    runner=source_fixture.CompletionSourceTests.runner
    authority=source_fixture.CompletionSourceTests.authority
    perform=source_fixture.CompletionSourceTests.perform
    both=source_fixture.CompletionSourceTests.both
    locks=source_fixture.CompletionSourceTests.locks
    observe=source_fixture.CompletionSourceTests.observe
    new_boot=source_fixture.CompletionSourceTests.new_boot
    save=source_fixture.CompletionSourceTests.save
    preview=source_fixture.CompletionSourceTests.preview
    def setUp(self):
        source_fixture.CompletionSourceTests.setUp(self)
        self.control.update(enabled=True,power_maintenance=False,completion_recovery=True);self.write('control.json',self.control)
        self.service.role_lookup=lambda actor:self.actor_role if actor=='uid:501' else None
        self.service.maintenance_health=lambda:dict(alive=True,status='ready')
        self.candidate=self.preview()
    def actual_source(self,plan,node):
        client=self.service.power_transport.client()
        return dict(control_sha256=fingerprint(client.control),transport_pin=self.service.power_transport.pin(client,node),current_boot=self.candidate['recovery_boot'])
    def submit(self):
        c=self.candidate
        return self.service.maintenance_store.record_completion_intent('uid:501','recovery-key',c['preview_id'],c['plan_sha256'],lambda actor:self.service.completion_authority(actor,'worker'),self.actual_source,daemon_lock=self.daemon_lock,guard=nullcontext)
    def test_current_authority_can_accept_original_candidate_without_node_write(self):
        before=list(self.locks());effects=copy.deepcopy(self.power_effects)
        result=self.submit();self.assertEqual(result['status'],'accepted');self.assertEqual(self.locks(),before);self.assertEqual(self.power_effects,effects)
    def test_current_role_and_source_changes_reject_candidate(self):
        self.actor_role='viewer'
        with self.assertRaises(ValueError):self.submit()
        self.actor_role='admin';self.control['completion_recovery']=False;self.write('control.json',self.control)
        with self.assertRaises(ValueError):self.submit()
        self.control['completion_recovery']=True;self.write('control.json',self.control);(self.root/'ssh/known_hosts').write_text('changed trust')
        with self.assertRaises(ValueError):self.submit()
        with self.service.tasks.connect() as db:self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='maintenance_completion_intents'").fetchone())
        self.assertTrue(self.locks())

if __name__=='__main__':unittest.main()
