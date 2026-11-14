"""协调固定通道传递继任屏障，查询与首个撤销共享原身份。"""
import unittest
import copy
import test_ingress_successor_commands as commands


class SuccessorTransportTests(unittest.TestCase):
    def setUp(self):
        self.f=commands.IngressSuccessorCommandTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.wire=self.f.f.f;self.spec=self.f.f.fresh;self.predecessor=self.f.f.predecessor

    def test_find_before_delivery_binds_exact_predecessor_without_writing(self):
        before=self.f.f.m.command_path.read_bytes()
        result=self.wire.transport.exchange('find',self.spec,'b'*32,predecessor=self.predecessor)
        self.assertFalse(result['found']);self.assertIsNone(result['command'])
        self.assertEqual(self.f.f.m.command_path.read_bytes(),before)
        self.assertEqual(self.wire.remote_calls[-1]['params']['predecessor'],self.predecessor)

    def test_first_rollback_fences_late_prepare_and_retains_predecessor(self):
        result=self.wire.transport.exchange('rollback',self.spec,'b'*32,plan_sha256=None,current_boot=self.spec['expected_boot'],command_revision=4,command_key='4'*32,predecessor=self.predecessor)
        self.assertTrue(result['revoked_without_plan']);self.assertEqual(result['command']['predecessor'],self.predecessor)
        with self.assertRaises(ValueError):self.wire.transport.exchange('prepare',self.spec,'b'*32,current_boot=self.spec['expected_boot'],command_revision=3,command_key='3'*32,predecessor=self.predecessor)

    def test_invalid_predecessor_rejected_before_any_remote_call(self):
        for predecessor in (dict(self.predecessor,ledger_sha256='bad'),dict(self.predecessor,migration_id='b'*32)):
            before=len(self.wire.remote_calls)
            with self.subTest(predecessor=predecessor),self.assertRaises(ValueError):self.wire.transport.exchange('find',self.spec,'b'*32,predecessor=predecessor)
            self.assertEqual(len(self.wire.remote_calls),before)

    def test_find_reply_cannot_replace_original_predecessor_with_other_valid_digest(self):
        self.wire.transport.exchange('rollback',self.spec,'b'*32,plan_sha256=None,current_boot=self.spec['expected_boot'],command_revision=4,command_key='4'*32,predecessor=self.predecessor)
        def tamper(response):
            value=copy.deepcopy(response);value['result']['command']['predecessor']['ledger_sha256']='f'*64;return value
        self.wire.bad=tamper
        with self.assertRaises(ValueError):self.wire.transport.exchange('find',self.spec,'b'*32,predecessor=self.predecessor)

    def test_admission_cannot_change_the_validated_predecessor_sent_to_node(self):
        original=copy.deepcopy(self.predecessor)
        def admit():self.predecessor['ledger_sha256']='f'*64
        result=self.wire.transport.exchange('rollback',self.spec,'b'*32,plan_sha256=None,current_boot=self.spec['expected_boot'],command_revision=4,command_key='4'*32,predecessor=self.predecessor,admit=admit)
        self.assertEqual(result['command']['predecessor'],original)
        self.assertEqual(self.wire.remote_calls[-1]['params']['predecessor'],original)


if __name__=='__main__':unittest.main()
