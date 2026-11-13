"""保护准备必须占用旧驾驶舱真实切换锁，防止旧多节点流程继续提交。"""
import fcntl
import importlib.util
import json
import subprocess
import sys
import tempfile
import time
import unittest
import copy
from unittest.mock import patch
from pathlib import Path
from test_mac_guard import guard, fixture as mac_fixture

spec = importlib.util.spec_from_file_location('writer_workflow', Path(__file__).resolve().parents[1] / 'scripts/provision-nodes.py')
provision = importlib.util.module_from_spec(spec); spec.loader.exec_module(provision)


class WriterWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve(); (self.root / 'runtime').mkdir(mode=0o700)
        (self.root / 'spark_modes.py').write_text("from pathlib import Path\nimport fcntl,time\nROOT=Path(__file__).resolve().parent\nRUNTIME=ROOT/'runtime'\nLOCK=RUNTIME/'switch.lock'\nif __name__=='__main__':\n    with LOCK.open('a') as lock:\n        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)\n        (RUNTIME/'active').touch()\n        while not (RUNTIME/'release').exists(): time.sleep(.02)\n")
        (self.root / 'fleet_control.py').write_text('import spark_modes as modes\n')
        self.config = {'version': 1, 'coordinator': 'head', 'nodes': [
            {'id': 'head', 'host': '192.0.2.11', 'user': 'spark', 'kind': 'spark', 'observers': {}},
            {'id': 'worker', 'host': '192.0.2.12', 'user': 'spark', 'kind': 'spark', 'observers': {}},
            {'id': 'business', 'host': '192.0.2.13', 'user': 'spark', 'kind': 'dify', 'observers': {}}]}
        self.control = {'version': 1, 'enabled': False, 'generation': 'owner-one', 'roles': {'head': 'head', 'worker': 'worker', 'business': 'business'}}
        self.calls = []
        self.owners = {node['id']: 'legacy' for node in self.config['nodes']}
        self.preflight_change = {}; self.lost_ack = False

    def invoke(self, node, request):
        self.calls.append((node['id'], request['action']))
        with (self.root / 'runtime/switch.lock').open('a') as lock:
            with self.assertRaises(BlockingIOError): fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if request['action'] == 'control_preflight':
            return {'execute_modes': False, 'nonterminal_tasks': 0, 'worker_alive': True, 'fleet': {'local_node': 'head', 'peers': {
                item['id']: {'host': item['host'], 'user': item['user'], 'port': 22} for item in self.config['nodes'] if item['id'] != 'head'}}}
        if request['action'] == 'discover_control':
            return {'node_id': node['id'], 'policy': {'node_id': node['id'], 'role': request['role'], 'generation': 'owner-one', 'enabled': False}}
        if request['action'] == 'prepare_writer': return {'node_id': node['id'], 'prepared': True, 'owner': 'legacy', 'generation': 'owner-one'}
        if request['action'] == 'restore_writer': return {'node_id': node['id'], 'restored': True, 'generation': 'owner-one'}
        self.fail('不应安装、授权或启用控制：' + request['action'])

    def test_all_preparation_and_postchecks_hold_original_switch_lock(self):
        value = provision.prepare_writers(self.config, self.control, self.root, self.invoke)
        self.assertEqual(value['stage'], 'writers-prepared'); self.assertFalse(value['control_enabled'])
        self.assertEqual([node for node, action in self.calls if action == 'prepare_writer'], ['head', 'worker', 'business'])
        self.assertEqual(set(value['legacy_sources']), {'spark_modes.py', 'fleet_control.py'})
        self.assertEqual(provision.prepare_writers(self.config, self.control, self.root, self.invoke, restore=True)['stage'], 'writers-restored')

    def test_real_old_multinode_operation_blocks_preparation_before_any_remote_request(self):
        with subprocess.Popen([sys.executable, '-B', str(self.root / 'spark_modes.py')], stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
            try:
                deadline = time.monotonic() + 3
                while not (self.root / 'runtime/active').exists() and time.monotonic() < deadline: time.sleep(.02)
                self.assertIsNone(process.poll()); self.assertTrue((self.root / 'runtime/active').exists())
                with self.assertRaises(ValueError): provision.prepare_writers(self.config, self.control, self.root, self.invoke)
                self.assertEqual(self.calls, [])
            finally:
                (self.root / 'runtime/release').touch(); process.communicate(timeout=3)

    def test_unconfirmed_old_state_or_unknown_lock_layout_rejects_without_remote_calls(self):
        state = self.root / 'runtime/state.json'; state.write_text(json.dumps({'status': 'needs_attention'}))
        with self.assertRaises(ValueError): provision.prepare_writers(self.config, self.control, self.root, self.invoke)
        state.unlink(); (self.root / 'spark_modes.py').write_text("LOCK='/tmp/another.lock'\n")
        with self.assertRaises(ValueError): provision.prepare_writers(self.config, self.control, self.root, self.invoke)
        self.assertEqual(self.calls, [])

    def ownership_invoke(self, node, request):
        self.calls.append((node['id'], request['action']))
        with (self.root / 'runtime/switch.lock').open('a') as lock:
            with self.assertRaises(BlockingIOError): fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if request['action'] == 'ownership_preflight':
            return dict({'control': self.control, 'execute_modes': False, 'nonterminal_tasks': 0, 'worker_alive': True,
                'fleet': {'version': 1, 'local_node': 'head', 'peers': {item['id']: {'host': item['host'], 'user': item['user'], 'port': 22}
                           for item in self.config['nodes'] if item['id'] != 'head'}}}, **self.preflight_change)
        self.assertIn(request['action'], ('check_writer_transition', 'transition_writer'))
        if self.owners[node['id']] not in (request['expected_owner'], request['owner']): raise ValueError('节点不在该交接阶段')
        if request['action'] == 'check_writer_transition':
            return {'node_id': node['id'], 'prepared': True, 'generation': 'owner-one', 'owner': self.owners[node['id']],
                'enabled': self.owners[node['id']] == 'manager', 'component_digest': request['component_digest'], 'ready_for_owner': request['owner']}
        self.owners[node['id']] = request['owner']
        if self.lost_ack:
            self.lost_ack = False; raise TimeoutError('模拟交接回执丢失')
        return {'node_id': node['id'], 'prepared': True, 'generation': 'owner-one', 'owner': request['owner'],
                'enabled': request['owner'] == 'manager', 'component_digest': request['component_digest']}

    def change_owners(self, expected, owner):
        if not (self.root / guard.RECORD).exists():
            mac_fixture(self.root); guard.prepare(self.root, 'owner-one')
        return provision.transition_writers(self.config, self.control, self.root, expected, owner, self.ownership_invoke)

    def test_two_explicit_stages_keep_coordinator_closed_and_legacy_lock_held(self):
        self.assertEqual(self.change_owners('legacy', 'handoff')['owner'], 'handoff')
        result = self.change_owners('handoff', 'manager')
        self.assertEqual(result['owner'], 'manager'); self.assertFalse(result['control_enabled'])
        self.assertEqual(guard.verify(self.root, 'owner-one')['owner'], 'manager')
        self.assertTrue(all(owner == 'manager' for owner in self.owners.values()))
        self.change_owners('manager', 'handoff'); self.change_owners('handoff', 'legacy')
        self.assertEqual(guard.verify(self.root, 'owner-one')['owner'], 'legacy')
        self.assertTrue(all(owner == 'legacy' for owner in self.owners.values()))
        self.assertTrue(all(action in ('ownership_preflight', 'check_writer_transition', 'transition_writer') for _, action in self.calls))

    def test_explicit_closed_runtime_profile_is_compatible_with_legacy_handoff_config(self):
        self.preflight_change = {'control': dict(self.control, runtime_probes=False)}
        self.assertEqual(self.change_owners('legacy', 'handoff')['owner'], 'handoff')
        self.control['runtime_probes'] = False
        self.assertEqual(self.change_owners('handoff', 'legacy')['owner'], 'legacy')
        for invalid in (True, 0, None, 'false'):
            with self.assertRaises(ValueError): provision.validate_control(self.config, dict(self.control, runtime_probes=invalid))

    def test_absent_and_explicit_closed_model_profile_support_both_handoff_directions(self):
        self.preflight_change={'control':dict(self.control,model_probes=False)}
        self.assertEqual(self.change_owners('legacy','handoff')['owner'],'handoff')
        base=dict(self.control);self.control['model_probes']=False;self.preflight_change={'control':base}
        self.assertEqual(self.change_owners('handoff','legacy')['owner'],'legacy')
        self.assertEqual(guard.verify(self.root,'owner-one')['owner'],'legacy')
        self.preflight_change={'verify_recipe_model':True}
        before=dict(self.owners)
        with self.assertRaises(ValueError):self.change_owners('legacy','handoff')
        self.assertEqual(self.owners,before)
    def test_absent_and_explicit_closed_power_switch_support_both_handoff_directions(self):
        self.preflight_change={'control':dict(self.control,power_maintenance=False)}
        self.assertEqual(self.change_owners('legacy','handoff')['owner'],'handoff')
        base=dict(self.control);self.control['power_maintenance']=False;self.preflight_change={'control':base}
        self.assertEqual(self.change_owners('handoff','legacy')['owner'],'legacy')

    def test_runtime_profile_enabled_preflight_cannot_transition_any_node(self):
        self.preflight_change = {'verify_recipe_runtime': True}
        with self.assertRaises(ValueError): self.change_owners('legacy', 'handoff')
        self.assertEqual(self.calls, [('head', 'ownership_preflight')])

    def test_lost_transition_ack_does_not_reverse_or_enable_and_same_stage_can_resume(self):
        self.lost_ack = True
        with self.assertRaises(TimeoutError): self.change_owners('legacy', 'handoff')
        self.assertEqual(self.owners, {'head': 'handoff', 'worker': 'legacy', 'business': 'legacy'})
        self.assertFalse(self.control['enabled'])
        self.assertEqual(guard.verify(self.root, 'owner-one')['owner'], 'handoff')
        result = subprocess.run([sys.executable, '-B', str(self.root / 'spark_modes.py')], capture_output=True, text=True, timeout=5)
        self.assertNotEqual(result.returncode, 0); self.assertFalse((self.root / 'runtime/effect').exists())
        self.change_owners('legacy', 'handoff')
        self.assertTrue(all(owner == 'handoff' for owner in self.owners.values()))

    def test_wrong_preflight_target_control_or_live_tasks_abort_before_node_changes(self):
        changed_fleet = {'version': 1, 'local_node': 'head', 'peers': {'worker': {'host': '192.0.2.99', 'user': 'spark', 'port': 22}}}
        for change in ({'control': dict(self.control, enabled=True)}, {'control': dict(self.control, generation='other')},
                       {'fleet': changed_fleet}, {'nonterminal_tasks': 1}, {'execute_modes': True}, {'worker_alive': False}):
            self.calls = []; self.preflight_change = change
            with self.assertRaises(ValueError): self.change_owners('legacy', 'handoff')
            self.assertEqual(self.calls, [('head', 'ownership_preflight')])
        self.preflight_change = {}; self.calls = []
        with self.assertRaises(ValueError): self.change_owners('legacy', 'manager')
        self.assertEqual(self.calls, [])

    def test_mismatched_control_roles_are_rejected_before_remote_transition(self):
        control = copy.deepcopy(self.control); control['roles']['head'] = 'worker'
        with self.assertRaises(ValueError): provision.transition_writers(self.config, control, self.root, 'legacy', 'handoff', self.ownership_invoke)
        self.assertEqual(self.calls, [])

    def test_every_node_must_be_ready_before_enabling_any_node(self):
        self.owners = {'head': 'handoff', 'worker': 'legacy', 'business': 'handoff'}; before = dict(self.owners)
        with self.assertRaises(ValueError): self.change_owners('handoff', 'manager')
        self.assertEqual(self.owners, before)

    def test_missing_mac_guard_refuses_before_any_remote_request(self):
        mac_fixture(self.root)
        with self.assertRaises(ValueError): provision.transition_writers(self.config, self.control, self.root, 'legacy', 'handoff', self.ownership_invoke)
        self.assertEqual(self.calls, [])

    def test_workflow_resumes_same_final_mac_ownership_intent_before_rechecking_nodes(self):
        self.change_owners('legacy', 'handoff')
        for expected, owner in (('handoff', 'manager'), ('manager', 'handoff'), ('handoff', 'legacy')):
            if owner == 'handoff':
                self.change_owners(expected, owner); continue
            original = provision.mac_guard.os.replace; marker = self.root / 'runtime/manager-writer.json'
            def interrupt(source, destination):
                if Path(destination) == marker and json.loads(Path(source).read_text())['owner'] == owner:
                    raise OSError('模拟最终Mac归属替换中断')
                return original(source, destination)
            with patch.object(provision.mac_guard.os, 'replace', side_effect=interrupt):
                with self.assertRaises(OSError): self.change_owners(expected, owner)
            self.assertTrue(all(value == owner for value in self.owners.values()))
            self.assertEqual(json.loads(marker.read_text())['owner'], 'handoff')
            self.change_owners(expected, owner)
            self.assertEqual(guard.verify(self.root, 'owner-one')['owner'], owner)
