"""先撤销再受理的持久屏障；仅使用私有SQLite和合成系统调用。"""
import copy
import json
import threading
import unittest
from unittest.mock import patch
import test_power_worker as worker
import test_node_power as node_fixture
import test_power_helper_install as installation


class RootCancellationFenceTests(unittest.TestCase):
    setUp=worker.PowerWorkerTests.setUp
    queue=worker.PowerWorkerTests.queue
    reference=worker.PowerWorkerTests.reference
    arranged=worker.PowerWorkerTests.arranged
    power_calls=worker.PowerWorkerTests.power_calls
    def test_full_original_cancel_before_acceptance_blocks_all_late_replays(self):
        self.policy.update(enabled=False,expires_at=0,generation='closed-new-generation')
        cancelled=self.queue().cancel(self.params,caller_uid=501)
        self.assertEqual(cancelled['phase'],'cancelled');self.assertTrue(cancelled['timer_stop_confirmed'])
        self.assertEqual(self.queue().schedule(self.params,caller_uid=501),cancelled)
        self.wall+=60;self.mono+=60
        self.assertEqual(self.queue().fire('action-1')['phase'],'cancelled')
        self.assertFalse(any(args[0] in ('/usr/bin/systemd-run','/usr/sbin/shutdown') or args[1]=='stop' for args in self.os.calls))
    def test_unknown_reference_cannot_create_a_fence_or_rebind_original_parameters(self):
        with self.assertRaises(ValueError):self.queue().cancel(self.reference(),caller_uid=501)
        with self.assertRaises(ValueError):self.queue().cancel(self.params,caller_uid=502)
        value=self.queue().cancel(self.params,caller_uid=501)
        for change in (dict(action='poweroff'),dict(task_id='other'),dict(expected_boot=worker.NEXT_BOOT)):
            with self.subTest(change=change),self.assertRaises(ValueError):self.queue().cancel(dict(self.params,**change),caller_uid=501)
        self.assertEqual(self.queue().status(self.reference(),caller_uid=501),value)
    def test_crash_after_durable_fence_never_allows_a_late_arrangement(self):
        queue=self.queue()
        with patch.object(queue,'timer_state',side_effect=SystemExit('持久撤销后的合成退出')):
            with self.assertRaises(SystemExit):queue.cancel(self.params,caller_uid=501)
        value=self.queue().schedule(self.params,caller_uid=501)
        self.assertEqual(value['phase'],'cancelled');self.assertFalse(value['timer_stop_confirmed'])
        self.assertTrue(self.queue().cancel(self.params,caller_uid=501)['timer_stop_confirmed'])
        self.assertFalse(any(args[0]=='/usr/bin/systemd-run' for args in self.os.calls))
    def test_unknown_same_named_timer_is_never_stopped_or_claimed_owned(self):
        import hashlib
        self.os.timer='spark-maint-'+hashlib.sha256(b'worker:action-1').hexdigest()+'.timer'
        for _ in range(2):
            value=self.queue().cancel(self.params,caller_uid=501)
            self.assertEqual(value['phase'],'cancelled');self.assertFalse(value['timer_stop_confirmed'])
        self.assertFalse(any(args[1]=='stop' for args in self.os.calls))
        self.os.timer=None
        self.assertTrue(self.queue().cancel(self.params,caller_uid=501)['timer_stop_confirmed'])
    def test_known_cancelled_timer_stop_can_be_retried_after_original_window(self):
        self.arranged();self.os.fail='systemctl';value=self.queue().cancel(self.reference(),caller_uid=501)
        self.assertEqual(value['phase'],'cancelled');self.assertFalse(value['timer_stop_confirmed'])
        self.os.fail=None;self.wall+=70;self.mono+=70
        value=self.queue().cancel(self.params,caller_uid=501);self.assertTrue(value['timer_stop_confirmed'])
        self.assertEqual(self.queue().fire('action-1')['phase'],'cancelled');self.assertEqual(self.power_calls(),[])
        self.assertEqual(sum(args[0]=='/usr/bin/systemd-run' for args in self.os.calls),1)
    def test_cancelled_old_boot_never_stops_new_boot_same_named_timer(self):
        self.arranged();self.os.fail='systemctl';self.assertFalse(self.queue().cancel(self.reference(),caller_uid=501)['timer_stop_confirmed'])
        self.os.fail=None;self.boot=worker.NEXT_BOOT;before=len(self.os.calls)
        value=self.queue().cancel(self.params,caller_uid=501)
        self.assertFalse(value['timer_stop_confirmed']);self.assertFalse(any(args[1]=='stop' for args in self.os.calls[before:]))
    def test_cancel_wins_real_lock_race_and_late_schedule_reads_original_fence(self):
        entered,release=threading.Event(),threading.Event();values=[];errors=[]
        def hook(args):
            if args[:2]==['/usr/bin/systemctl','show']:
                entered.set()
                if not release.wait(3):raise AssertionError('取消回读未被测试释放')
        self.os.hook=hook
        def cancel():
            try:values.append(self.queue().cancel(self.params,caller_uid=501))
            except BaseException as error:errors.append(error)
        thread=threading.Thread(target=cancel);thread.start()
        try:
            self.assertTrue(entered.wait(2))
            with self.assertRaises(ValueError):self.queue().schedule(self.params,caller_uid=501)
        finally:release.set();thread.join(3)
        self.assertFalse(thread.is_alive());self.assertEqual(errors,[])
        self.assertEqual(self.queue().schedule(self.params,caller_uid=501),values[0]);self.assertEqual(values[0]['phase'],'cancelled')
        self.assertFalse(any(args[0]=='/usr/bin/systemd-run' for args in self.os.calls))
    def test_already_rejected_original_is_safe_to_close_without_timer_stop(self):
        self.arranged();self.wall+=60;self.mono+=60;self.policy['enabled']=False
        rejected=self.queue().fire('action-1');self.assertEqual(rejected['phase'],'rejected');count=len(self.os.calls)
        self.assertEqual(self.queue().cancel(self.params,caller_uid=501),rejected);self.assertEqual(len(self.os.calls),count)


