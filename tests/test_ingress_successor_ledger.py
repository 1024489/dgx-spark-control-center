"""继任账本的内部校验基础；尚不接续或开放新的写操作。"""
import copy
import hashlib
import json
import unittest

from core.database import canonical
import test_ingress_transport as fixture


class IngressSuccessorLedgerTests(unittest.TestCase):
    def setUp(self):
        self.f=fixture.IngressTransportTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.old=self.f.spec();self.f.sequence=1
        self.f.send('rollback',self.old,plan_sha256=None,current_boot=self.old['expected_boot'])
        self.m=self.f.m.migration;self.before=self.m.command_path.read_bytes();self.a=json.loads(self.before)['command']
        self.f.m.boot='22222222-2222-4222-8222-222222222222';self.fresh=self.f.spec()
        self.predecessor=dict(migration_id=self.a['migration_id'],source_sha256=self.a['source_sha256'],command_revision=2,ledger_sha256=hashlib.sha256(self.before).hexdigest())
        self.b=dict(self.a,migration_id='b'*32,source_sha256=self.fresh['source_sha256'],expected_boot=self.fresh['expected_boot'],command_revision=3,command_key='3'*32,predecessor=self.predecessor,unprepared_source_sha256=self.fresh['source_sha256'])
        self.entry=dict(command=self.a,ledger_sha256=self.predecessor['ledger_sha256'],successor_id=self.b['migration_id'],successor_source_sha256=self.b['source_sha256'])
        self.value=dict(protocol_version=2,command=self.b,predecessors=[self.entry])

    def put(self,value):self.m.command_path.write_bytes(canonical(value).encode())

    def test_existing_v1_ledger_remains_exactly_readable(self):
        value,raw=self.m.read_ledger();self.assertEqual(raw,self.before);self.assertEqual(value['protocol_version'],1)
        self.assertEqual(self.m.command_path.read_bytes(),self.before)

    def test_v2_preserves_old_command_and_binds_exact_successor(self):
        self.put(self.value);value,raw=self.m.read_ledger()
        self.assertEqual(value,self.value);self.assertEqual(raw,canonical(self.value).encode())
        self.assertEqual(value['predecessors'][0]['command'],self.a)

    def test_unknown_version_missing_history_or_noncanonical_json_is_rejected(self):
        for value in (dict(self.value,protocol_version=3),dict(self.value,protocol_version=True),dict(self.value,predecessors=[]),dict(self.value,extra=True)):
            self.put(value)
            with self.subTest(value=value),self.assertRaises(ValueError):self.m.read_ledger()
        self.m.command_path.write_text(json.dumps(self.value,indent=2))
        with self.assertRaises(ValueError):self.m.read_ledger()

    def test_cannot_change_old_fence_branch_identity_or_source(self):
        mutations=[('ledger_sha256','f'*64),('successor_id','c'*32),('successor_source_sha256','f'*64)]
        for key,value in mutations:
            bad=copy.deepcopy(self.value);bad['predecessors'][0][key]=value;self.put(bad)
            with self.subTest(key=key),self.assertRaises(ValueError):self.m.read_ledger()
        for change in (dict(operation='prepare'),dict(plan_sha256='f'*64),dict(command_revision=4)):
            bad=copy.deepcopy(self.value);bad['predecessors'][0]['command'].update(change);self.put(bad)
            with self.subTest(change=change),self.assertRaises(ValueError):self.m.read_ledger()

    def test_current_predecessor_and_revision_cannot_disagree_with_sealed_prefix(self):
        for change in (dict(command_revision=2),dict(migration_id=self.a['migration_id']),dict(predecessor=dict(self.predecessor,ledger_sha256='f'*64))):
            bad=copy.deepcopy(self.value);bad['command'].update(change);self.put(bad)
            with self.subTest(change=change),self.assertRaises(ValueError):self.m.read_ledger()


if __name__=='__main__':unittest.main()
