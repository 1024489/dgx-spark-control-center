"""新boot后显式关闭原Node电源保护；Root和系统命令均为夹具。"""
import copy
import json
import sqlite3
import threading
import time
import unittest
from unittest.mock import patch
from agents import power_control
from agents.runtime_control import operation_lock
import test_node_power as fixture


class NodePowerCompletionTests(unittest.TestCase):
    save_policy=fixture.NodePowerTests.save_policy
    ref=fixture.NodePowerTests.ref
    call=fixture.NodePowerTests.call
    runner=fixture.NodePowerTests.runner
    def setUp(self):
        fixture.NodePowerTests.setUp(self);self.boot=fixture.BOOT;self.root_queue.boot_id=lambda:self.boot;self.assertTrue(self.call()['ok'])
        self.completion=dict(self.ref(),recovery_id='c'*32,recovery_boot=fixture.NEXT_BOOT)
    def sent(self):
        self.now+=60;self.mono+=60;self.assertEqual(self.root_queue.fire(self.params['action_id'])['phase'],'sent');self.boot=fixture.NEXT_BOOT;self.node_state['boot_id']=self.boot
    def complete(self,params=None):return self.call('power.complete',self.completion if params is None else params)
    def completed_rows(self):
        with self.node.journal().connect() as db:return db.execute('SELECT COUNT(*) FROM power_completions').fetchone()[0]
    def test_node_capabilities_advertise_cancel_completion_fence_protocol(self):
        caps=self.call('capabilities',{})['result']
        self.assertIs(type(caps['power_completion_cancel_fence']),int)
        self.assertEqual(caps['power_completion_cancel_fence'],1)

    def test_node_does_not_claim_fence_if_power_module_has_no_capability(self):
        with patch.object(power_control,'POWER_COMPLETION_CANCEL_FENCE',None):
            self.assertIsNone(self.call('capabilities',{})['result']['power_completion_cancel_fence'])
        with patch.object(power_control,'POWER_COMPLETION_CANCEL_FENCE',True):
            self.assertIsNone(self.call('capabilities',{})['result']['power_completion_cancel_fence'])

    def test_new_boot_completion_closes_only_original_interlock_and_late_status_keeps_it_closed(self):
        self.sent()
        with self.assertRaises(ValueError):
            with operation_lock(self.node):pass
        before=copy.deepcopy(self.os.calls);value=self.complete();self.assertTrue(value['ok'],value);value=value['result'];self.assertTrue(value['interlock_released']);self.assertEqual(value['scope'],'power_interlock_release');self.assertEqual(value['recovery_boot'],fixture.NEXT_BOOT)
        self.assertFalse(value['services_restored']);self.assertFalse(value['power_confirmed']);self.assertFalse(value['business_verified']);self.assertEqual(self.os.calls,before)
        self.assertTrue(self.call('power.status',self.ref())['ok'])
        with self.node.journal().connect() as db:self.assertEqual(db.execute('SELECT status FROM node_actions WHERE action_id=?',(self.params['action_id'],)).fetchone()[0],'succeeded')
        with operation_lock(self.node):pass
    def test_original_boot_arranged_cancelled_or_unconfirmed_cannot_release_new_boot_guard(self):
        self.assertFalse(self.complete()['ok']);self.sent()
        for phase in ('arranged','cancelled','unconfirmed'):
            with self.root_queue.journal() as db:self.root_queue.phase(db,self.params['action_id'],phase)
            with self.subTest(phase=phase):self.assertFalse(self.complete()['ok'])
        self.assertEqual(self.completed_rows(),0)
    def test_same_request_after_closure_is_cached_and_query_returns_same_marker(self):
        self.sent();value=self.complete();self.assertTrue(value['ok'],value);self.node.policy['enabled']=False;self.power['enabled']=False;self.save_policy();self.root_policy['enabled']=False
        before=len(self.calls);self.assertEqual(self.complete(),value);status=self.call('power.completion',self.ref());self.assertTrue(status['ok'],status);self.assertEqual(status['result']['completion'],value['result']);self.assertEqual(len(self.calls),before)
    def test_recorded_cancel_fence_blocks_completion_even_if_root_cancel_fails(self):
        self.sent();original=power_control.root_call
        def fail_cancel(node,method,params):
            if method=='cancel':raise OSError('模拟原取消结果丢失')
            return original(node,method,params)
        with patch.object(power_control,'root_call',side_effect=fail_cancel):
            self.assertFalse(self.call('power.cancel',self.params)['ok'])
        with self.node.journal().connect() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM power_cancellations WHERE action_id=?',(self.params['action_id'],)).fetchone()[0],1)
        self.assertFalse(self.complete()['ok']);self.assertEqual(self.completed_rows(),0)
    def test_completion_fence_blocks_late_original_cancel_before_root_call(self):
        self.sent();self.assertTrue(self.complete()['ok']);before=len(self.calls)
        self.assertFalse(self.call('power.cancel',self.params)['ok']);self.assertEqual(len(self.calls),before)
        self.assertEqual(self.completed_rows(),1)

    def test_missing_completion_table_cannot_hide_completed_action_from_cancel(self):
        self.sent();self.assertTrue(self.complete()['ok'])
        with self.node.journal().connect(write=True) as db:db.execute('DROP TABLE power_completions')
        before=len(self.calls);self.assertFalse(self.call('power.cancel',self.params)['ok']);self.assertEqual(len(self.calls),before)

    def test_missing_completion_cannot_be_recreated_or_rebound(self):
        self.sent();self.assertTrue(self.complete()['ok'])
        with self.node.journal().connect(write=True) as db:db.execute('DROP TABLE power_completions')
        before=len(self.calls)
        for params in (self.completion,dict(self.completion,recovery_id='d'*32)):
            with self.subTest(params=params):self.assertFalse(self.complete(params)['ok'])
        self.assertEqual(len(self.calls),before);self.assertEqual(self.completed_rows(),0)

    def test_missing_completion_cannot_be_hidden_by_status_read_before_cancel(self):
        self.sent();self.assertTrue(self.complete()['ok'])
        with self.node.journal().connect(write=True) as db:db.execute('DROP TABLE power_completions')
        self.assertFalse(self.call('power.status',self.ref())['ok'])
        before=len(self.calls);self.assertFalse(self.call('power.cancel',self.params)['ok']);self.assertEqual(len(self.calls),before)
    def test_lost_cancellation_table_cannot_erase_unconfirmed_cancel_intent(self):
        self.sent();original=power_control.root_call
        def fail_cancel(node,method,params):
            if method=='cancel':raise OSError('模拟原取消回执丢失')
            return original(node,method,params)
        with patch.object(power_control,'root_call',side_effect=fail_cancel):self.assertFalse(self.call('power.cancel',self.params)['ok'])
        with self.node.journal().connect(write=True) as db:db.execute('DROP TABLE power_cancellations')
        self.call('power.status',self.ref())
        self.assertFalse(self.complete()['ok']);self.assertEqual(self.completed_rows(),0)

    def test_completed_replay_rejects_completion_view_even_if_marker_matches(self):
        self.sent();self.assertTrue(self.complete()['ok'])
        with self.node.journal().connect(write=True) as db:
            db.execute('CREATE TABLE completion_shadow AS SELECT * FROM power_completions')
            db.execute('DROP TABLE power_completions');db.execute('CREATE VIEW power_completions AS SELECT * FROM completion_shadow')
        before=len(self.calls);self.assertFalse(self.complete()['ok']);self.assertEqual(len(self.calls),before)

    def test_bad_completion_record_cannot_mark_running_power_as_settled(self):
        with self.node.journal().connect(write=True) as db:
            db.execute('INSERT INTO power_completions VALUES (?,?,?)',(self.params['action_id'],json.dumps(self.completion),json.dumps({'recovery_id':'wrong'})))
        self.assertFalse(self.call('power.status',self.ref())['ok']);self.assertFalse(self.call('power.completion',self.ref())['ok'])
        with self.node.journal().connect() as db:self.assertEqual(db.execute('SELECT status FROM node_actions WHERE action_id=?',(self.params['action_id'],)).fetchone()[0],'running')
        with self.assertRaises(ValueError):
            with operation_lock(self.node):pass

    def test_completion_view_cannot_mark_running_power_as_settled(self):
        with self.node.journal().connect(write=True) as db:
            db.execute('DROP TABLE power_completions');db.execute('CREATE VIEW power_completions AS SELECT action_id FROM node_actions')
        self.assertFalse(self.call('power.status',self.ref())['ok'])
        with self.node.journal().connect() as db:self.assertEqual(db.execute('SELECT status FROM node_actions WHERE action_id=?',(self.params['action_id'],)).fetchone()[0],'running')
        with self.assertRaises(ValueError):
            with operation_lock(self.node):pass

    def test_replaced_completion_table_cannot_hide_completed_action_from_cancel(self):
        self.sent();self.assertTrue(self.complete()['ok'])
        with self.node.journal().connect(write=True) as db:
            db.execute('DROP TABLE power_completions');db.execute('CREATE VIEW power_completions AS SELECT action_id FROM node_actions WHERE 0')
        before=len(self.calls);self.assertFalse(self.call('power.cancel',self.params)['ok']);self.assertEqual(len(self.calls),before)

    def test_concurrent_cancel_holds_node_lock_and_fences_later_completion(self):
        self.sent();entered=threading.Event();release=threading.Event();results=[];original=power_control.root_call
        def slow_cancel(node,method,params):
            if method=='cancel':
                entered.set()
                if not release.wait(3):raise RuntimeError('隔离线程未继续')
                raise OSError('模拟原取消回执丢失')
            return original(node,method,params)
        with patch.object(power_control,'root_call',side_effect=slow_cancel):
            thread=threading.Thread(target=lambda:results.append(self.call('power.cancel',self.params)));thread.start()
            try:self.assertTrue(entered.wait(2));self.assertFalse(self.complete()['ok'])
            finally:release.set();thread.join(4)
        self.assertFalse(thread.is_alive());self.assertFalse(results[0]['ok']);self.assertFalse(self.complete()['ok']);self.assertEqual(self.completed_rows(),0)
    def test_concurrent_completion_holds_node_lock_and_fences_later_cancel(self):
        self.sent();entered=threading.Event();release=threading.Event();results=[];original=power_control.root_call
        def slow_status(node,method,params):
            if method=='status' and not entered.is_set():
                entered.set()
                if not release.wait(3):raise RuntimeError('隔离线程未继续')
            return original(node,method,params)
        with patch.object(power_control,'root_call',side_effect=slow_status):
            thread=threading.Thread(target=lambda:results.append(self.complete()));thread.start()
            try:self.assertTrue(entered.wait(2));self.assertFalse(self.call('power.cancel',self.params)['ok'])
            finally:release.set();thread.join(4)
        self.assertFalse(thread.is_alive());self.assertTrue(results[0]['ok']);before=len(self.calls)
        self.assertFalse(self.call('power.cancel',self.params)['ok']);self.assertEqual(len(self.calls),before)

    def test_original_completion_cannot_be_rebound_to_another_recovery_request(self):
        self.sent();self.assertTrue(self.complete()['ok'])
        for changes in (dict(recovery_id='d'*32),dict(recovery_boot=fixture.BOOT),dict(task_id='other'),dict(command='start')):
            with self.subTest(changes=changes):self.assertFalse(self.complete(dict(self.completion,**changes))['ok'])
        self.assertEqual(self.completed_rows(),1)
    def test_live_writer_policy_and_current_boot_are_required_before_first_release(self):
        self.sent();self.node.policy['enabled']=False;self.save_policy();self.assertFalse(self.complete()['ok']);self.node.policy['enabled']=True;self.save_policy();self.node_state['boot_id']=fixture.BOOT;self.assertFalse(self.complete()['ok']);self.assertEqual(self.completed_rows(),0)
    def test_sql_reader_wait_rechecks_current_boot_before_publishing_marker(self):
        self.sent();blocker=sqlite3.connect(self.state_dir/'actions.sqlite');blocker.execute('BEGIN');blocker.execute('SELECT * FROM node_actions').fetchall();entered=threading.Event();results=[];calls=[]
        def after(method):
            if method=='status':
                calls.append(1)
                if len(calls)==2:entered.set()
        self.after=after;thread=threading.Thread(target=lambda:results.append(self.complete()));thread.start()
        try:self.assertTrue(entered.wait(2));thread.join(.06);self.assertTrue(thread.is_alive());self.node_state['boot_id']=fixture.BOOT
        finally:blocker.rollback();blocker.close();thread.join(3)
        self.assertFalse(thread.is_alive());self.assertFalse(results[0]['ok']);self.assertEqual(self.completed_rows(),0)
    def assert_last_sample_cannot_publish_after(self,mutate):
        self.sent();count=[]
        def state():
            count.append(1)
            if len(count)==2:mutate()
            return dict(self.node_state)
        self.node.power_state=state;self.assertFalse(self.complete()['ok']);self.assertEqual(self.completed_rows(),0)
        with self.node.journal().connect() as db:self.assertEqual(db.execute('SELECT status FROM node_actions WHERE action_id=?',(self.params['action_id'],)).fetchone()[0],'running')
    def test_final_status_wait_cannot_outlive_enabled_revocation(self):
        def revoke():self.node.policy['enabled']=False;self.save_policy()
        self.assert_last_sample_cannot_publish_after(revoke)
    def test_final_status_wait_cannot_outlive_writer_handoff(self):
        def handoff():
            path=self.state_dir/'writer.json';value=json.loads(path.read_text());value['owner']='handoff';path.write_text(json.dumps(value))
        self.assert_last_sample_cannot_publish_after(handoff)
    def test_final_status_wait_cannot_outlive_original_helper_identity(self):
        def replace():self.node.power_identity=lambda expected:dict(sha256=self.sha,device=1,inode=3)
        self.assert_last_sample_cannot_publish_after(replace)
