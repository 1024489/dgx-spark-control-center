"""维护原电源与稳定新boot证据；重启和关机、服务恢复分别判定。"""
import copy
import time
import sqlite3
import subprocess
import threading
import unittest
from unittest.mock import patch
import test_maintenance_power as power

NEW_BOOT='aaaaaaaa-1111-4111-8111-111111111111'


class MaintenanceBootTests(unittest.TestCase):
    write=power.MaintenancePowerTests.write
    description=power.MaintenancePowerTests.description
    call=power.MaintenancePowerTests.call
    receipt=power.MaintenancePowerTests.receipt
    runner=power.MaintenancePowerTests.runner
    authority=power.MaintenancePowerTests.authority
    perform=power.MaintenancePowerTests.perform
    both=power.MaintenancePowerTests.both
    locks=power.MaintenancePowerTests.locks
    def setUp(self):
        power.MaintenancePowerTests.setUp(self)
        self.perform();self.intent=self.service.tasks.checkpoints(self.task['id'])['maintenance-intent:worker']['request']['params'];self.now=time.time()+65
        self.service.maintenance_store.clock=lambda:self.now;self.value=self.power_values[self.intent['action_id']]
    def observe(self):
        with patch('time.time',side_effect=lambda:self.now):return self.perform('reconcile')
    def new_boot(self,phase='sent'):
        self.value.update(phase=phase,current_boot=NEW_BOOT)
    def save(self,report):self.service.maintenance_store.record_observation(self.task['id'],report,source=self.executor.evidence_source)
    def test_original_boot_or_arrangement_is_not_reboot_confirmation(self):
        report=self.observe();self.assertEqual(report['schema_version'],2);self.assertFalse(report['power_confirmed']);self.assertEqual(report['boots']['worker']['status'],'original_boot')
    def test_stable_new_boot_after_send_is_observed_but_services_and_business_stay_pending(self):
        self.new_boot();report=self.observe();self.assertTrue(report['power_confirmed']);self.assertEqual(report['boots']['worker']['status'],'reboot_observed');self.assertFalse(report['causality_confirmed']);self.assertFalse(report['services_restored']);self.assertFalse(report['business_verified'])
        self.save(report);saved=self.service.tasks.checkpoints(self.task['id']);self.assertIn('maintenance-reboot-evidence',saved);self.assertEqual(self.service.tasks.get(self.task['id'])['status'],'needs_attention');self.assertTrue(self.locks())
    def test_firing_receipt_survives_missing_post_shutdown_journal_write(self):
        self.new_boot('firing');self.assertTrue(self.observe()['power_confirmed'])
    def test_changed_boot_without_send_stage_is_explicitly_unattributed(self):
        self.new_boot('arranged');report=self.observe();self.assertFalse(report['power_confirmed']);self.assertEqual(report['boots']['worker']['status'],'new_boot_unattributed')
    def test_boot_change_between_two_reads_cannot_confirm_restart(self):
        def change(node,method):
            if method=='power.status':self.value['current_boot']=NEW_BOOT
        self.after=change;self.value['phase']='sent';report=self.observe();self.assertFalse(report['power_confirmed']);self.assertEqual(report['boots']['worker']['status'],'boot_unstable')
    def test_old_confirmation_is_preserved_as_history_when_current_boot_changes_again(self):
        self.new_boot();first=self.observe();self.save(first);old=copy.deepcopy(self.service.tasks.checkpoints(self.task['id'])['maintenance-reboot-evidence']);self.now+=2
        self.value['current_boot']='bbbbbbbb-1111-4111-8111-111111111111';self.save(self.observe());self.assertEqual(self.service.tasks.checkpoints(self.task['id'])['maintenance-reboot-evidence'],old)
    def test_forged_boot_result_wrong_original_or_stale_samples_cannot_be_saved(self):
        self.new_boot();report=self.observe()
        for kind in ('boot','original','stale'):
            bad=copy.deepcopy(report)
            if kind=='boot':bad['boots']['worker']['current_boot']=self.intent['expected_boot']
            elif kind=='original':bad['samples']['worker'][0]['receipt']['task_id']='f'*32
            else:self.now+=60
            with self.subTest(kind=kind),self.assertRaises(ValueError):self.save(bad)
            if kind=='stale':self.now-=60
        self.assertNotIn('maintenance-reboot-evidence',self.service.tasks.checkpoints(self.task['id']))
    def test_original_source_changed_before_save_cannot_publish_boot_confirmation(self):
        self.new_boot();report=self.observe();(self.root/'ssh/known_hosts').write_text('changed original trust')
        with self.assertRaises(ValueError):self.save(report)
        self.assertNotIn('maintenance-reboot-evidence',self.service.tasks.checkpoints(self.task['id']))
    def test_current_unreachable_state_does_not_erase_old_reboot_evidence_or_confirm_poweroff(self):
        self.new_boot();self.save(self.observe());old=copy.deepcopy(self.service.tasks.checkpoints(self.task['id'])['maintenance-reboot-evidence']);self.now+=2
        with patch.object(self.service.power_transport,'exchange',side_effect=subprocess.TimeoutExpired('fixture-status',2)):report=self.observe()
        self.assertFalse(report['power_confirmed']);self.assertEqual(report['boots']['worker']['status'],'unavailable');self.save(report);self.assertEqual(self.service.tasks.checkpoints(self.task['id'])['maintenance-reboot-evidence'],old);self.assertTrue(self.locks())
    def test_sql_reader_wait_cannot_publish_expired_boot_samples(self):
        self.new_boot();report=self.observe();blocker=sqlite3.connect(self.service.tasks.path);blocker.execute('BEGIN');blocker.execute('SELECT * FROM tasks').fetchall();started=threading.Event();errors=[]
        def save():
            started.set()
            try:self.save(report)
            except Exception as error:errors.append(error)
        thread=threading.Thread(target=save);thread.start()
        try:self.assertTrue(started.wait(2));time.sleep(.08);self.assertTrue(thread.is_alive());self.now+=40
        finally:blocker.rollback();blocker.close();thread.join(3)
        self.assertFalse(thread.is_alive());self.assertTrue(errors);self.assertNotIn('maintenance-reboot-evidence',self.service.tasks.checkpoints(self.task['id']));self.assertTrue(self.locks())
    def test_poweroff_request_with_stable_new_boot_only_reports_current_online(self):
        self.perform('cancel','uid:501');self.root_actions=['poweroff']
        with patch('time.time',side_effect=lambda:self.now):
            value=self.call(params=dict(action='poweroff',nodes=['worker'],registry_revision=1));self.assertTrue(value['ok'],value);self.plan=value['result'];self.task=self.service.maintenance_store.submit_maintenance('uid:501','poweroff-boots',{k:self.plan[k] for k in ('preview_id','plan_sha256','control_generation')},self.authority);self.perform()
        original=self.service.tasks.checkpoints(self.task['id'])['maintenance-intent:worker']['request']['params'];self.power_values[original['action_id']].update(phase='sent',current_boot=NEW_BOOT);self.now+=65;report=self.observe();self.assertFalse(report['power_confirmed']);self.assertEqual(report['boots']['worker']['status'],'online_after_poweroff');self.save(report);self.assertNotIn('maintenance-reboot-evidence',self.service.tasks.checkpoints(self.task['id']));self.assertTrue(self.locks())
