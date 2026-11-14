"""原迁移命令持久排序；明确回退后，迟到旧应用不能再次生效。"""
import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from agents.writer_guard import ingress_migration_pending
import test_ingress_migration_rpc as fixture


class IngressCommandOrderTests(unittest.TestCase):
    def setUp(self):
        self.f=fixture.IngressMigrationRPCTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.journal=self.f.f.fixture.state/'ingress-migration.command.json'
    def wire(self,operation,revision=None,**extra):
        params=dict(self.f.base,**extra)
        if operation in ('prepare','apply','rollback'):
            params.update(command_revision=revision,command_key=f'{revision:032x}' if type(revision) is int and revision>=0 else 'a'*32)
        return dict(version=1,id='ordered-original',method='ingress.migration.'+operation,params=params)
    def send(self,request):return self.f.node_now().handle(request)
    def prepare(self):
        value=self.send(self.wire('prepare',1,expected_boot=fixture.fixture.BOOT));self.assertTrue(value['ok'],value)
        self.assertEqual(value['result']['protocol_version'],2);return value['result']['status']['plan_sha256']
    def test_late_apply_after_confirmed_rollback_is_rejected_and_never_rewrites_files(self):
        sha=self.prepare();old=self.wire('apply',2,plan_sha256=sha,expected_boot=fixture.fixture.BOOT)
        self.assertTrue(self.send(old)['result']['status']['installed'])
        result=self.send(self.wire('rollback',3,plan_sha256=sha,expected_boot=fixture.fixture.BOOT));self.assertTrue(result['ok'],result)
        before=self.f.f.contents();journal=self.journal.read_bytes()
        self.assertFalse(self.send(old)['ok']);self.assertEqual(self.f.f.contents(),before);self.assertEqual(self.journal.read_bytes(),journal)
        found=self.send(self.wire('find'))['result'];self.assertEqual(found['command']['command_revision'],3)
    def test_same_command_is_idempotent_but_same_revision_cannot_change_identity_or_direction(self):
        sha=self.prepare();request=self.wire('apply',2,plan_sha256=sha,expected_boot=fixture.fixture.BOOT);self.assertTrue(self.send(request)['ok'])
        before={k:(p.stat().st_ino,p.stat().st_mtime_ns) for k,p in self.f.f.targets().items()};self.assertTrue(self.send(request)['ok'])
        for field,value in [('command_key','f'*32),('expected_boot','aaaaaaaa-1111-4111-8111-111111111111')]:
            wrong=copy.deepcopy(request);wrong['params'][field]=value;self.assertFalse(self.send(wrong)['ok'])
        self.assertFalse(self.send(self.wire('rollback',2,plan_sha256=sha,expected_boot=fixture.fixture.BOOT))['ok'])
        self.assertEqual(before,{k:(p.stat().st_ino,p.stat().st_mtime_ns) for k,p in self.f.f.targets().items()})
    def test_rollback_without_plan_durably_fences_late_prepare(self):
        before=self.f.f.contents();value=self.send(self.wire('rollback',2,plan_sha256=None,expected_boot=fixture.fixture.BOOT));self.assertTrue(value['ok'],value)
        self.assertTrue(value['result']['revoked_without_plan']);self.assertFalse(value['result']['found']);self.assertIsNone(value['result']['status'])
        self.assertFalse(self.send(self.wire('prepare',1,expected_boot=fixture.fixture.BOOT))['ok'])
        self.assertEqual(before,self.f.f.contents());self.assertFalse(self.f.f.plan_path.exists())
        self.assertTrue(self.send(self.wire('find'))['result']['revoked_without_plan'])
    def test_rollback_with_null_hash_cannot_revoke_an_existing_plan(self):
        self.prepare();before=self.f.f.contents();journal=self.journal.read_bytes()
        self.assertFalse(self.send(self.wire('rollback',2,plan_sha256=None,expected_boot=fixture.fixture.BOOT))['ok'])
        self.assertEqual(before,self.f.f.contents());self.assertEqual(journal,self.journal.read_bytes())
    def test_known_command_stage_fences_writers_and_same_command_can_finish_it(self):
        original=self.f.f.cls.__init__
        def init(value,*args,**kwargs):
            original(value,*args,**kwargs);value.fault=lambda stage:(_ for _ in ()).throw(InterruptedError()) if stage=='before_replace:command' else None
        request=self.wire('prepare',1,expected_boot=fixture.fixture.BOOT)
        with patch.object(self.f.f.cls,'__init__',init):self.assertFalse(self.send(request)['ok'])
        self.assertTrue(ingress_migration_pending(self.f.f.fixture.state));self.assertFalse(self.send(self.wire('find'))['ok'])
        self.assertTrue(self.send(request)['ok']);self.assertFalse(self.journal.with_name(self.journal.name+'.spark-ingress-next').exists())
    def test_new_boot_keeps_ordering_and_requires_a_new_explicit_command(self):
        sha=self.prepare();old=self.wire('apply',2,plan_sha256=sha,expected_boot=fixture.fixture.BOOT);self.assertTrue(self.send(old)['ok'])
        self.assertTrue(self.send(self.wire('rollback',3,plan_sha256=sha,expected_boot=fixture.fixture.BOOT))['ok'])
        self.f.f.boot='aaaaaaaa-1111-4111-8111-111111111111'
        self.assertFalse(self.send(old)['ok']);value=self.send(self.wire('apply',4,plan_sha256=sha,expected_boot=self.f.f.boot));self.assertTrue(value['ok'],value)
        self.assertEqual(value['result']['command']['command_revision'],4);self.assertEqual(value['result']['status']['original_boot'],fixture.fixture.BOOT)
    def test_invalid_ordering_fields_or_unordered_writes_never_create_metadata(self):
        for revision in (None,True,0,-1,2**31):
            with self.subTest(revision=revision):self.assertFalse(self.send(self.wire('prepare',revision,expected_boot=fixture.fixture.BOOT))['ok'])
        request=self.wire('prepare',1,expected_boot=fixture.fixture.BOOT);request['params'].pop('command_revision');self.assertFalse(self.send(request)['ok'])
        self.assertFalse(self.journal.exists());self.assertFalse(self.f.f.plan_path.exists())
    def test_unknown_command_metadata_is_never_overwritten_or_reported_as_revoked(self):
        self.journal.write_text('{}');self.journal.chmod(0o600);before=self.journal.read_bytes()
        self.assertFalse(self.send(self.wire('rollback',2,plan_sha256=None,expected_boot=fixture.fixture.BOOT))['ok'])
        self.assertFalse(self.send(self.wire('find'))['ok']);self.assertEqual(self.journal.read_bytes(),before)

    def test_empty_or_ambiguous_command_stage_never_allows_old_apply_to_clean_it(self):
        sha=self.prepare();old=self.wire('apply',2,plan_sha256=sha,expected_boot=fixture.fixture.BOOT);self.assertTrue(self.send(old)['ok'])
        stage=self.journal.with_name(self.journal.name+'.spark-ingress-next');before=self.f.f.contents()
        for raw in (b'',b'{"command":{'):
            stage.write_bytes(raw);stage.chmod(0o600)
            with self.subTest(raw=raw):self.assertFalse(self.send(old)['ok']);self.assertEqual(stage.read_bytes(),raw);self.assertEqual(self.f.f.contents(),before)

    def test_complete_higher_command_stage_rejects_old_but_original_new_request_can_resume(self):
        sha=self.prepare();old=self.wire('apply',2,plan_sha256=sha,expected_boot=fixture.fixture.BOOT);self.assertTrue(self.send(old)['ok'])
        request=self.wire('rollback',3,plan_sha256=sha,expected_boot=fixture.fixture.BOOT)
        from core.database import canonical
        raw=canonical(dict(protocol_version=1,command=dict(request['params'],operation='rollback'))).encode()
        stage=self.journal.with_name(self.journal.name+'.spark-ingress-next');stage.write_bytes(raw);stage.chmod(0o600)
        self.assertFalse(self.send(old)['ok']);self.assertEqual(stage.read_bytes(),raw)
        value=self.send(request);self.assertTrue(value['ok'],value);self.assertEqual(value['result']['status']['phase'],'rolled_back');self.assertFalse(stage.exists())

    def test_unprepared_rollback_rejects_real_fifo_promptly_without_record_or_held_locks(self):
        project=Path(__file__).resolve().parents[1]
        program='''import json,os,sys,tempfile,fcntl
from pathlib import Path
sys.path[:0]=[sys.argv[1],str(Path(sys.argv[1])/'tests')];tempfile.tempdir=sys.argv[2]
from test_ingress_command_order import IngressCommandOrderTests
from test_ingress_migration import BOOT
f=IngressCommandOrderTests();f.setUp()
try:
 path=f.f.f.fixture.state/'writer.json';path.unlink();os.mkfifo(path,0o600)
 print('fifo-ready',flush=True)
 result=f.send(f.wire('rollback',2,plan_sha256=None,expected_boot=BOOT))
 assert result['ok'] is False and not f.journal.exists() and not f.f.f.plan_path.exists()
 for name in ('operation.lock','writer.lock'):
  with (f.f.f.fixture.state/name).open('r') as stream:fcntl.flock(stream,fcntl.LOCK_EX|fcntl.LOCK_NB)
 print('bounded-rejection')
finally:f.doCleanups()
'''
        with tempfile.TemporaryDirectory() as directory:
            try:result=subprocess.run([sys.executable,'-I','-B','-c',program,str(project),directory],capture_output=True,text=True,timeout=2)
            except subprocess.TimeoutExpired as error:
                self.assertIn(b'fifo-ready',error.stdout or b'');self.fail('进入目标路径后，无计划撤销被真实FIFO阻塞超过2秒')
        self.assertEqual(result.returncode,0,result.stderr);self.assertEqual(result.stdout.strip(),'fifo-ready\nbounded-rejection')
