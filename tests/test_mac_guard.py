"""旧Mac CLI与HTTP共享持久写入归属；跨节点失败后仍拒绝旧提交。"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from pathlib import Path

spec = importlib.util.spec_from_file_location('mac_guard', Path(__file__).resolve().parents[1] / 'scripts/legacy_guard.py')
guard = importlib.util.module_from_spec(spec); spec.loader.exec_module(guard)

MODES = '''from pathlib import Path
import fcntl
ROOT=Path(__file__).resolve().parent
RUNTIME=ROOT/'runtime'
LOCK=RUNTIME/'switch.lock'
def switch():
    with LOCK.open('a') as lock:
        try: fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError: raise RuntimeError('busy')
        (RUNTIME/'effect').touch()
if __name__=='__main__': switch()
'''
FLEET = '''import spark_modes as modes
def perform():
    with modes.LOCK.open('a') as lock:
        try: modes.fcntl.flock(lock,modes.fcntl.LOCK_EX|modes.fcntl.LOCK_NB)
        except BlockingIOError: raise RuntimeError('busy')
        (modes.RUNTIME/'effect').touch()
if __name__=='__main__': perform()
'''
DASHBOARD = '''import json
from http.server import BaseHTTPRequestHandler, HTTPServer
class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path != '/action': return self.respond(403,'{}')
        return self.respond(202,'{}')
    def respond(self,status,body):
        self.send_response(status); self.end_headers(); self.wfile.write(body.encode())
'''


def fixture(root):
    (root / 'runtime').mkdir(mode=0o700, exist_ok=True)
    for name, source in (('spark_modes.py', MODES), ('fleet_control.py', FLEET), ('dashboard.py', DASHBOARD)):
        (root / name).write_text(source)


class MacGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve(); fixture(self.root)

    def run_script(self, name):
        return subprocess.run([sys.executable, '-B', str(self.root / name)], capture_output=True, text=True, timeout=5)

    def test_prepared_guard_blocks_both_clis_persistently_and_only_explicit_legacy_reopens(self):
        guard.prepare(self.root, 'owner-one'); guard.prepare(self.root, 'owner-one')
        self.assertEqual(self.run_script('spark_modes.py').returncode, 0)
        effect = self.root / 'runtime/effect'; effect.unlink()
        for owner in ('handoff', 'manager'):
            guard.set_owner(self.root, 'owner-one', owner)
            for name in ('spark_modes.py', 'fleet_control.py'):
                self.assertNotEqual(self.run_script(name).returncode, 0)
            self.assertFalse(effect.exists())
        self.assertEqual(guard.verify(self.root, 'owner-one')['owner'], 'manager')
        guard.set_owner(self.root, 'owner-one', 'legacy')
        self.assertEqual(self.run_script('fleet_control.py').returncode, 0)
        guard.restore(self.root, 'owner-one')
        self.assertEqual((self.root / 'spark_modes.py').read_text(), MODES)

    def test_guarded_http_returns_conflict_before_accepted(self):
        guard.prepare(self.root, 'owner-one'); guard.set_owner(self.root, 'owner-one', 'handoff')
        program = "import dashboard; h=object.__new__(dashboard.Handler); h.path='/action'; h.respond=lambda status,body: print(status); h.do_POST()"
        result = subprocess.run([sys.executable, '-B', '-c', program], cwd=self.root, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr); self.assertEqual(result.stdout.strip(), '409')

    def test_unknown_source_owner_and_private_record_changes_never_enable_legacy(self):
        guard.prepare(self.root, 'owner-one'); guard.set_owner(self.root, 'owner-one', 'handoff')
        marker = self.root / 'runtime/manager-writer.json'; marker.write_text('{}')
        self.assertNotEqual(self.run_script('spark_modes.py').returncode, 0)
        with self.assertRaises(ValueError): guard.verify(self.root, 'owner-one')
        marker.write_text(json.dumps({'version': 1, 'generation': 'owner-one', 'owner': 'handoff'})); marker.chmod(0o600)
        with self.assertRaises(ValueError): guard.restore(self.root, 'owner-one')
        (self.root / 'fleet_control.py').write_text('external')
        with self.assertRaises(ValueError): guard.set_owner(self.root, 'owner-one', 'legacy')
        self.assertEqual(json.loads(marker.read_text())['owner'], 'handoff')

    def test_unknown_cli_lock_layout_is_rejected_before_modification(self):
        (self.root / 'fleet_control.py').write_text('def perform(): pass\n')
        with self.assertRaises(ValueError): guard.prepare(self.root, 'owner-one')
        self.assertEqual((self.root / 'spark_modes.py').read_text(), MODES)
        self.assertFalse((self.root / 'runtime/manager-writer.json').exists())

    def test_restore_then_prepare_again_keeps_same_guard_and_original_sources(self):
        guard.prepare(self.root, 'owner-one'); once = (self.root / 'spark_modes.py').read_text()
        guard.restore(self.root, 'owner-one'); guard.prepare(self.root, 'owner-one')
        self.assertEqual((self.root / 'spark_modes.py').read_text(), once)

    def test_initial_intent_and_known_phase_temporary_record_can_restore(self):
        guard.prepare(self.root, 'owner-one'); path = self.root / guard.RECORD; value = json.loads(path.read_text())
        guard.restore(self.root, 'owner-one'); path.unlink()
        pending = path.with_name(path.name + '.next'); pending.write_text(json.dumps(dict(value, phase='preparing'))); pending.chmod(0o600)
        guard.restore(self.root, 'owner-one')
        self.assertFalse(pending.exists()); self.assertEqual((self.root / 'spark_modes.py').read_text(), MODES)
        self.assertEqual(json.loads(path.read_text())['phase'], 'restored')

    def test_unknown_phase_temporary_record_rejects_before_changing_any_source(self):
        guard.prepare(self.root, 'owner-one'); before = {name: (self.root / name).read_bytes() for name in guard.FILES}
        pending = (self.root / guard.RECORD).with_name('manager-guard-install.json.next'); pending.write_text('{"external":true}'); pending.chmod(0o600)
        with self.assertRaises(ValueError): guard.restore(self.root, 'owner-one')
        self.assertEqual({name: (self.root / name).read_bytes() for name in guard.FILES}, before)
        self.assertEqual(pending.read_text(), '{"external":true}')

    def test_prepared_guard_with_missing_marker_cannot_be_restored_to_writable_cli(self):
        guard.prepare(self.root, 'owner-one'); guard.set_owner(self.root, 'owner-one', 'manager')
        before = (self.root / 'spark_modes.py').read_text(); (self.root / 'runtime/manager-writer.json').unlink()
        with self.assertRaises(ValueError): guard.restore(self.root, 'owner-one')
        self.assertEqual((self.root / 'spark_modes.py').read_text(), before)
        self.assertNotEqual(self.run_script('spark_modes.py').returncode, 0)

    def test_restore_with_persisted_legacy_restoring_intent_can_resume_after_marker_removal(self):
        guard.prepare(self.root, 'owner-one'); path = self.root / guard.RECORD; value = json.loads(path.read_text())
        value['phase'] = 'restoring'; path.write_text(json.dumps(value)); (self.root / 'runtime/manager-writer.json').unlink()
        guard.restore(self.root, 'owner-one')
        self.assertEqual((self.root / 'spark_modes.py').read_text(), MODES)

    def test_owner_update_known_pending_can_retry_same_target_but_not_change_intent(self):
        guard.prepare(self.root, 'owner-one'); original = os.replace; marker = self.root / 'runtime/manager-writer.json'
        def interrupt(source, destination):
            if Path(destination) == marker: raise OSError('模拟替换归属前中断')
            return original(source, destination)
        with patch.object(guard.os, 'replace', side_effect=interrupt):
            with self.assertRaises(OSError): guard.set_owner(self.root, 'owner-one', 'handoff')
        with self.assertRaises(ValueError): guard.set_owner(self.root, 'owner-one', 'legacy')
        guard.set_owner(self.root, 'owner-one', 'handoff')
        self.assertEqual(guard.verify(self.root, 'owner-one')['owner'], 'handoff')

    def test_loaded_old_dashboard_prevents_install_before_any_source_changes(self):
        path = self.root / 'dashboard.py'; source = DASHBOARD + "\nif __name__=='__main__':\n    import time\n    from pathlib import Path\n    (Path(__file__).parent/'runtime/dashboard-active').touch()\n    time.sleep(60)\n"
        path.write_text(source)
        with subprocess.Popen([sys.executable, '-B', str(path)], stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
            try:
                deadline = time.monotonic() + 3
                while not (self.root / 'runtime/dashboard-active').exists() and time.monotonic() < deadline: time.sleep(.02)
                self.assertIsNone(process.poll()); self.assertTrue((self.root / 'runtime/dashboard-active').exists())
                with self.assertRaises(ValueError): guard.prepare(self.root, 'owner-one')
                self.assertEqual(path.read_text(), source); self.assertEqual((self.root / 'spark_modes.py').read_text(), MODES)
            finally: process.terminate(); process.communicate(timeout=3)
