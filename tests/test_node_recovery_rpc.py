"""节点恢复联锁只读固定RPC，设备均为本地隔离夹具。"""
import copy
import unittest
from unittest.mock import patch
from core.database import canonical
import test_control_node as fixture


class NodeRecoveryRPCTests(unittest.TestCase):
    def setUp(self):
        self.case=fixture.ControlNodeTests('test_enabled_policy_without_writer_handoff_does_not_run_a_command');self.case.setUp();self.addCleanup(self.case.doCleanups)
        self.case.enable();self.boot='11111111-1111-4111-8111-111111111111';self.case.state['boot_id']=self.boot
        path=self.case.root/'state'/'policy.json';path.write_text(canonical(self.case.policy));path.chmod(0o600)
        self.action=dict(self.case.params(),task_id='a'*32,action_id='b'*32,expected_boot=self.boot)
        self.assertTrue(self.case.call(params=self.action)['ok']);self.case.calls.clear()
        self.params=dict(task_id=self.action['task_id'],expected_boot=self.boot,actions=[dict(kind='action',params=self.action)])
    def call(self,params=None):
        with patch('agents.maintenance_recovery.read_boot_id',return_value=self.boot):return self.case.call('maintenance.recovery.interlocks',self.params if params is None else params)
    def test_only_fixed_snapshot_is_exposed_and_never_performs_action(self):
        value=self.call();self.assertTrue(value['ok'],value);result=value['result']
        self.assertEqual(result['scope'],'maintenance_recovery_interlocks');self.assertEqual(result['task_id'],self.action['task_id'])
        self.assertTrue(result['runtime_ledger_checked']);self.assertFalse(result['execution_available']);self.assertFalse(result['services_restored']);self.assertEqual(self.case.calls,[])
    def test_changed_scope_or_injected_fields_are_rejected(self):
        for params in (dict(self.params,command='start'),dict(self.params,task_id='c'*32),dict(self.params,expected_boot='aaaaaaaa-1111-4111-8111-111111111111')):
            with self.subTest(params=params):self.assertFalse(self.call(params)['ok'])
        changed=copy.deepcopy(self.params);changed['actions'][0]['params']['target']='deepseek'
        self.assertFalse(self.call(changed)['ok']);self.assertEqual(self.case.calls,[])
    def test_capability_reports_only_fixed_read_protocol(self):
        caps=self.case.call('capabilities',{})['result']
        self.assertEqual(caps['maintenance_recovery_interlock_protocol'],1);self.assertTrue(caps['maintenance_recovery_interlocks'])
        with patch('agents.maintenance_recovery.RECOVERY_INTERLOCK_PROTOCOL',True):
            caps=self.case.call('capabilities',{})['result']
            self.assertIsNone(caps['maintenance_recovery_interlock_protocol']);self.assertFalse(caps['maintenance_recovery_interlocks'])
