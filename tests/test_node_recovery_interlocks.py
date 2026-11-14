"""恢复动作前必须核对全部原维护意图；只使用内存数据库。"""
import hashlib
import json
import sqlite3
import unittest
from core.database import canonical


class NodeRecoveryInterlockTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:');self.db.row_factory=sqlite3.Row
        self.db.execute('CREATE TABLE node_actions(action_id TEXT PRIMARY KEY,request TEXT NOT NULL,status TEXT NOT NULL,result TEXT)')
        self.db.execute('CREATE TABLE power_completions(action_id TEXT PRIMARY KEY,request TEXT NOT NULL,result TEXT NOT NULL)')
        self.node='worker';self.generation='owner-one';self.task='a'*32;self.boot='11111111-1111-4111-8111-111111111111';self.action='b'*32
        self.power=dict(node_id=self.node,generation=self.generation,task_id=self.task,action_id=self.action,action='reboot',expected_boot=self.boot)
        self.prepare=dict(node_id=self.node,generation=self.generation,task_id=self.task,action_id='c'*32,expected_boot=self.boot,manifest_sha256='d'*64,operation='auxiliary_stop')
        self.expected=[dict(kind='power.schedule',params=self.power),dict(kind='maintenance.prepare',params=self.prepare)]
        self.add_power('cancelled');self.add_prepare()
    def tearDown(self):self.db.close()
    def add_power(self,phase):
        receipt=dict(self.power,protocol_version=1,phase=phase,unit='spark-maint-'+hashlib.sha256((self.node+':'+self.action).encode()).hexdigest(),created_at=100,not_before=160,cancel_before=155,current_boot=self.boot,execution_revoked=phase=='cancelled',timer_stop_confirmed=phase=='cancelled',power_confirmed=False,business_verified=False)
        request=dict(kind='power.schedule',params=self.power,helper_pin=dict(sha256='f'*64,device=1,inode=2),policy_sha256='e'*64)
        self.db.execute('INSERT INTO node_actions VALUES (?,?,?,?)',(self.action,canonical(request),'succeeded',canonical(dict(ok=True,result=receipt))))
    def add_prepare(self):
        result=dict(protocol_version=1,**self.prepare,phase='prepared',steps=['stop:spark-production-relay'],vector_ingress_closed=False,auxiliary_stopped=True,services_restored=False,power_confirmed=False,business_verified=False)
        self.db.execute('INSERT INTO node_actions VALUES (?,?,?,?)',(self.prepare['action_id'],canonical(dict(self.prepare,kind='maintenance.prepare')),'succeeded',canonical(dict(ok=True,result=result))))
    def check(self,expected=None,boot=None):
        from agents.maintenance_recovery import verify_original_interlocks
        return verify_original_interlocks(self.db,node_id=self.node,generation=self.generation,role='worker',task_id=self.task,current_boot=boot or self.boot,expected=self.expected if expected is None else expected)
    def test_closed_original_actions_are_evidence_only(self):
        result=self.check();self.assertEqual(result['power_state'],'cancelled');self.assertFalse(result['services_restored']);self.assertFalse(result['business_verified'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM node_actions').fetchone()[0],2)
    def test_missing_or_changed_original_intent_is_rejected(self):
        with self.assertRaises(ValueError):self.check(self.expected[:1])
        changed=json.loads(json.dumps(self.expected));changed[0]['params']['action_id']='f'*32
        with self.assertRaises(ValueError):self.check(changed)
        self.db.execute('DELETE FROM node_actions WHERE action_id=?',(self.prepare['action_id'],))
        with self.assertRaises(ValueError):self.check()
    def test_unconfirmed_or_forged_success_cannot_unlock_restoration(self):
        self.db.execute("UPDATE node_actions SET status='running' WHERE action_id=?",(self.action,))
        with self.assertRaises(ValueError):self.check()
        self.db.execute("UPDATE node_actions SET status='succeeded',result=NULL WHERE action_id=?",(self.action,))
        with self.assertRaises(ValueError):self.check()
    def test_unrelated_pending_action_also_blocks_new_recovery(self):
        self.db.execute('INSERT INTO node_actions VALUES (?,?,?,NULL)',('x',canonical(dict(kind='runtime.probe')),'running'))
        with self.assertRaises(ValueError):self.check()
    def test_wrong_scope_and_duplicate_ids_rejected(self):
        with self.assertRaises(ValueError):self.check(self.expected+[self.expected[0]])
        with self.assertRaises(ValueError):self.check(boot='not-a-boot')
        self.expected[1]['params']['task_id']='e'*32
        with self.assertRaises(ValueError):self.check()
