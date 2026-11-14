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
        result=self.check();self.assertEqual(result['power_state'],'cancelled');self.assertFalse(result['runtime_driver_verified']);self.assertFalse(result['current_services_verified']);self.assertFalse(result['execution_available']);self.assertFalse(result['services_restored']);self.assertFalse(result['business_verified'])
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
    def test_reboot_release_requires_exact_receipt_and_same_current_boot(self):
        new_boot='aaaaaaaa-1111-4111-8111-111111111111'
        receipt=dict(self.power,protocol_version=1,phase='sent',unit='spark-maint-'+hashlib.sha256((self.node+':'+self.action).encode()).hexdigest(),created_at=100,not_before=160,cancel_before=155,current_boot=new_boot,execution_revoked=False,timer_stop_confirmed=False,power_confirmed=False,business_verified=False)
        params={k:self.power[k] for k in ('node_id','generation','task_id','action_id')};params.update(recovery_id='9'*32,recovery_boot=new_boot)
        completed=dict(protocol_version=1,scope='power_interlock_release',**params,original_expected_boot=self.boot,root_receipt=receipt,interlock_released=True,completed_at=170,power_confirmed=False,services_restored=False,business_verified=False)
        self.db.execute('UPDATE node_actions SET result=? WHERE action_id=?',(canonical(dict(ok=True,result=receipt)),self.action))
        self.db.execute('INSERT INTO power_completions VALUES (?,?,?)',(self.action,canonical(params),canonical(completed)))
        self.assertEqual(self.check(boot=new_boot)['power_state'],'released')
        with self.assertRaises(ValueError):self.check(boot=self.boot)
        completed['recovery_id']='8'*32
        self.db.execute('UPDATE power_completions SET result=? WHERE action_id=?',(canonical(completed),self.action))
        with self.assertRaises(ValueError):self.check(boot=new_boot)
    def test_sent_power_without_original_release_never_counts_as_closed(self):
        self.db.execute('DELETE FROM node_actions WHERE action_id=?',(self.action,));self.add_power('sent')
        with self.assertRaises(ValueError):self.check()
    def test_unknown_preparation_fields_and_unsafe_claims_are_rejected(self):
        row=self.db.execute('SELECT result FROM node_actions WHERE action_id=?',(self.prepare['action_id'],)).fetchone();value=json.loads(row['result'])
        for change in (dict(services_restored=True),dict(vector_ingress_closed=True),dict(steps=['shell:unknown'])):
            altered=json.loads(json.dumps(value));altered['result'].update(change)
            self.db.execute('UPDATE node_actions SET result=? WHERE action_id=?',(canonical(altered),self.prepare['action_id']))
            with self.subTest(change=change),self.assertRaises(ValueError):self.check()
    def test_other_task_unconfirmed_power_and_unknown_kind_cannot_be_ignored(self):
        other=dict(self.power,task_id='f'*32,action_id='9'*32)
        request=dict(kind='power.schedule',params=other,helper_pin=dict(sha256='f'*64,device=1,inode=2),policy_sha256='e'*64)
        self.db.execute('INSERT INTO node_actions VALUES (?,?,?,NULL)',(other['action_id'],canonical(request),'succeeded'))
        with self.assertRaises(ValueError):self.check()
        self.db.execute('DELETE FROM node_actions WHERE action_id=?',(other['action_id'],))
        self.db.execute('INSERT INTO node_actions VALUES (?,?,?,?)',('unknown',canonical(dict(kind='future.unknown')),'succeeded',canonical(dict(ok=True,result={}))))
        with self.assertRaises(ValueError):self.check()
    def test_real_standard_node_action_is_recognized_and_bound(self):
        import test_control_node as fixture
        from agents.maintenance_recovery import verify_original_interlocks
        case=fixture.ControlNodeTests('test_enabled_policy_without_writer_handoff_does_not_run_a_command');case.setUp()
        try:
            case.enable();case.state['boot_id']=self.boot
            params=dict(case.params(),task_id=self.task,action_id='8'*32,expected_boot=self.boot)
            response=case.call(params=params);self.assertTrue(response['ok'],response)
            with case.node.journal().connect() as db:
                value=verify_original_interlocks(db,node_id='head',generation=self.generation,role='head',task_id=self.task,current_boot=self.boot,expected=[dict(kind='action',params=params)])
                for operation,target in (('route','production'),('start','qwen'),('open','all')):
                    changed=dict(params,operation=operation,target=target)
                    with self.subTest(operation=operation),self.assertRaises(ValueError):verify_original_interlocks(db,node_id='head',generation=self.generation,role='head',task_id=self.task,current_boot=self.boot,expected=[dict(kind='action',params=changed)])
            self.assertEqual(value['action_states'][params['action_id']],'confirmed')
        finally:case.doCleanups()
    def test_real_original_head_route_drain_is_recognized(self):
        import test_control_node as fixture
        from agents.maintenance_recovery import verify_original_interlocks
        case=fixture.ControlNodeTests('test_enabled_policy_without_writer_handoff_does_not_run_a_command');case.setUp()
        try:
            case.enable();case.state.update(boot_id=self.boot,route=dict(verified=True,mode='head'))
            case.node.invoke=lambda operation,target:dict(ok=True,mode='head',old_connections_drained=True)
            params=dict(case.params(),task_id=self.task,action_id='7'*32,expected_boot=self.boot,operation='route',target='head')
            response=case.call(params=params);self.assertTrue(response['ok'],response)
            with case.node.journal().connect() as db:
                value=verify_original_interlocks(db,node_id='head',generation=self.generation,role='head',task_id=self.task,current_boot=self.boot,expected=[dict(kind='action',params=params)])
            self.assertEqual(value['action_states'][params['action_id']],'confirmed')
        finally:case.doCleanups()
    def test_completed_release_can_prove_outcome_when_original_ack_missing(self):
        new_boot='aaaaaaaa-1111-4111-8111-111111111111'
        receipt=dict(self.power,protocol_version=1,phase='sent',unit='spark-maint-'+hashlib.sha256((self.node+':'+self.action).encode()).hexdigest(),created_at=100,not_before=160,cancel_before=155,current_boot=new_boot,execution_revoked=False,timer_stop_confirmed=False,power_confirmed=False,business_verified=False)
        params={k:self.power[k] for k in ('node_id','generation','task_id','action_id')};params.update(recovery_id='9'*32,recovery_boot=new_boot)
        completed=dict(protocol_version=1,scope='power_interlock_release',**params,original_expected_boot=self.boot,root_receipt=receipt,interlock_released=True,completed_at=170,power_confirmed=False,services_restored=False,business_verified=False)
        self.db.execute('UPDATE node_actions SET result=NULL WHERE action_id=?',(self.action,))
        self.db.execute('INSERT INTO power_completions VALUES (?,?,?)',(self.action,canonical(params),canonical(completed)))
        self.assertEqual(self.check(boot=new_boot)['power_state'],'released')
    def test_other_task_power_must_have_valid_closed_evidence(self):
        other=dict(self.power,task_id='f'*32,action_id='9'*32)
        receipt=dict(other,protocol_version=1,phase='cancelled',unit='spark-maint-'+hashlib.sha256((self.node+':'+other['action_id']).encode()).hexdigest(),created_at=100,not_before=160,cancel_before=155,current_boot=self.boot,execution_revoked=True,timer_stop_confirmed=True,power_confirmed=False,business_verified=False)
        request=dict(kind='power.schedule',params=other,helper_pin=dict(sha256='f'*64,device=1,inode=2),policy_sha256='e'*64)
        self.db.execute('INSERT INTO node_actions VALUES (?,?,?,?)',(other['action_id'],canonical(request),'succeeded',canonical(dict(ok=True,result=receipt))))
        self.assertEqual(self.check()['power_state'],'cancelled')
        receipt['timer_stop_confirmed']=False
        self.db.execute('UPDATE node_actions SET result=? WHERE action_id=?',(canonical(dict(ok=True,result=receipt)),other['action_id']))
        with self.assertRaises(ValueError):self.check()
    def test_unrelated_isolated_action_requires_identity_and_cleanup_evidence(self):
        action='9'*32;request=dict(kind='runtime.probe',node_id=self.node,generation=self.generation,task_id='f'*32,action_id=action)
        result=dict(node_id=self.node,generation=self.generation,task_id='f'*32,action_id=action,status='failed',cleanup_confirmed=True)
        self.db.execute('INSERT INTO node_actions VALUES (?,?,?,?)',(action,canonical(request),'succeeded',canonical(dict(ok=True,result=result))))
        with self.assertRaises(ValueError):self.check()
    def test_real_isolated_runtime_model_and_download_history_are_accepted(self):
        import test_runtime_control as runtime
        import test_model_control as model
        import test_download_control as download
        from agents.maintenance_recovery import verify_original_interlocks
        cases=[(runtime.RuntimeControlTests,'test_success_binds_node_generation_task_and_original_source','head','head'),(model.ModelControlTests,'test_success_is_bound_to_original_source_profile_manifest_and_node_intent','worker','worker'),(download.DownloadControlTests,'test_success_is_idempotent_and_bound_to_original_actor_root_and_manifest','worker','worker')]
        for cls,name,node,role in cases:
            with self.subTest(kind=cls.__name__):
                case=cls(name);case.setUp()
                try:
                    case.enable();response=case.call();self.assertTrue(response['ok'],response)
                    with case.node.journal().connect() as db:
                        value=verify_original_interlocks(db,node_id=node,generation=self.generation,role=role,task_id=self.task,current_boot=self.boot,expected=[])
                    self.assertEqual(value['power_state'],'no_intent')
                finally:case.doCleanups()
    def test_cancelled_download_requires_complete_matching_report(self):
        import test_download_control as fixture
        from agents.maintenance_recovery import verify_original_interlocks
        case=fixture.DownloadControlTests('test_close_preserves_paused_files_and_completed_download_evidence');case.setUp()
        try:
            case.enable();case.fetch_hook=lambda params:(_ for _ in ()).throw(ValueError('断网'));case.call();case.fetch_hook=None
            response=case.call('download.close',case.close_params());self.assertTrue(response['ok'],response);self.assertEqual(response['result']['state'],'cancelled')
            with case.node.journal().connect(write=True) as db:
                args=dict(node_id='worker',generation=self.generation,role='worker',task_id=self.task,current_boot=self.boot,expected=[])
                self.assertEqual(verify_original_interlocks(db,**args)['power_state'],'no_intent')
                value=dict(response['result']);value.pop('report_revision');action=value['action_id']
                db.execute('UPDATE download_requests SET result=? WHERE action_id=?',(canonical(value),action))
                db.execute('UPDATE node_actions SET result=? WHERE action_id=?',(canonical(dict(ok=True,result=value)),action))
                with self.assertRaises(ValueError):verify_original_interlocks(db,**args)
        finally:case.doCleanups()
    def test_live_snapshot_uses_node_lock_and_checks_boot_and_runtime_ledger(self):
        import fcntl
        from pathlib import Path
        from unittest.mock import patch
        import test_control_node as fixture
        from agents.maintenance_recovery import inspect_original_interlocks
        case=fixture.ControlNodeTests('test_enabled_policy_without_writer_handoff_does_not_run_a_command');case.setUp()
        try:
            case.enable();case.state['boot_id']=self.boot
            (case.root/'state'/'policy.json').write_text(canonical(case.policy));(case.root/'state'/'policy.json').chmod(0o600)
            params=dict(case.params(),task_id=self.task,action_id='8'*32,expected_boot=self.boot)
            self.assertTrue(case.call(params=params)['ok'])
            request=dict(task_id=self.task,expected_boot=self.boot,actions=[dict(kind='action',params=params)])
            with patch('agents.maintenance_recovery.read_boot_id',return_value=self.boot):
                value=inspect_original_interlocks(case.node,request)
                self.assertTrue(value['runtime_ledger_checked']);self.assertFalse(value['execution_available']);self.assertFalse(value['current_services_verified'])
                with (case.root/'state'/'operation.lock').open('r+') as lock:
                    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                    with self.assertRaises(ValueError):inspect_original_interlocks(case.node,request)
                runtime=case.root/'state'/'runtime';runtime.mkdir(mode=0o700)
                path=runtime/'runtime.sqlite'
                with sqlite3.connect(path) as db:
                    db.execute('CREATE TABLE runtime_probes(action_id TEXT PRIMARY KEY,request TEXT,container_id TEXT,candidate TEXT,result TEXT)')
                    db.execute('INSERT INTO runtime_probes VALUES (?,?,?,?,NULL)',('orphan','{}',None,None))
                path.chmod(0o600)
                with self.assertRaises(ValueError):inspect_original_interlocks(case.node,request)
                with sqlite3.connect(path) as db:
                    db.execute('ALTER TABLE runtime_probes RENAME TO hidden_runtime_probes')
                    db.execute('CREATE VIEW runtime_probes AS SELECT result FROM hidden_runtime_probes WHERE 0')
                with self.assertRaises(ValueError):inspect_original_interlocks(case.node,request)
            with patch('agents.maintenance_recovery.read_boot_id',return_value='aaaaaaaa-1111-4111-8111-111111111111'):
                with self.assertRaises(ValueError):inspect_original_interlocks(case.node,request)
        finally:case.doCleanups()
    def test_fifo_sources_cannot_hang_while_holding_node_lock(self):
        import os
        import signal
        from unittest.mock import patch
        import test_control_node as fixture
        from agents.maintenance_recovery import inspect_original_interlocks
        case=fixture.ControlNodeTests('test_enabled_policy_without_writer_handoff_does_not_run_a_command');case.setUp()
        try:
            case.enable();case.state['boot_id']=self.boot
            policy=case.root/'state'/'policy.json';policy.write_text(canonical(case.policy));policy.chmod(0o600)
            params=dict(case.params(),task_id=self.task,action_id='8'*32,expected_boot=self.boot);self.assertTrue(case.call(params=params)['ok'])
            request=dict(task_id=self.task,expected_boot=self.boot,actions=[dict(kind='action',params=params)])
            def timeout(*_):raise TimeoutError('检查持锁阻塞')
            previous=signal.signal(signal.SIGALRM,timeout)
            try:
                for path in (case.root/'legacy'/'remote_agent.py',case.root/'state'/'writer.json'):
                    original=path.with_name(path.name+'.saved');path.rename(original);os.mkfifo(path,0o600)
                    try:
                        signal.alarm(2)
                        with patch('agents.maintenance_recovery.read_boot_id',return_value=self.boot),self.assertRaises(ValueError):inspect_original_interlocks(case.node,request)
                    finally:signal.alarm(0);path.unlink();original.rename(path)
            finally:signal.signal(signal.SIGALRM,previous)
        finally:case.doCleanups()
