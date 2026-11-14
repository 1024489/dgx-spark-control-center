"""协调固定通道对接真实Node实现；Root和系统调用均为隔离夹具。"""
import json
import subprocess
import unittest
from unittest.mock import patch
from controller.errors import UnconfirmedNodeAction
import test_completion_dispatch as fixture
import test_node_power as node_fixture


class CompletionDispatchNodeIntegrationTests(unittest.TestCase):
    write=fixture.CompletionDispatchTests.write
    description=fixture.CompletionDispatchTests.description
    call=fixture.CompletionDispatchTests.call
    receipt=fixture.CompletionDispatchTests.receipt
    authority=fixture.CompletionDispatchTests.authority
    perform=fixture.CompletionDispatchTests.perform
    both=fixture.CompletionDispatchTests.both
    locks=fixture.CompletionDispatchTests.locks
    observe=fixture.CompletionDispatchTests.observe
    new_boot=fixture.CompletionDispatchTests.new_boot
    save=fixture.CompletionDispatchTests.save
    preview=fixture.CompletionDispatchTests.preview
    accept=fixture.CompletionDispatchTests.accept
    runner=fixture.CompletionDispatchTests.runner
    send=fixture.CompletionDispatchTests.send
    readback=fixture.CompletionDispatchTests.readback
    calls_for=fixture.CompletionDispatchTests.calls_for
    def setUp(self):
        fixture.CompletionDispatchTests.setUp(self)
        self.node_case=node_fixture.NodePowerTests();self.node_case.setUp();self.addCleanup(self.node_case.doCleanups)
        n=self.node_case;n.params=dict(self.intent);current=[self.intent['expected_boot']]
        n.root_queue.boot_id=lambda:current[0];n.node_state['boot_id']=current[0]
        scheduled=n.call();self.assertTrue(scheduled['ok'],scheduled)
        n.now+=65;n.mono+=65;self.assertEqual(n.root_queue.fire(n.params['action_id'])['phase'],'sent')
        current[0]=self.candidate['recovery_boot'];n.node_state['boot_id']=current[0]
    def test_original_send_and_query_use_real_node_journal_with_fixture_root(self):
        original=self.service.power_transport.runner;n=self.node_case;methods=[]
        def runner(command,**kwargs):
            request=json.loads(kwargs['input']);method=request['method']
            if method in ('power.complete','power.completion'):
                methods.append(method);response=n.node.handle(request)
                return subprocess.CompletedProcess(command,0,json.dumps(response),'')
            return original(command,**kwargs)
        before=list(self.locks())
        with patch.object(self.service.power_transport,'runner',side_effect=runner):result=self.send()
        self.assertEqual(methods,['power.complete','power.completion']);self.assertEqual(result['state'],'confirmed')
        self.assertEqual(result['receipt']['recovery_id'],self.accepted['id']);self.assertEqual(result['receipt']['recovery_boot'],self.candidate['recovery_boot'])
        self.assertEqual(self.service.tasks.checkpoints(self.task['id'])['maintenance-completion:worker'],result['receipt']);self.assertEqual(self.locks(),before)
        with n.node.journal().connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM power_completions').fetchone()[0],1)
            self.assertEqual(db.execute('SELECT status FROM node_actions WHERE action_id=?',(self.intent['action_id'],)).fetchone()[0],'succeeded')
        self.assertFalse(result['services_restored']);self.assertFalse(result['business_verified'])

    def test_real_node_commits_before_lost_reply_and_query_recovers_without_resend(self):
        original=self.service.power_transport.runner;n=self.node_case;methods=[]
        def runner(command,**kwargs):
            request=json.loads(kwargs['input']);method=request['method']
            if method in ('power.complete','power.completion'):
                methods.append(method);response=n.node.handle(request)
                if method=='power.complete':
                    self.assertTrue(response['ok']);raise subprocess.TimeoutExpired(command,kwargs['timeout'])
                return subprocess.CompletedProcess(command,0,json.dumps(response),'')
            return original(command,**kwargs)
        with patch.object(self.service.power_transport,'runner',side_effect=runner):
            with self.assertRaises(UnconfirmedNodeAction):self.send()
            self.control['completion_recovery']=False;self.write('control.json',self.control)
            result=self.readback()
        self.assertEqual(methods,['power.complete','power.completion']);self.assertEqual(result['state'],'confirmed')
        self.assertEqual(result['receipt']['recovery_id'],self.accepted['id']);self.assertTrue(self.locks())
        with n.node.journal().connect() as db:self.assertEqual(db.execute('SELECT count(*) FROM power_completions').fetchone()[0],1)

if __name__=='__main__':unittest.main()
