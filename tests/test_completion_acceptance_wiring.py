"""收尾受理通过真实服务守卫和隔离节点观察，不发送电源写入。"""
import unittest
from unittest.mock import patch
import test_maintenance_completion_source as fixture
from controller.daemon import ControllerServer


class CompletionAcceptanceWiringTests(unittest.TestCase):
    write=fixture.CompletionSourceTests.write
    description=fixture.CompletionSourceTests.description
    call=fixture.CompletionSourceTests.call
    receipt=fixture.CompletionSourceTests.receipt
    runner=fixture.CompletionSourceTests.runner
    authority=fixture.CompletionSourceTests.authority
    perform=fixture.CompletionSourceTests.perform
    both=fixture.CompletionSourceTests.both
    locks=fixture.CompletionSourceTests.locks
    observe=fixture.CompletionSourceTests.observe
    new_boot=fixture.CompletionSourceTests.new_boot
    save=fixture.CompletionSourceTests.save
    preview=fixture.CompletionSourceTests.preview
    def setUp(self):
        fixture.CompletionSourceTests.setUp(self)
        self.control.update(enabled=True,power_maintenance=False,completion_recovery=True);self.write('control.json',self.control)
        self.candidate=self.preview();self.daemon_lock.close()
        self.server=ControllerServer(self.root,self.service);self.addCleanup(self.server.lock.close);self.addCleanup(self.server.server.server_close)
        self.server.roles={501:'admin'};self.service.maintenance_health=lambda:dict(alive=True,status='ready')
    def accept(self):
        with patch('time.time',side_effect=lambda:self.now):
            return self.executor.accept_power_completion('uid:501','request-one',self.candidate['preview_id'],self.candidate['plan_sha256'])
    def test_accepts_original_after_double_status_using_real_guard_without_writes(self):
        before=list(self.locks());self.calls.clear();effects=list(self.power_effects)
        value=self.accept();self.assertEqual(value['status'],'accepted');self.assertEqual(self.locks(),before);self.assertEqual(self.power_effects,effects)
        self.assertEqual(sum(request['method']=='power.status' for _,request,_ in self.calls),2)
        self.assertFalse(any(request['method'] in ('power.complete','power.schedule','power.cancel','action') for _,request,_ in self.calls))
    def test_changed_boot_or_revoked_role_rejects_without_intent(self):
        self.value['current_boot']='bbbbbbbb-1111-4111-8111-111111111111'
        with self.assertRaises(ValueError):self.accept()
        self.value['current_boot']=fixture.fixture.NEW_BOOT;self.server.roles={501:'viewer'}
        with self.assertRaises(ValueError):self.accept()
        with self.service.tasks.connect() as db:self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='maintenance_completion_intents'").fetchone())
        self.assertTrue(self.locks())
    def test_same_key_returns_original_even_after_gate_closes_and_node_is_unavailable(self):
        first=self.accept();self.control['completion_recovery']=False;self.write('control.json',self.control)
        with patch.object(self.service.power_transport,'exchange',side_effect=OSError('offline')):
            self.assertEqual(self.accept(),first)
    def test_boot_changed_between_status_reads_rejects(self):
        seen=[]
        def change(node,method):
            if method=='power.status':
                seen.append(True)
                if len(seen)==1:self.value['current_boot']='bbbbbbbb-1111-4111-8111-111111111111'
        self.after=change
        with self.assertRaises(ValueError):self.accept()
        self.assertTrue(self.locks())
    def test_role_revocation_during_status_read_rejects(self):
        def revoke(node,method):
            if method=='power.status':self.server.roles={501:'viewer'}
        self.after=revoke
        with self.assertRaises(ValueError):self.accept()
        with self.service.tasks.connect() as db:self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='maintenance_completion_intents'").fetchone())
    def test_concurrent_retry_finds_original_if_status_fails_after_other_accepts(self):
        import threading
        entered=threading.Event();release=threading.Event();results=[];exchange=self.service.power_transport.exchange
        def blocked(*args,**kwargs):
            if threading.current_thread().name=='retry':
                entered.set()
                if not release.wait(5):raise RuntimeError('隔离并发测试超时')
                raise OSError('模拟节点断线')
            return exchange(*args,**kwargs)
        def retry():
            try:results.append(self.accept())
            except Exception as error:results.append(error)
        with patch.object(self.service.power_transport,'exchange',side_effect=blocked):
            thread=threading.Thread(target=retry,name='retry');thread.start()
            try:
                self.assertTrue(entered.wait(3));first=self.accept()
            finally:release.set();thread.join(6)
        self.assertFalse(thread.is_alive());self.assertEqual(results,[first]);self.assertTrue(self.locks())

    def test_original_key_cannot_be_reused_with_different_digest(self):
        self.accept()
        with self.assertRaises(ValueError):self.executor.accept_power_completion('uid:501','request-one',self.candidate['preview_id'],'f'*64)
    def test_node_sampling_does_not_hold_database_or_configuration_locks(self):
        import fcntl,os,sqlite3
        def check(node,method):
            if method!='power.status':return
            with sqlite3.connect(self.service.tasks.path,timeout=.2) as db:db.execute('BEGIN IMMEDIATE');db.rollback()
            for name in ('control-setup.lock','reader-setup.lock'):
                fd=os.open(self.root/name,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
                try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB);fcntl.flock(fd,fcntl.LOCK_UN)
                finally:os.close(fd)
        self.after=check;self.assertEqual(self.accept()['status'],'accepted')

    def test_server_guard_is_required_before_node_observation(self):
        self.service.recovery_control_guard=None;self.calls.clear()
        with self.assertRaises(ValueError):self.accept()
        self.assertFalse(any(request['method']=='power.status' for _,request,_ in self.calls))

if __name__=='__main__':unittest.main()
