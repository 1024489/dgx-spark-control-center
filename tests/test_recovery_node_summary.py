"""父任务快照、当前节点启动身份与联锁结果只读汇总。"""
import copy
import unittest
from unittest.mock import patch
import test_recovery_original_snapshot as fixture

class RecoveryNodeSummaryTests(unittest.TestCase):
    def setUp(self):
        self.f=fixture.RecoveryOriginalSnapshotTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.calls=[];self.after=lambda node:None
    def interlocks(self,node,task,boot,actions):
        self.calls.append((node,task,boot,copy.deepcopy(actions)));self.after(node)
        return dict(source=dict(node_id=node,transport_pin='f'*64,component_version='0.16.0',component_digest='e'*64,control_sha256='d'*64,generation='owner-one'),evidence=dict(node_id=node,current_boot=boot,execution_available=False,services_restored=False,business_verified=False))
    def inspect(self):
        with patch.object(self.f.f.service.fleet,'collect',side_effect=lambda nodes,**kwargs:self.f.f.reader.collect(nodes)),patch.object(self.f.executor.transport,'recovery_interlocks',side_effect=self.interlocks):
            return self.f.executor.inspect_original_node_interlocks(self.f.task,'uid:501')
    def test_three_nodes_bind_original_actions_and_do_not_authorize(self):
        value=self.inspect();self.assertEqual(set(value['nodes']),{'head','worker','business'});self.assertEqual(len(self.calls),3)
        snapshot=self.f.snapshot()
        for node,task,boot,actions in self.calls:
            self.assertEqual(task,self.f.task);self.assertEqual(actions,snapshot['intents'][node]);self.assertEqual(value['nodes'][node]['evidence']['current_boot'],boot)
        self.assertFalse(value['execution_available']);self.assertFalse(value['services_restored']);self.assertFalse(value['business_verified'])
    def test_changed_parent_locks_or_checkpoints_cannot_return_evidence(self):
        def change(node):
            if node=='worker':
                with self.f.f.service.tasks.connect(write=True) as db:db.execute('DELETE FROM resource_locks WHERE task_id=? AND resource=?',(self.f.task,self.f.f.plan['impact']['required_locks'][0]))
        self.after=change
        with self.assertRaises(ValueError):self.inspect()
    def test_changed_boot_between_initial_and_final_sampling_is_rejected(self):
        def change(node):
            if node=='worker':self.f.f.reader.values['head']['resources']['boot_id']='ffffffff-1111-4111-8111-111111111111'
        self.after=change
        with self.assertRaises(ValueError):self.inspect()
    def test_revoked_admin_during_sampling_is_rejected(self):
        self.after=lambda node:setattr(self.f.f,'actor_role','viewer') if node=='worker' else None
        with self.assertRaises(ValueError):self.inspect()
