"""协调收尾授权从当前控制配置和身份取得；节点均为隔离夹具。"""
import unittest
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

if __name__=='__main__':unittest.main()
