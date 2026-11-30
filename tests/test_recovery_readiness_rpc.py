"""管理员只读恢复准备接口和最终权限检查。"""
import unittest
from unittest.mock import patch
import test_recovery_candidate_readiness as fixture

class RecoveryReadinessRPCTests(unittest.TestCase):
    def setUp(self):
        self.f=fixture.RecoveryCandidateReadinessTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.service=self.f.f.service;self.task=self.f.f.task['id'];self.draft=self.f.draft['draft_id']
    def call(self,role='admin',params=None):
        with patch('controller.maintenance_power.MaintenancePower.inspect_original_node_interlocks',side_effect=self.f.summary):
            return self.f.f.call('maintenance.recovery.readiness',dict(task_id=self.task,draft_id=self.draft) if params is None else params,role=role)
    def test_capability_and_success_are_readonly(self):
        caps=self.f.f.call('system.capabilities',{})['result'];self.assertIs(caps['maintenance_recovery_readiness'],True)
        before=self.service.tasks.checkpoints(self.task);effects=list(self.f.f.power_effects)
        result=self.call();self.assertTrue(result['ok'],result);value=result['result']
        self.assertEqual(value['candidate']['draft_id'],self.draft);self.assertFalse(value['execution_available']);self.assertFalse(value['services_restored']);self.assertFalse(value['business_verified'])
        self.assertEqual(self.service.tasks.checkpoints(self.task),before);self.assertEqual(self.f.f.power_effects,effects)
    def test_viewer_and_current_revoked_admin_cannot_query(self):
        self.assertEqual(self.call(role='viewer')['error']['code'],'forbidden')
        self.service.role_lookup=lambda _: 'viewer'
        self.assertEqual(self.call()['error']['code'],'forbidden')
        self.assertIs(self.f.f.call('system.capabilities',{})['result']['maintenance_recovery_readiness'],False)
    def test_wrong_actor_extra_fields_and_readonly_mode_are_rejected(self):
        from controller.rpc import Principal
        request=dict(version=1,id='other',method='maintenance.recovery.readiness',params=dict(task_id=self.task,draft_id=self.draft))
        self.assertFalse(self.service.handle(request,Principal('uid:other','admin'))['ok'])
        self.assertFalse(self.call(params=dict(task_id=self.task,draft_id=self.draft,command='start'))['ok'])
        self.service.read_only=True
        self.assertIs(self.f.f.call('system.capabilities',{})['result']['maintenance_recovery_readiness'],False)
        self.assertFalse(self.call()['ok'])
    def test_revocation_after_internal_read_cannot_deliver_result(self):
        original=self.service.maintenance_recovery_readiness
        def revoked(*args):
            value=original(*args);self.service.role_lookup=lambda _: 'viewer';return value
        with patch.object(self.service,'maintenance_recovery_readiness',side_effect=revoked):
            self.assertEqual(self.call()['error']['code'],'forbidden')
    def test_readonly_switch_after_internal_read_cannot_deliver_result(self):
        original=self.service.maintenance_recovery_readiness
        def switched(*args):
            value=original(*args);self.service.read_only=True;return value
        with patch.object(self.service,'maintenance_recovery_readiness',side_effect=switched):
            self.assertEqual(self.call()['error']['code'],'forbidden')
    def test_unix_transport_allows_only_readiness_long_response_window(self):
        import io
        from controller.daemon import rpc_exchange
        with patch('controller.daemon.socket.socket') as factory:
            client=factory.return_value.__enter__.return_value
            client.makefile.return_value.__enter__.return_value=io.BytesIO(b'{"ok":true}\n')
            rpc_exchange('/tmp/fixture.sock',dict(version=1,id='r',method='maintenance.recovery.readiness',params={}))
            client.settimeout.assert_called_with(90)
            client.reset_mock()
            client.makefile.return_value.__enter__.return_value=io.BytesIO(b'{"ok":true}\n')
            rpc_exchange('/tmp/fixture.sock',dict(version=1,id='r',method='system.capabilities',params={}))
            client.settimeout.assert_called_with(15)