class NodeCancellationFenceTests(unittest.TestCase):
    setUp=node_fixture.NodePowerTests.setUp
    runner=node_fixture.NodePowerTests.runner
    save_policy=node_fixture.NodePowerTests.save_policy
    call=node_fixture.NodePowerTests.call
    ref=node_fixture.NodePowerTests.ref
    def unsent_intent(self):
        def change(method):
            if method=='describe' and len(self.calls)==2:self.node_state['idle']=False
        self.after=change;self.assertFalse(self.call()['ok']);self.after=lambda _:None
        self.assertFalse(any(json.loads(k['input'])['method']=='schedule' for _,k in self.calls))
    def test_unsent_node_intent_can_cancel_after_all_write_gates_close(self):
        self.unsent_intent();self.power['enabled']=False;self.node.policy['enabled']=False;self.root_policy['enabled']=False;self.save_policy()
        value=self.call('power.cancel',self.ref());self.assertTrue(value['ok'],value);self.assertEqual(value['result']['phase'],'cancelled');self.assertTrue(value['result']['timer_stop_confirmed'])
        with self.node.journal().connect() as db:
            self.assertEqual(db.execute('SELECT status FROM node_actions').fetchone()[0],'succeeded');self.assertEqual(db.execute('SELECT COUNT(*) FROM power_cancellations').fetchone()[0],1)
        self.assertEqual(self.root_queue.schedule(self.params,caller_uid=__import__('os').getuid())['phase'],'cancelled')
        self.assertFalse(any(args[0]=='/usr/bin/systemd-run' for args in self.os.calls))
    def test_lost_cancel_reply_reopens_same_reference_without_new_power_request(self):
        self.unsent_intent();original=self.tamper
        def lost(method,value):
            if method=='cancel':raise TimeoutError('原撤销已持久但回执丢失')
            return original(method,value)
        self.tamper=lost;self.assertFalse(self.call('power.cancel',self.ref())['ok']);self.tamper=original
        self.assertEqual(self.call('power.status',self.ref())['result']['phase'],'cancelled')
        self.assertEqual(self.call('power.cancel',self.ref())['result']['phase'],'cancelled')
        self.assertFalse(any(json.loads(k['input'])['method']=='schedule' for _,k in self.calls))
    def test_original_cancelled_but_unconfirmed_stop_is_retained_then_recovered(self):
        self.assertTrue(self.call()['ok']);self.os.fail='systemctl'
        first=self.call('power.cancel',self.ref());self.assertTrue(first['ok'],first);self.assertFalse(first['result']['timer_stop_confirmed'])
        with self.node.journal().connect() as db:self.assertEqual(db.execute('SELECT status FROM node_actions').fetchone()[0],'running')
        self.os.fail=None;self.now+=70;self.mono+=70
        second=self.call('power.cancel',self.ref());self.assertTrue(second['ok'],second);self.assertTrue(second['result']['timer_stop_confirmed'])
        with self.node.journal().connect() as db:self.assertEqual(db.execute('SELECT status FROM node_actions').fetchone()[0],'succeeded')
        self.assertEqual(sum(json.loads(k['input'])['method']=='schedule' for _,k in self.calls),1)


