"""固定Node协议的继任接续、封存查询及未投递撤销；设备为夹具。"""
import copy
import json
import unittest
from unittest.mock import patch

from agents import ingress_migration
import test_ingress_successor_ledger as fixture


class IngressSuccessorCommandTests(unittest.TestCase):
    def setUp(self):
        self.f=fixture.IngressSuccessorLedgerTests();self.f.setUp();self.addCleanup(self.f.doCleanups)

    def call(self,operation,params):
        response=self.f.f.runner([],input=json.dumps(dict(version=1,id='successor',method='ingress.migration.'+operation,params=params)))
        return json.loads(response.stdout)

    def query(self,spec,identity,predecessor=None):
        value={k:spec[k] for k in ('node_id','generation','component_digest','source_sha256')};value['migration_id']=identity
        if predecessor is not None:value['predecessor']=predecessor
        return self.call('find',value)

    def command(self,operation='prepare',revision=3):
        value=copy.deepcopy(self.f.b);value.pop('operation');value['command_revision']=revision;value['command_key']=f'{revision:032x}'
        if operation=='prepare':value.pop('plan_sha256');value.pop('unprepared_source_sha256')
        return value

    def accepted(self,value):self.assertTrue(value['ok'],value);return value['result']

    def test_successor_find_proves_absence_without_replacing_original_head(self):
        value=self.accepted(self.query(self.f.fresh,'b'*32,self.f.predecessor))
        self.assertFalse(value['found']);self.assertIsNone(value['command'])
        self.assertEqual(self.f.m.command_path.read_bytes(),self.f.before)

    def test_internal_successor_write_also_requires_persistent_command_identity(self):
        value=ingress_migration.IngressMigration(self.f.m.node,self.f.m.expected_component,self.f.fresh['source_sha256'],predecessor=self.f.predecessor)
        with self.assertRaises(ValueError):value.prepare('b'*32,self.f.fresh['source_sha256'],self.f.fresh['expected_boot'])
        self.assertFalse(value.plan_path.exists());self.assertEqual(value.command_path.read_bytes(),self.f.before)

    def test_current_successor_cannot_omit_both_command_and_predecessor(self):
        self.accepted(self.call('rollback',self.command('rollback',4)));saved=self.f.m.command_path.read_bytes()
        value=ingress_migration.IngressMigration(self.f.m.node,self.f.m.expected_component,self.f.fresh['source_sha256'])
        with self.assertRaises(ValueError):value.prepare('b'*32,self.f.fresh['source_sha256'],self.f.fresh['expected_boot'])
        self.assertFalse(value.plan_path.exists());self.assertFalse(value.active.exists());self.assertEqual(value.command_path.read_bytes(),saved)

    def test_prepare_atomically_seals_old_head_and_replays_only_exact_command(self):
        command=self.command();value=self.accepted(self.call('prepare',command));saved=self.f.f.m.plan_path.read_bytes()
        self.assertEqual(value['status']['phase'],'prepared')
        ledger=json.loads(self.f.m.command_path.read_text());self.assertEqual(ledger['protocol_version'],2)
        self.assertEqual(ledger['predecessors'][0]['command'],self.f.a)
        self.assertEqual(self.accepted(self.call('prepare',command))['status']['plan_sha256'],value['status']['plan_sha256'])
        self.assertEqual(self.f.f.m.plan_path.read_bytes(),saved);self.assertEqual(len(json.loads(self.f.m.command_path.read_text())['predecessors']),1)
        old=self.accepted(self.query(self.f.old,self.f.a['migration_id']))
        self.assertFalse(old['found']);self.assertEqual(old['command'],self.f.a)

    def test_successor_apply_keeps_old_lookup_separate_from_current_backup(self):
        prepared=self.accepted(self.call('prepare',self.command()));saved=self.f.f.m.plan_path.read_bytes()
        apply=self.command('rollback',4);apply.pop('predecessor');apply.pop('unprepared_source_sha256');apply['plan_sha256']=prepared['status']['plan_sha256']
        result=self.accepted(self.call('apply',apply));self.assertEqual(result['status']['phase'],'installed_closed')
        old=self.accepted(self.query(self.f.old,self.f.a['migration_id']));self.assertFalse(old['found']);self.assertEqual(old['command'],self.f.a)
        current=self.accepted(self.query(self.f.fresh,'b'*32));self.assertEqual(current['status']['plan_sha256'],prepared['status']['plan_sha256'])
        self.assertEqual(self.f.f.m.plan_path.read_bytes(),saved);self.assertEqual(len(json.loads(self.f.m.command_path.read_text())['predecessors']),1)

    def test_first_successor_rollback_fences_late_prepare_and_old_higher_revision(self):
        self.accepted(self.call('rollback',self.command('rollback',4)))
        saved=self.f.m.command_path.read_bytes();self.assertFalse(self.f.f.m.plan_path.exists())
        self.assertFalse(self.call('prepare',self.command())['ok'])
        old=dict(self.f.a,expected_boot=self.f.fresh['expected_boot'],command_revision=100,command_key='f'*32);old.pop('operation')
        self.assertFalse(self.call('rollback',old)['ok']);self.assertEqual(self.f.m.command_path.read_bytes(),saved)
        result=self.accepted(self.query(self.f.fresh,'b'*32,self.f.predecessor));self.assertTrue(result['revoked_without_plan']);self.assertEqual(result['command']['command_revision'],4)

    def test_only_current_head_can_be_extended_and_all_closed_ids_remain_queryable(self):
        self.accepted(self.call('rollback',self.command('rollback',4)))
        import hashlib
        self.f.f.m.boot='33333333-3333-4333-8333-333333333333';fresh=self.f.f.spec();raw=self.f.m.command_path.read_bytes();previous=json.loads(raw)['command']
        predecessor=dict(migration_id=previous['migration_id'],source_sha256=previous['source_sha256'],command_revision=4,ledger_sha256=hashlib.sha256(raw).hexdigest())
        c=dict(self.command('rollback',5),migration_id='c'*32,source_sha256=fresh['source_sha256'],expected_boot=fresh['expected_boot'],predecessor=predecessor,unprepared_source_sha256=fresh['source_sha256'])
        self.accepted(self.call('rollback',c));saved=self.f.m.command_path.read_bytes();self.assertEqual(len(json.loads(saved)['predecessors']),2)
        self.assertEqual(self.accepted(self.query(self.f.old,self.f.a['migration_id']))['command'],self.f.a)
        self.assertEqual(self.accepted(self.query(self.f.fresh,'b'*32,self.f.predecessor))['command'],previous)
        fork=dict(c,migration_id='d'*32,command_revision=6,predecessor=self.f.predecessor)
        self.assertFalse(self.call('rollback',fork)['ok']);self.assertEqual(self.f.m.command_path.read_bytes(),saved)

    def test_wrong_predecessor_or_unknown_stage_is_not_absence(self):
        wrong=dict(self.f.predecessor,ledger_sha256='f'*64)
        self.assertFalse(self.query(self.f.fresh,'b'*32,wrong)['ok'])
        stage=self.f.m.command_path.with_name(self.f.m.command_path.name+'.spark-ingress-next');stage.write_bytes(b'')
        self.assertFalse(self.query(self.f.fresh,'b'*32,self.f.predecessor)['ok'])
        self.assertFalse(self.call('prepare',self.command())['ok']);self.assertEqual(stage.read_bytes(),b'')
        self.assertEqual(self.f.m.command_path.read_bytes(),self.f.before)

    def test_exact_full_command_stage_can_resume_without_losing_old_fence(self):
        original=ingress_migration.IngressMigration.__init__
        def interrupt(value,*args,**kwargs):
            original(value,*args,**kwargs)
            def fault(stage):
                if stage=='before_replace:command':raise InterruptedError('夹具中断')
            value.fault=fault
        with patch.object(ingress_migration.IngressMigration,'__init__',interrupt):self.assertFalse(self.call('prepare',self.command())['ok'])
        stage=self.f.m.command_path.with_name(self.f.m.command_path.name+'.spark-ingress-next');self.assertTrue(stage.exists());self.assertEqual(self.f.m.command_path.read_bytes(),self.f.before)
        self.assertFalse(self.query(self.f.fresh,'b'*32,self.f.predecessor)['ok'])
        self.accepted(self.call('prepare',self.command()));self.assertFalse(stage.exists())
        self.assertEqual(self.accepted(self.query(self.f.old,self.f.a['migration_id']))['command'],self.f.a)


if __name__=='__main__':unittest.main()
