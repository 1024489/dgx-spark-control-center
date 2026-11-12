"""保护准备必须占用旧驾驶舱真实切换锁，防止旧多节点流程继续提交。"""
import fcntl
import importlib.util
import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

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
