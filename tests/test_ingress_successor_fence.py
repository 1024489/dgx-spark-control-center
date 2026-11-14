"""读取确切当前撤销屏障，原封存历史不能用于分叉接续。"""
import copy
import hashlib
import json
import unittest

import test_ingress_successor_commands as commands


class IngressSuccessorFenceTests(unittest.TestCase):
    def setUp(self):
        self.f=commands.IngressSuccessorCommandTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.wire=self.f.f.f;self.spec=self.f.f.old;self.identity=self.f.f.a['migration_id']

    def test_exact_current_ledger_digest_is_read_without_mutation(self):
        before=self.f.f.m.command_path.read_bytes();value=self.wire.transport.fence(self.spec,self.identity)
        self.assertEqual(value['scope'],'ingress_successor_fence');self.assertTrue(value['revoked_without_plan'])
        self.assertEqual(value['predecessor'],self.f.f.predecessor);self.assertEqual(value['command'],self.f.f.a)
        self.assertEqual(value['predecessor']['ledger_sha256'],hashlib.sha256(before).hexdigest())
        self.assertEqual(self.f.f.m.command_path.read_bytes(),before)

    def test_write_gate_closed_still_allows_original_fence_read(self):
        self.wire.control['ingress_migration']=False;self.wire.write('control.json',self.wire.control)
        self.assertEqual(self.wire.transport.fence(self.spec,self.identity)['command'],self.f.f.a)

    def test_sealed_old_id_is_queryable_but_cannot_offer_a_current_fence(self):
        self.f.accepted(self.f.call('rollback',self.f.command('rollback',4)))
        with self.assertRaises(ValueError):self.wire.transport.fence(self.spec,self.identity)
        old=self.f.accepted(self.f.query(self.spec,self.identity));self.assertEqual(old['command'],self.f.f.a)
        current=self.wire.transport.fence(self.f.f.fresh,'b'*32)
        self.assertEqual(current['predecessor']['ledger_sha256'],hashlib.sha256(self.f.f.m.command_path.read_bytes()).hexdigest())

    def test_prepared_or_unknown_staged_state_is_never_a_no_plan_fence(self):
        self.f.accepted(self.f.call('prepare',self.f.command()))
        with self.assertRaises(ValueError):self.wire.transport.fence(self.f.f.fresh,'b'*32)

    def test_incomplete_command_stage_is_not_current_fence(self):
        path=self.f.f.m.command_path;stage=path.with_name(path.name+'.spark-ingress-next');stage.write_bytes(b'')
        with self.assertRaises(ValueError):self.wire.transport.fence(self.spec,self.identity)
        self.assertEqual(stage.read_bytes(),b'')

    def test_reply_must_bind_original_source_command_revision_and_scope(self):
        for change in (dict(scope='other'),dict(protocol_version=True),dict(revoked_without_plan=False),dict(node_id='other')):
            self.wire.bad=lambda value,change=change:dict(value,result=dict(value['result'],**change))
            with self.subTest(change=change),self.assertRaises(ValueError):self.wire.transport.fence(self.spec,self.identity)
        for key,value in (('migration_id','f'*32),('source_sha256','f'*64),('command_revision',3),('ledger_sha256','bad')):
            def changed(response,key=key,value=value):
                result=copy.deepcopy(response);result['result']['predecessor'][key]=value;return result
            self.wire.bad=changed
            with self.subTest(key=key),self.assertRaises(ValueError):self.wire.transport.fence(self.spec,self.identity)


if __name__=='__main__':unittest.main()
