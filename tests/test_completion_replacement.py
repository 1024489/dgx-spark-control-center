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
