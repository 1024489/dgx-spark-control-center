"""收尾候选使用固定通道双读及当前来源，不发送节点写入。"""
import fcntl
import sqlite3
import threading
import unittest
from unittest.mock import patch
from controller.power_transport import fingerprint
from controller.node_client import load_control
import test_maintenance_boots as fixture


class CompletionSourceTests(unittest.TestCase):
    write=fixture.MaintenanceBootTests.write
    description=fixture.MaintenanceBootTests.description
    call=fixture.MaintenanceBootTests.call
    receipt=fixture.MaintenanceBootTests.receipt
    runner=fixture.MaintenanceBootTests.runner
    authority=fixture.MaintenanceBootTests.authority
    perform=fixture.MaintenanceBootTests.perform
    both=fixture.MaintenanceBootTests.both
    locks=fixture.MaintenanceBootTests.locks
    observe=fixture.MaintenanceBootTests.observe
    new_boot=fixture.MaintenanceBootTests.new_boot
    save=fixture.MaintenanceBootTests.save
    def setUp(self):
        fixture.MaintenanceBootTests.setUp(self);self.new_boot();self.save(self.observe())
        (self.root/'daemon.lock').touch(mode=0o600);self.daemon_lock=(self.root/'daemon.lock').open('r+');fcntl.flock(self.daemon_lock,fcntl.LOCK_EX|fcntl.LOCK_NB);self.addCleanup(self.daemon_lock.close)
    def preview(self):
        with patch('time.time',side_effect=lambda:self.now):return self.executor.preview_power_completion(self.task['id'],'worker','uid:501',daemon_lock=self.daemon_lock)
    def test_fixed_status_source_binds_candidate_without_writes(self):
        self.calls.clear();before=list(self.power_effects);value=self.preview()
        self.assertEqual(value['recovery_boot'],fixture.NEW_BOOT);self.assertEqual(value['control_sha256'],fingerprint(load_control(self.root)))
        self.assertEqual(value['transport_pin'],self.plan['nodes']['worker']['transport_pin']);self.assertFalse(value['execution_available'])
        self.assertEqual(self.power_effects,before);self.assertGreaterEqual(sum(request['method']=='power.status' for _,request,_ in self.calls),4)
        self.assertFalse(any(request['method'] in ('power.complete','power.schedule','power.cancel','action') for _,request,_ in self.calls));self.assertTrue(self.locks())
    def test_boot_changes_during_source_read_rejects_without_candidate(self):
        seen=[]
        def change(node,method):
            if method=='power.status':
                seen.append(True)
                if len(seen)==3:self.value['current_boot']='bbbbbbbb-1111-4111-8111-111111111111'
        self.after=change
        with self.assertRaises(ValueError):self.preview()
        with self.service.tasks.connect() as db:self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='maintenance_completion_previews'").fetchone())
    def test_connection_pin_changes_during_sampling_reject(self):
        seen=[]
        def change(node,method):
            if method=='power.status':
                seen.append(True)
                if len(seen)==3:(self.root/'ssh/known_hosts').write_text('changed')
        self.after=change
        with self.assertRaises(ValueError):self.preview()
        self.assertTrue(self.locks())
    def test_slow_node_read_does_not_hold_database_exclusive_lock(self):
        entered=threading.Event();release=threading.Event();seen=[];errors=[]
        def wait(node,method):
            if method=='power.status':
                seen.append(True)
                if len(seen)==3:
                    entered.set()
                    if not release.wait(5):raise RuntimeError('测试挂闸超时')
        self.after=wait
        def run():
            try:self.preview()
            except Exception as error:errors.append(error)
        thread=threading.Thread(target=run);thread.start();blocked=False
        try:
            self.assertTrue(entered.wait(3))
            try:
                with sqlite3.connect(self.service.tasks.path,timeout=.2) as db:db.execute('SELECT count(*) FROM tasks').fetchone()
            except sqlite3.OperationalError:blocked=True
        finally:release.set();thread.join(6)
        self.assertFalse(thread.is_alive());self.assertFalse(blocked,'节点读取期间不应独占协调数据库');self.assertFalse(errors)


if __name__=='__main__':unittest.main()
