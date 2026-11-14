"""过期且未领取的原收尾只能经显式新确认替换。"""
from unittest.mock import patch
import test_completion_acceptance_wiring as fixture


class CompletionReplacementTests(fixture.CompletionAcceptanceWiringTests):
    def fresh_candidate(self):
        self.now=self.candidate['expires_at']+1
        with patch('time.time',side_effect=lambda:self.now):
            return self.executor.preview_power_completion(self.task['id'],'worker','uid:501',daemon_lock=self.server.lock,guard=self.service.recovery_control_guard)

    def replace(self,old,candidate):
        with patch('time.time',side_effect=lambda:self.now):
            return self.executor.replace_power_completion('uid:501','request-two',candidate['preview_id'],candidate['plan_sha256'],old['id'])

    def test_expired_unclaimed_request_can_be_explicitly_replaced_and_old_key_remains_fenced(self):
        old=self.accept();candidate=self.fresh_candidate();replacement=self.replace(old,candidate)
        self.assertNotEqual(old['id'],replacement['id']);self.assertEqual(replacement['status'],'accepted')
        with self.assertRaises(ValueError):self.executor.claim_power_completion('uid:501','request-one')
        with self.assertRaises(ValueError):self.accept()
        self.assertTrue(self.locks())
        self.assertFalse(any(request['method']=='power.complete' for _,request,_ in self.calls))

    def test_sending_request_cannot_be_replaced(self):
        old=self.accept()
        with patch('time.time',side_effect=lambda:self.now):self.executor.claim_power_completion('uid:501','request-one')
        candidate=self.fresh_candidate()
        with self.assertRaises(ValueError):self.replace(old,candidate)
        self.assertTrue(self.locks())

    def test_replaced_key_stays_reserved_across_task_domains(self):
        old=self.accept();candidate=self.fresh_candidate();self.replace(old,candidate)
        with self.service.tasks.connect() as db:
            with self.assertRaises(ValueError):self.service.tasks.reject_recovery_key(db,'uid:501','request-one')
        value=self.service.maintenance_store.find_completion_intent(self.task['id'],'request-one','uid:501',self.authority)['intent']
        self.assertEqual(value['state'],'replaced');self.assertEqual(value['request_id'],old['id'])

    def test_format10_rejects_old_component_install(self):
        import importlib.util,os,sqlite3,tempfile
        from pathlib import Path
        old=self.accept();candidate=self.fresh_candidate();self.replace(old,candidate)
        script=Path(__file__).resolve().parents[1]/'scripts'/'install_remote.py'
        spec=importlib.util.spec_from_file_location('completion_installer',script);module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as root:
            folder=Path(root)/'.local/state/sparkmanager';folder.mkdir(parents=True)
            path=folder/'control.sqlite'
            with sqlite3.connect(path) as dst:
                with self.service.tasks.connect() as src:src.backup(dst)
            os.chmod(path,0o600)
            with self.assertRaises(ValueError):module.confirm_database_compatible(root,'0.67.0')
            module.confirm_database_compatible(root,'0.68.0')

    def test_archive_table_case_does_not_release_original_key(self):
        old=self.accept();candidate=self.fresh_candidate();self.replace(old,candidate)
        with self.service.tasks.connect(write=True) as db:
            db.execute('ALTER TABLE maintenance_completion_archives RENAME TO TEMP_COMPLETION_ARCHIVES')
            db.execute('ALTER TABLE TEMP_COMPLETION_ARCHIVES RENAME TO MAINTENANCE_COMPLETION_ARCHIVES')
        with self.service.tasks.connect() as db:
            with self.assertRaises(ValueError):self.service.tasks.reject_recovery_key(db,'uid:501','request-one')
        value=self.service.maintenance_store.find_completion_intent(self.task['id'],'request-one','uid:501',self.authority)['intent']
        self.assertEqual(value['request_id'],old['id']);self.assertEqual(value['state'],'replaced')

    def test_replace_retry_returns_original_when_node_is_offline(self):
        old=self.accept();candidate=self.fresh_candidate();first=self.replace(old,candidate)
        with patch.object(self.service.power_transport,'exchange',side_effect=OSError('offline')):
            retry=self.replace(old,candidate)
        self.assertEqual(retry,first)

    def test_invalid_original_protocol_version_cannot_be_archived(self):
        import json
        from controller.ingress_schema import version
        old=self.accept();candidate=self.fresh_candidate()
        for value in (True,1.0):
            with self.service.tasks.connect(write=True) as db:
                row=db.execute('SELECT request FROM maintenance_completion_intents WHERE id=?',(old['id'],)).fetchone()
                request=json.loads(row['request']);request['version']=value
                db.execute('UPDATE maintenance_completion_intents SET request=? WHERE id=?',(json.dumps(request),old['id']))
            with self.assertRaises(ValueError):self.replace(old,candidate)
            with self.service.tasks.connect() as db:
                self.assertEqual(version(db),5)
                self.assertEqual(db.execute('SELECT count(*) FROM maintenance_completion_intents').fetchone()[0],1)
                self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE lower(name)='maintenance_completion_archives'").fetchone())

    def test_missing_archive_in_format10_fails_closed(self):
        old=self.accept();candidate=self.fresh_candidate();self.replace(old,candidate)
        with self.service.tasks.connect(write=True) as db:db.execute('DROP TABLE maintenance_completion_archives')
        with self.service.tasks.connect() as db:
            with self.assertRaises(ValueError):self.service.tasks.reject_recovery_key(db,'uid:501','request-one')
        with self.assertRaises(ValueError):self.service.maintenance_store.find_completion_intent(self.task['id'],'request-one','uid:501',self.authority)

    def test_retry_rejects_damaged_archive_evidence(self):
        old=self.accept();candidate=self.fresh_candidate();self.replace(old,candidate)
        with self.service.tasks.connect(write=True) as db:db.execute('UPDATE maintenance_completion_archives SET sha256=? WHERE id=?',('f'*64,old['id']))
        with self.assertRaises(ValueError):self.replace(old,candidate)

    def test_corrupt_original_creation_time_cannot_be_archived(self):
        old=self.accept();candidate=self.fresh_candidate()
        with self.service.tasks.connect(write=True) as db:db.execute('UPDATE maintenance_completion_intents SET created_at=? WHERE id=?',('broken',old['id']))
        with self.assertRaises(ValueError):self.replace(old,candidate)
        with self.service.tasks.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM maintenance_completion_intents').fetchone()[0],1)
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE lower(name)='maintenance_completion_archives'").fetchone())
