"""协调请求尚未到达Node时，完整原请求撤销仍封锁所有迟到安排。"""
import hashlib
import json
import unittest
from core.database import canonical
import test_node_power as fixture


class NodePowerCancelFenceTests(unittest.TestCase):
    setUp=fixture.NodePowerTests.setUp
    runner=fixture.NodePowerTests.runner
    save_policy=fixture.NodePowerTests.save_policy
    ref=fixture.NodePowerTests.ref
    call=fixture.NodePowerTests.call
    def test_complete_cancel_before_node_acceptance_blocks_late_schedule_after_closure(self):
        self.power['enabled']=False;self.node.policy['enabled']=False;self.root_policy['enabled']=False;self.save_policy()
        value=self.call('power.cancel',self.params);self.assertTrue(value['ok'],value);self.assertEqual(value['result']['phase'],'cancelled');self.assertTrue(value['result']['timer_stop_confirmed'])
        self.assertEqual(self.call(),value)
        with self.node.journal().connect() as db:
            self.assertEqual(db.execute('SELECT action_id,status FROM node_actions').fetchone()[:],('action-one','succeeded'));self.assertEqual(db.execute('SELECT COUNT(*) FROM power_cancellations').fetchone()[0],1)
        self.assertFalse(any(json.loads(kwargs['input'])['method']=='schedule' for _,kwargs in self.calls))
    def test_full_cancel_loss_reopens_same_node_fence_without_resending_schedule(self):
        original=self.tamper
        def lost(method,value):
            if method=='cancel':raise TimeoutError('Node撤销已到root，回执丢失')
            return original(method,value)
        self.tamper=lost;self.assertFalse(self.call('power.cancel',self.params)['ok']);self.tamper=original
        value=self.call('power.cancel',self.params);self.assertTrue(value['ok'],value)
        self.assertEqual(self.call('power.status',self.ref())['result']['phase'],'cancelled')
        self.assertEqual(self.call()['result']['phase'],'cancelled');self.assertFalse(any(args[0]=='/usr/bin/systemd-run' for args in self.os.calls))
    def test_unknown_reference_only_still_cannot_invent_or_close_an_original(self):
        self.assertFalse(self.call('power.cancel',self.ref())['ok']);self.assertEqual(self.calls,[])
    def test_full_cancel_cannot_rebind_another_task_action_or_boot(self):
        self.assertTrue(self.call('power.cancel',self.params)['ok']);count=len(self.calls)
        for change in [dict(task_id='other'),dict(action='poweroff'),dict(expected_boot='22222222-2222-4222-8222-222222222222')]:
            with self.subTest(change=change):self.assertFalse(self.call('power.cancel',dict(self.params,**change))['ok'])
        self.assertEqual(len(self.calls),count)
    def test_full_cancel_does_not_adopt_an_unrelated_existing_node_action(self):
        with self.node.journal().connect(write=True) as db:db.execute('INSERT INTO node_actions VALUES (?,?,?,NULL)',(self.params['action_id'],canonical(dict(kind='action',operation='stop')),'succeeded'))
        self.assertFalse(self.call('power.cancel',self.params)['ok']);self.assertEqual(self.calls,[])
    def test_wrong_scope_fields_and_unapproved_helper_never_create_a_fence(self):
        for change in [dict(node_id='other'),dict(generation='other'),dict(action='halt'),dict(command='shutdown')]:
            with self.subTest(change=change):self.assertFalse(self.call('power.cancel',dict(self.params,**change))['ok'])
        self.node.power_identity=lambda expected:dict(sha256='f'*64,device=1,inode=2)
        self.assertFalse(self.call('power.cancel',self.params)['ok']);self.assertEqual(self.calls,[])
        with self.node.journal().connect() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM node_actions').fetchone()[0],0)
    def test_unknown_same_named_root_timer_is_not_stopped_or_marked_settled(self):
        unit='spark-maint-'+hashlib.sha256(b'worker:action-one').hexdigest();self.os.timer=unit+'.timer'
        value=self.call('power.cancel',self.params);self.assertTrue(value['ok'],value);self.assertFalse(value['result']['timer_stop_confirmed'])
        with self.node.journal().connect() as db:self.assertEqual(db.execute('SELECT status FROM node_actions').fetchone()[0],'cancel_pending')
        self.assertFalse(any(args[1]=='stop' for args in self.os.calls));self.assertEqual(self.call()['result']['phase'],'cancelled')
        self.os.timer=None;self.assertTrue(self.call('power.cancel',self.params)['result']['timer_stop_confirmed'])
    def test_complete_cancel_of_known_arrangement_keeps_legacy_reference_compatible(self):
        self.assertTrue(self.call()['ok']);value=self.call('power.cancel',self.params);self.assertTrue(value['ok'],value)
        self.assertEqual(self.call('power.cancel',self.ref())['result'],value['result']);self.assertEqual(sum(args[0]=='/usr/bin/systemd-run' for args in self.os.calls),1)