class CancellationFenceInstallationTests(unittest.TestCase):
    def fixture(self):
        fixture=installation.PowerHelperInstallTests();fixture.setUp();self.addCleanup(fixture.doCleanups)
        fixture.install();fixture.seed();fixture.calls.clear();return fixture
    def active_units(self,fixture,hook=lambda:None):
        stopped=set();run=fixture.run_command
        def runner(args,**kwargs):
            if args[:2]==['/usr/bin/systemctl','show']:
                fixture.calls.append(args);hook();inactive=args[-1] in stopped
                text='Id='+args[-1]+'\nLoadState=loaded\nActiveState='+('inactive' if inactive else 'active')+'\nTransient=yes\n'
                if args[-1].endswith('.service'):text+='MainPID='+('0' if inactive else '42')+'\n'
                return __import__('subprocess').CompletedProcess(args,0,text,'')
            if args[:2]==['/usr/bin/systemctl','stop']:stopped.add(args[-1])
            return run(args,**kwargs)
        return runner,stopped
    def test_installer_never_claims_current_units_from_previous_boot_history(self):
        fixture=self.fixture();installer=fixture.installer();installer.boot_id=lambda:worker.NEXT_BOOT
        installer.runner,stopped=self.active_units(fixture)
        installer.uninstall();self.assertEqual(stopped,set());self.assertFalse(any(args[0]=='/usr/bin/systemctl' for args in fixture.calls))
    def test_installer_rechecks_boot_after_blocking_unit_read_before_stopping(self):
        fixture=self.fixture();installer=fixture.installer();boot=[worker.BOOT];installer.boot_id=lambda:boot[0]
        installer.runner,stopped=self.active_units(fixture,lambda:boot.__setitem__(0,worker.NEXT_BOOT));before=fixture.snapshot()
        with self.assertRaises(ValueError):installer.uninstall()
        self.assertEqual(stopped,set());self.assertEqual(fixture.snapshot(),before)
    def test_installer_unknown_boot_fails_without_stopping_history_units(self):
        fixture=self.fixture();installer=fixture.installer();installer.boot_id=lambda:'unknown';before=fixture.snapshot()
        with self.assertRaises(ValueError):installer.uninstall()
        self.assertEqual(fixture.snapshot(),before);self.assertFalse(any(args[1]=='stop' for args in fixture.calls))
    def test_unsubmitted_fence_does_not_give_installer_ownership_of_same_named_units(self):
        fixture=installation.PowerHelperInstallTests();fixture.setUp();self.addCleanup(fixture.doCleanups)
        fixture.install();database=fixture.seed();metadata=json.loads(fixture.paths()['manifest'].read_text())
        import sqlite3
        with sqlite3.connect(database) as db:
            db.execute('CREATE TABLE IF NOT EXISTS power_cancel_fences(action_id TEXT PRIMARY KEY REFERENCES power_actions(action_id))')
            db.execute("INSERT INTO power_cancel_fences VALUES ('action-1')")
        before=database.read_bytes();fixture.calls.clear()
        self.assertEqual(fixture.installer().idle(metadata),[])
        fixture.installer().uninstall()
        self.assertFalse(any(args[0]=='/usr/bin/systemctl' for args in fixture.calls));self.assertEqual(database.read_bytes(),before)
