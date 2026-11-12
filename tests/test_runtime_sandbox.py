"""隔离导入使用固定镜像和独立容器；中断恢复只清理原对象。"""
import copy
import json
import tempfile
import unittest
from pathlib import Path

from agents.runtime_sandbox import RuntimeImageProbe, decode_probe_output

IMAGE = 'sha256:' + 'a' * 64
CONTAINER = 'b' * 64
ACTION = 'c' * 32
BOOT = '11111111-2222-3333-4444-555555555555'
PREFIX = 'SPARK_RUNTIME_PROBE_V1='


def imports():
    return {'python': '3.12.4', 'torch_cuda': '13.0', 'packages': {
        name: {'imported': True, 'version': '1.2.3', 'module_file': '/opt/venv/lib/python3.12/site-packages/' + name + '/__init__.py', 'error': None}
        for name in ('vllm', 'torch', 'transformers', 'ray')}}


def frame(value):
    raw = value.encode()
    return b'\x01\x00\x00\x00' + len(raw).to_bytes(4, 'big') + raw


class DockerFixture:
    def __init__(self):
        self.calls = []; self.record = None; self.body = None
        self.output = frame('library message\n' + PREFIX + json.dumps(imports()) + '\n')
        self.exit_code = 0; self.lost_create = False; self.delayed_create = False
        self.lost_start = False; self.lost_delete = False; self.delete_unavailable = False
        self.volumes = None; self.drift = False

    def create_record(self):
        self.record = copy.deepcopy(self.body)
        self.record.update(Id=CONTAINER, Name='/spark-manager-runtime-' + ACTION, State={'Running': False, 'ExitCode': self.exit_code})
        self.record['Config'] = {key: self.record.pop(key) for key in ('Labels', 'Entrypoint', 'Cmd', 'User', 'Healthcheck', 'Env', 'WorkingDir', 'Tty')}
        self.record['Mounts'] = []

    def request(self, method, path, body=None, timeout=30):
        self.calls.append((method, path, copy.deepcopy(body)))
        if path.startswith('/images/'):
            return {'Id': IMAGE, 'Os': 'linux', 'Architecture': 'arm64', 'Config': {'Volumes': self.volumes}}
        if path.endswith('/json'):
            if self.record is None: return None
            value = copy.deepcopy(self.record)
            if self.drift: value['Config']['Labels'] = {}
            return value
        if path.startswith('/containers/create?'):
            self.body = copy.deepcopy(body)
            if self.delayed_create: raise TimeoutError('create pending')
            self.create_record()
            if self.lost_create: raise TimeoutError('create acknowledgment lost')
            return {'Id': CONTAINER, 'Warnings': []}
        if path.endswith('/start'):
            if self.lost_start: raise TimeoutError('start acknowledgment lost')
            return None
        if '/wait?' in path: return {'StatusCode': self.exit_code, 'Error': None}
        if '/logs?' in path: return self.output
        if method == 'DELETE':
            if self.delete_unavailable: raise TimeoutError('delete pending')
            self.record = None
            if self.lost_delete: raise TimeoutError('delete acknowledgment lost')
            return None
        raise AssertionError((method, path))

    def count(self, suffix):
        return sum(suffix in path for method, path, _ in self.calls if method == 'POST')


class RuntimeSandboxTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name); self.api = DockerFixture()
        self.authorized = True; self.boot = BOOT
        self.probe = self.new_probe()

    def new_probe(self):
        return RuntimeImageProbe(self.root, images=[IMAGE], api=self.api,
                                 guard=lambda: self.authorized, boot_reader=lambda: self.boot)

    def run_probe(self, **changes):
        return self.probe.run(changes.get('action_id', ACTION), changes.get('image_id', IMAGE), changes.get('expected_boot', BOOT))

    def test_success_means_imports_and_cleanup_never_deployment(self):
        result = self.run_probe()
        self.assertEqual(result['status'], 'succeeded'); self.assertTrue(result['cleanup_confirmed'])
        self.assertEqual(result['container_id'], CONTAINER); self.assertEqual(result['packages'], imports()['packages'])
        self.assertFalse(result['model_loaded']); self.assertFalse(result['deployment_verified'])
        self.assertIsNone(self.api.record)

    def test_fixed_isolation_overrides_image_entrypoint_healthcheck_and_gpu_defaults(self):
        self.run_probe(); body = self.api.body; host = body['HostConfig']
        self.assertEqual(body['Image'], IMAGE); self.assertEqual(body['Entrypoint'], ['python3'])
        self.assertEqual(body['Cmd'][:2], ['-I', '-B']); self.assertEqual(body['Healthcheck'], {'Test': ['NONE']})
        self.assertEqual(body['User'], '65534:65534'); self.assertFalse(body['Tty'])
        self.assertIn('NVIDIA_VISIBLE_DEVICES=void', body['Env'])
        self.assertEqual(host['NetworkMode'], 'none'); self.assertEqual(host['Runtime'], 'runc')
        self.assertTrue(host['ReadonlyRootfs']); self.assertEqual(host['CapDrop'], ['ALL'])
        self.assertEqual(host['SecurityOpt'], ['no-new-privileges:true']); self.assertFalse(host['Privileged'])
        self.assertEqual(host['Memory'], 4 * 1024**3); self.assertEqual(host['MemorySwap'], host['Memory'])
        self.assertEqual(host['NanoCpus'], 2_000_000_000); self.assertEqual(host['PidsLimit'], 256)
        self.assertEqual(host['Devices'], []); self.assertEqual(host['DeviceRequests'], [])
        self.assertEqual(host['Binds'], []); self.assertEqual(host['Mounts'], [])
        self.assertEqual(host['RestartPolicy'], {'Name': 'no'}); self.assertFalse(host['AutoRemove'])

    def test_repeated_and_reopened_action_reuses_original_result(self):
        first = self.run_probe(); self.probe = self.new_probe()
        self.assertEqual(self.run_probe(), first)
        self.assertEqual(self.api.count('/create?'), 1); self.assertEqual(self.api.count('/start'), 1)

    def test_same_action_different_parameters_is_rejected(self):
        self.run_probe(); self.boot = '22222222-2222-3333-4444-555555555555'
        with self.assertRaises(ValueError): self.run_probe(expected_boot=self.boot)
        self.assertEqual(self.api.count('/create?'), 1)

    def test_unknown_image_command_injection_and_invalid_boot_never_create(self):
        for change in ({'image_id': 'latest'}, {'image_id': 'sha256:' + 'd'*64}, {'action_id': '../x'}, {'expected_boot': 'unknown'}):
            with self.subTest(change=change), self.assertRaises(ValueError): self.run_probe(**change)
        self.assertEqual(self.api.count('/create?'), 0)

    def test_writer_guard_and_boot_change_deny_before_creation(self):
        self.authorized = False
        with self.assertRaises(ValueError): self.run_probe()
        self.authorized = True; self.boot = '22222222-2222-3333-4444-555555555555'
        with self.assertRaises(ValueError): self.run_probe()
        self.assertEqual(self.api.count('/create?'), 0)

    def test_image_declared_volume_is_rejected_without_anonymous_mount(self):
        self.api.volumes = {'/data': {}}
        with self.assertRaises(ValueError): self.run_probe()
        self.assertEqual(self.api.count('/create?'), 0)

    def test_import_failure_retains_only_error_kind_and_cleans(self):
        value = imports(); value['packages']['transformers'] = {'imported': False, 'version': None, 'module_file': None, 'error': 'ImportError'}
        self.api.output = frame(PREFIX + json.dumps(value))
        result = self.run_probe()
        self.assertEqual(result['status'], 'failed'); self.assertTrue(result['cleanup_confirmed'])
        self.assertEqual(result['reason'], 'imports_incomplete')

    def test_process_failure_does_not_trust_marker_and_cleans(self):
        self.api.exit_code = 7
        result = self.run_probe()
        self.assertEqual(result['status'], 'failed'); self.assertTrue(result['cleanup_confirmed'])
        self.assertNotIn('packages', result)

    def test_lost_create_ack_can_only_find_and_clean_exact_original_object(self):
        self.api.lost_create = True
        result = self.run_probe()
        self.assertEqual(result['status'], 'failed'); self.assertTrue(result['cleanup_confirmed'])
        self.assertEqual(self.api.count('/start'), 0); self.assertIsNone(self.api.record)

    def test_delayed_create_cannot_be_reported_absent_or_reissued(self):
        self.api.delayed_create = True
        first = self.run_probe()
        self.assertEqual(first['status'], 'needs_attention'); self.assertFalse(first['cleanup_confirmed'])
        self.probe = self.new_probe(); second = self.run_probe()
        self.assertEqual(second['status'], 'needs_attention'); self.assertEqual(self.api.count('/create?'), 1)
        self.api.create_record(); final = self.run_probe()
        self.assertEqual(final['status'], 'failed'); self.assertTrue(final['cleanup_confirmed'])
        self.assertEqual(self.api.count('/start'), 0)

    def test_lost_start_ack_never_restarts_and_confirms_cleanup(self):
        self.api.lost_start = True
        self.assertEqual(self.run_probe()['status'], 'failed')
        self.run_probe(); self.assertEqual(self.api.count('/start'), 1); self.assertIsNone(self.api.record)

    def test_lost_delete_ack_is_verified_by_exact_id_absence(self):
        self.api.lost_delete = True
        result = self.run_probe()
        self.assertEqual(result['status'], 'succeeded'); self.assertTrue(result['cleanup_confirmed'])

    def test_cleanup_unknown_blocks_success_then_recovery_only_cleans(self):
        self.api.delete_unavailable = True
        first = self.run_probe()
        self.assertEqual(first['status'], 'needs_attention'); self.assertFalse(first['cleanup_confirmed'])
        self.api.delete_unavailable = False; self.probe = self.new_probe()
        result = self.run_probe()
        self.assertEqual(result['status'], 'succeeded'); self.assertTrue(result['cleanup_confirmed'])
        self.assertEqual(self.api.count('/create?'), 1); self.assertEqual(self.api.count('/start'), 1)

    def test_drifted_container_is_never_started_or_deleted(self):
        self.api.drift = True
        result = self.run_probe()
        self.assertEqual(result['status'], 'needs_attention'); self.assertFalse(result['cleanup_confirmed'])
        self.assertEqual(self.api.count('/start'), 0)
        self.assertFalse(any(method == 'DELETE' for method, _, _ in self.api.calls))

    def test_existing_container_without_primary_intent_is_not_adopted(self):
        self.api.body = {'Config': {}, 'Image': IMAGE}; self.api.record = {'Id': CONTAINER}
        with self.assertRaises(ValueError): self.run_probe()
        self.assertEqual(self.api.count('/create?'), 0)

    def test_malformed_output_is_failure_with_confirmed_cleanup(self):
        self.api.output = frame('unrelated library output')
        result = self.run_probe()
        self.assertEqual(result['status'], 'failed'); self.assertTrue(result['cleanup_confirmed'])

    def test_private_state_directory_is_required(self):
        self.root.chmod(0o755)
        with self.assertRaises(ValueError): self.run_probe()
        self.assertEqual(self.api.count('/create?'), 0)


class RuntimeProbeOutputTests(unittest.TestCase):
    def test_stdout_framing_and_single_fixed_marker(self):
        value = imports()
        self.assertEqual(decode_probe_output(frame('other output\n') + frame(PREFIX + json.dumps(value))), value)

    def test_truncated_duplicate_oversized_and_stderr_frames_rejected(self):
        good = frame(PREFIX + json.dumps(imports()))
        for raw in (good[:-1], good + good, b'x'*65537, b'\x02' + good[1:]):
            with self.subTest(length=len(raw)), self.assertRaises(ValueError): decode_probe_output(raw)

    def test_forged_package_shape_and_secret_error_message_rejected(self):
        for name, value in [('extra', {}), ('torch', {'imported': False, 'version': None, 'module_file': None, 'error': 'token=secret'})]:
            payload = imports(); payload['packages'][name] = value
            with self.assertRaises(ValueError): decode_probe_output(frame(PREFIX + json.dumps(payload)))
