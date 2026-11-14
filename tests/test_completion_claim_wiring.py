"""真实服务守卫下领取原收尾发送资格；所有节点均为夹具。"""
import threading
import unittest
from unittest.mock import patch
import test_completion_acceptance_wiring as fixture


class CompletionClaimWiringTests(unittest.TestCase):
    write=fixture.CompletionAcceptanceWiringTests.write
    description=fixture.CompletionAcceptanceWiringTests.description
    call=fixture.CompletionAcceptanceWiringTests.call
    receipt=fixture.CompletionAcceptanceWiringTests.receipt
    runner=fixture.CompletionAcceptanceWiringTests.runner
    authority=fixture.CompletionAcceptanceWiringTests.authority
    perform=fixture.CompletionAcceptanceWiringTests.perform
    both=fixture.CompletionAcceptanceWiringTests.both
    locks=fixture.CompletionAcceptanceWiringTests.locks
    observe=fixture.CompletionAcceptanceWiringTests.observe
    new_boot=fixture.CompletionAcceptanceWiringTests.new_boot
    save=fixture.CompletionAcceptanceWiringTests.save
    preview=fixture.CompletionAcceptanceWiringTests.preview
    accept=fixture.CompletionAcceptanceWiringTests.accept
    def setUp(self):
        fixture.CompletionAcceptanceWiringTests.setUp(self);self.accepted=self.accept();self.calls.clear()
    def claim(self):
        with patch('time.time',side_effect=lambda:self.now):return self.executor.claim_power_completion('uid:501','request-one')
    def state(self):
        with self.service.tasks.connect() as db:return db.execute('SELECT status FROM maintenance_completion_intents').fetchone()[0]
    def test_claim_checks_current_node_and_commits_sending_without_write(self):
        locks=list(self.locks());effects=list(self.power_effects);result=self.claim()
        self.assertEqual(result['status'],'sending');self.assertEqual(result['request'],self.accepted['request']);self.assertEqual(self.state(),'sending')
        self.assertEqual(self.locks(),locks);self.assertEqual(self.power_effects,effects)
        self.assertEqual(sum(request['method']=='power.status' for _,request,_ in self.calls),2)
        self.assertFalse(any(request['method'] in ('power.complete','power.schedule','power.cancel','action') for _,request,_ in self.calls))
        with self.assertRaises(ValueError):self.claim()
    def test_revocation_changed_boot_and_missing_guard_never_claim(self):
        self.value['current_boot']='bbbbbbbb-1111-4111-8111-111111111111'
        with self.assertRaises(ValueError):self.claim()
        self.value['current_boot']=fixture.fixture.fixture.NEW_BOOT;self.control['completion_recovery']=False;self.write('control.json',self.control)
        with self.assertRaises(ValueError):self.claim()
        self.control['completion_recovery']=True;self.write('control.json',self.control);self.service.recovery_control_guard=None
        with self.assertRaises(ValueError):self.claim()
        self.assertEqual(self.state(),'accepted');self.assertTrue(self.locks())
    def test_role_or_trust_change_during_node_sampling_rejects(self):
        def revoke(node,method):
            if method=='power.status':self.server.roles={501:'viewer'}
        self.after=revoke
        with self.assertRaises(ValueError):self.claim()
        self.assertEqual(self.state(),'accepted');self.server.roles={501:'admin'}
        def distrust(node,method):
            if method=='power.status':(self.root/'ssh/known_hosts').write_text('changed trust')
        self.after=distrust
        with self.assertRaises(ValueError):self.claim()
        self.assertEqual(self.state(),'accepted');self.assertTrue(self.locks())
    def test_repeated_claim_does_not_requery_node(self):
        self.claim();self.calls.clear()
        with self.assertRaises(ValueError):self.claim()
        self.assertFalse(any(request['method']=='power.status' for _,request,_ in self.calls))

    def test_concurrent_claim_only_one_success(self):
        barrier=threading.Barrier(2);results=[];exchange=self.service.power_transport.exchange
        def sample(node,request,spec,**kwargs):
            if request['method']=='power.status' and not getattr(threading.current_thread(),'sampled',False):
                threading.current_thread().sampled=True;barrier.wait(timeout=5)
            return exchange(node,request,spec,**kwargs)
        def run():
            try:results.append(self.executor.claim_power_completion('uid:501','request-one'))
            except Exception as error:results.append(error)
        with patch('time.time',side_effect=lambda:self.now),patch.object(self.service.power_transport,'exchange',side_effect=sample):
            threads=[threading.Thread(target=run) for _ in range(2)]
            for t in threads:t.start()
            for t in threads:t.join(8)
        self.assertTrue(all(not t.is_alive() for t in threads));self.assertEqual(sum(isinstance(v,dict) and v['status']=='sending' for v in results),1)
        self.assertEqual(sum(isinstance(v,ValueError) for v in results),1);self.assertEqual(self.state(),'sending');self.assertTrue(self.locks())

if __name__=='__main__':unittest.main()
