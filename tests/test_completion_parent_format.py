"""收尾父任务屏障启用后，旧协调组件不能接管同一数据库。"""
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from controller.ingress_schema import version,require_completion_sending_format,upgrade_locked
import test_maintenance_completion_intent as fixture
import test_install as installer


class CompletionParentFormatTests(unittest.TestCase):
    write=fixture.CompletionIntentTests.write
    description=fixture.CompletionIntentTests.description
    call=fixture.CompletionIntentTests.call
    receipt=fixture.CompletionIntentTests.receipt
    runner=fixture.CompletionIntentTests.runner
    authority=fixture.CompletionIntentTests.authority
    perform=fixture.CompletionIntentTests.perform
    both=fixture.CompletionIntentTests.both
    locks=fixture.CompletionIntentTests.locks
    observe=fixture.CompletionIntentTests.observe
    new_boot=fixture.CompletionIntentTests.new_boot
    save=fixture.CompletionIntentTests.save
    preview=fixture.CompletionIntentTests.preview
    permission=fixture.CompletionIntentTests.permission
    submit=fixture.CompletionIntentTests.submit
    def setUp(self):fixture.CompletionIntentTests.setUp(self);self.accepted=self.submit()
    def claim(self):
        from contextlib import nullcontext
        return self.service.maintenance_store.claim_completion_intent('uid:501','recovery-key',self.permission,lambda plan,node:dict(self.source),daemon_lock=self.daemon_lock,guard=nullcontext)
    def test_claim_atomically_marks_new_format_and_old_code_and_installer_reject(self):
        self.claim()
        with self.service.tasks.connect() as db:self.assertEqual(version(db),9)
        project=Path(__file__).resolve().parents[1]
        old=subprocess.run(['git','show','15b7c58:controller/ingress_schema.py'],cwd=project,check=True,capture_output=True,text=True).stdout
        with tempfile.TemporaryDirectory(prefix='parent-format-old-',dir='/private/tmp') as folder:
            root=Path(folder);module=root/'old_schema.py';module.write_text(old)
            spec=importlib.util.spec_from_file_location('controller.old_parent_schema',module);old_schema=importlib.util.module_from_spec(spec);spec.loader.exec_module(old_schema)
            with self.assertRaises(ValueError):old_schema.preflight(self.service.tasks.path)
            target=root/'.local/state/sparkmanager/control.sqlite';target.parent.mkdir(parents=True,mode=0o700);shutil.copyfile(self.service.tasks.path,target);os.chmod(target,0o600)
            before=target.read_bytes()
            with self.assertRaises(ValueError):installer.installer.confirm_database_compatible(root,'0.64.0')
            installer.installer.confirm_database_compatible(root,'0.65.0');self.assertEqual(target.read_bytes(),before)
        self.assertTrue(self.locks())
    def test_startup_upgrades_existing_legacy_sending_without_changing_request(self):
        with self.service.tasks.connect(write=True,exclusive=True) as db:
            require_completion_sending_format(db);db.execute("UPDATE maintenance_completion_intents SET status='sending'")
            before=tuple(db.execute('SELECT id,request,status FROM maintenance_completion_intents').fetchone());self.assertEqual(version(db),6)
        upgrade_locked(self.root,self.daemon_lock)
        with self.service.tasks.connect() as db:
            self.assertEqual(version(db),9);self.assertEqual(tuple(db.execute('SELECT id,request,status FROM maintenance_completion_intents').fetchone()),before)
        self.assertTrue(self.locks())

if __name__=='__main__':unittest.main()
