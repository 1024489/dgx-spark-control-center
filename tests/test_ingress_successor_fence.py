"""读取确切当前撤销屏障，原封存历史不能用于分叉接续。"""
import copy
import hashlib
import unittest

import test_ingress_successor_commands as commands
import test_ingress_recovery_jobs as recovery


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

    def test_sealed_history_does_not_borrow_current_unknown_target_state(self):
        self.f.accepted(self.f.call('rollback',self.f.command('rollback',4)));saved=self.f.f.m.command_path.read_bytes()
        path=self.f.f.m.paths['qwen'];stage=path.with_name(path.name+'.spark-ingress-next');stage.write_bytes(b'unknown-current-target')
        self.assertFalse(self.f.query(self.f.f.fresh,'b'*32)['ok'])
        old=self.f.accepted(self.f.query(self.spec,self.identity));self.assertEqual(old['command'],self.f.f.a);self.assertFalse(old['found'])
        self.assertEqual(stage.read_bytes(),b'unknown-current-target');self.assertEqual(self.f.f.m.command_path.read_bytes(),saved)

    def test_prepared_or_unknown_staged_state_is_never_a_no_plan_fence(self):
        self.f.accepted(self.f.call('prepare',self.f.command()))
        with self.assertRaises(ValueError):self.wire.transport.fence(self.f.f.fresh,'b'*32)

    def test_incomplete_command_stage_is_not_current_fence(self):
        path=self.f.f.m.command_path;stage=path.with_name(path.name+'.spark-ingress-next');stage.write_bytes(b'')
        with self.assertRaises(ValueError):self.wire.transport.fence(self.spec,self.identity)
        self.assertEqual(stage.read_bytes(),b'')

    def test_unknown_or_empty_target_stages_are_not_current_fence(self):
        saved=self.f.f.m.command_path.read_bytes()
        for label,path in self.f.f.m.paths.items():
            for raw in (b'',b'unknown-stage'):
                stage=path.with_name(path.name+'.spark-ingress-next');stage.write_bytes(raw)
                try:
                    with self.subTest(target=label,raw=raw):
                        with self.assertRaises(ValueError):self.wire.transport.fence(self.spec,self.identity)
                        self.assertFalse(self.f.query(self.f.f.fresh,'b'*32,self.f.f.predecessor)['ok'])
                        self.assertFalse(self.f.query(self.spec,self.identity)['ok'])
                        self.assertEqual(stage.read_bytes(),raw);self.assertEqual(self.f.f.m.command_path.read_bytes(),saved)
                finally:stage.unlink()

    def test_broken_target_stage_link_is_not_ignored_or_followed(self):
        path=self.f.f.m.paths['qwen'];stage=path.with_name(path.name+'.spark-ingress-next');stage.symlink_to(path.parent/'不存在的目标')
        with self.assertRaises(ValueError):self.wire.transport.fence(self.spec,self.identity)
        self.assertFalse(self.f.query(self.f.f.fresh,'b'*32,self.f.f.predecessor)['ok']);self.assertTrue(stage.is_symlink())

    def test_legacy_no_plan_rollback_does_not_close_over_unknown_target_stage(self):
        path=self.f.f.m.paths['qwen'];stage=path.with_name(path.name+'.spark-ingress-next');stage.write_bytes(b'unknown-stage');saved=self.f.f.m.command_path.read_bytes()
        command=dict(self.f.f.a,expected_boot=self.f.f.fresh['expected_boot'],command_revision=3,command_key='3'*32);command.pop('operation')
        self.assertFalse(self.f.call('rollback',command)['ok']);self.assertEqual(stage.read_bytes(),b'unknown-stage');self.assertEqual(self.f.f.m.command_path.read_bytes(),saved)

    def test_lost_revoke_reply_cannot_reconcile_and_unlock_after_unknown_stage_appears(self):
        import subprocess
        f=recovery.IngressRecoveryJobTests();f.setUp();self.addCleanup(f.doCleanups);f.primary(False);f.request('rollback')
        runner=f.lose('ingress.migration.rollback')
        with self.assertRaises(subprocess.TimeoutExpired):f.jobs.run_recovery(f.ticket['id'])
        f.f.f.transport.runner=runner;f.f.f.control['ingress_migration']=False;f.f.f.write('control.json',f.f.f.control);f.f.permissions.update(ingress_migration=False,execution_ready=False)
        path=f.f.f.m.fixture.paths['qwen'];stage=path.with_name(path.name+'.spark-ingress-next');stage.write_bytes(b'unknown-after-reply-loss')
        ledger=f.f.f.m.migration.command_path.read_bytes();before=len(f.writes())
        with self.assertRaises(ValueError):f.jobs.reconcile_recovery(f.ticket['id'])
        self.assertEqual(f.store.get(f.ticket['id'])['status'],'needs_attention');self.assertEqual(f.store.get(f.f.task['id'])['status'],'needs_attention')
        self.assertEqual(len(f.f.locks()),2);self.assertEqual(len(f.writes()),before)
        self.assertEqual(stage.read_bytes(),b'unknown-after-reply-loss');self.assertEqual(f.f.f.m.migration.command_path.read_bytes(),ledger)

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
