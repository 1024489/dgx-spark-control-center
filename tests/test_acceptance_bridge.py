"""隔离GUI通道只能传固定管理协议，不能执行采样脚本或设备动作。"""
import json
import unittest
from acceptance_bridge import checked_request, control_command


class AcceptanceBridgeTests(unittest.TestCase):
    def encoded(self, method='system.capabilities', params=None):
        return json.dumps(dict(version=1, id='acceptance', method=method, params=params or {})).encode()

    def test_exact_control_command_and_read(self):
        request = checked_request(control_command, self.encoded())
        self.assertEqual(request['method'], 'system.capabilities')

    def test_other_shell_commands_and_sampler_scripts_are_rejected(self):
        for command in ['true', 'python3 -B -', control_command+'; id', control_command+' ', '']:
            with self.subTest(command=command), self.assertRaises(ValueError): checked_request(command, self.encoded())

    def test_device_operations_are_rejected_even_with_valid_json(self):
        for action in ['apply_mode', 'verify_recipe_model', 'verify_recipe_runtime', 'recipe_save']:
            with self.subTest(action=action), self.assertRaises(ValueError):
                checked_request(control_command, self.encoded('tasks.submit', dict(key='key', action=action, payload={})))

    def test_schedule_and_inspection_submissions_are_allowed(self):
        for action in ['schedule_save', 'schedule_archive', 'inspect']:
            self.assertEqual(checked_request(control_command, self.encoded('tasks.submit', dict(key='key', action=action, payload={})))['params']['action'], action)

    def test_unknown_methods_and_wrong_envelopes_are_rejected(self):
        for raw in [self.encoded('nodes.power'), b'[]', b'null', b'{}', b'not json', b'x'*1048577]:
            with self.subTest(raw=raw[:20]), self.assertRaises(ValueError): checked_request(control_command, raw)

    def test_withdrawal_cannot_target_device_actions(self):
        with self.assertRaises(ValueError): checked_request(control_command, self.encoded('tasks.withdraw', dict(action='apply_mode')))

    def test_schedule_reads_pass_original_cursor_and_revision(self):
        payload = dict(schedule_id='schedule-1', revision=2)
        self.assertEqual(checked_request(control_command, self.encoded('schedules.get', payload))['params'], payload)

    def test_malformed_action_type_is_a_clean_protocol_rejection(self):
        for action in [[], {}, True, None]:
            with self.subTest(action=action), self.assertRaises(ValueError):
                checked_request(control_command, self.encoded('tasks.submit', dict(action=action)))
