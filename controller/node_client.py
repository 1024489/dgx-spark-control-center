"""固定SSH控制客户端：先记录意图，回执丢失只查询，不重发动作。"""
import json
import subprocess
import sys
import uuid
from pathlib import Path

from core.database import canonical
from core.modes import identifier
from .errors import UnconfirmedNodeAction
from .fleet import private_file, run_isolated, ssh_base, validate_fleet


def load_control(root):
    path = Path(root) / 'control.json'; private_file(path)
    value = json.loads(path.read_text())
    if not isinstance(value, dict) or not {'version', 'enabled', 'generation', 'roles'}<=set(value) or set(value)-{'version', 'enabled', 'generation', 'roles','runtime_probes','model_probes','downloads','power_maintenance','ingress_migration','completion_recovery'} or type(value['version']) is not int or value['version'] != 1 or type(value['enabled']) is not bool or any(field in value and type(value[field]) is not bool for field in ('runtime_probes','model_probes','downloads','power_maintenance','ingress_migration','completion_recovery')) or not identifier(value['generation']):
        raise ValueError('固定控制连接格式无效')
    roles = value['roles']
    if not isinstance(roles, dict) or set(roles) != {'head', 'worker', 'business'} or not all(identifier(node) for node in roles.values()) or len(set(roles.values())) != 3:
        raise ValueError('固定控制节点角色无效')
    return value


def action_timeout(operation):
    if operation == 'route': return 4000
    if operation.startswith('probe-'): return 500
    if operation == 'probe': return 400
    return 240


class NodeController:
    def __init__(self, root, tasks=None, task_id=None, *, home=None, runner=run_isolated):
        self.root = Path(root); self.home = Path.home() if home is None else Path(home)
        self.control = load_control(self.root)
        fleet = self.root / 'fleet.json'; private_file(fleet)
        self.fleet = json.loads(fleet.read_text()); validate_fleet(self.fleet)
        if self.fleet['local_node'] != self.control['roles']['head'] or not set(self.control['roles'].values()) <= {self.fleet['local_node'], *self.fleet['peers']}:
            raise ValueError('控制节点与已验证连接目录不匹配')
        self.tasks, self.task_id, self.runner = tasks, task_id, runner

    def command(self, node):
        if node not in self.control['roles'].values(): raise ValueError('节点未登记控制角色')
        if node == self.fleet['local_node']:
            return [sys.executable, '-B', str(self.home / '.local/share/sparkmanager-control/current/spark_control.py')]
        return ssh_base(self.fleet['peers'][node], self.root / 'ssh/control_ed25519', self.root / 'ssh/known_hosts') + ['python3 -B .local/share/sparkmanager-control/current/spark_control.py']

    def exchange(self, node, request, timeout):
        response = self.runner(self.command(node), input=canonical(request), capture_output=True, text=True, timeout=timeout)
        if response.returncode or len(response.stdout.encode()) > 4 * 1024 * 1024:
            raise ValueError('节点固定通道未返回有效回执')
        def invalid_constant(value): raise ValueError('响应包含非有限数值')
        value = json.loads(response.stdout, parse_constant=invalid_constant)
        if not isinstance(value, dict) or type(value.get('version')) is not int or value['version'] != 1 or value.get('id') != request['id'] or type(value.get('ok')) is not bool:
            raise ValueError('节点响应协议或请求关联不匹配')
        if value['ok'] and not isinstance(value.get('result'), dict): raise ValueError('节点响应结果缺失')
        if not value['ok'] and not isinstance(value.get('error'), dict): raise ValueError('节点错误回执格式无效')
        return value

    def request(self, method, params):
        return {'version': 1, 'id': uuid.uuid4().hex, 'method': method, 'params': params}

    def capabilities(self, node):
        value = self.exchange(node, self.request('capabilities', {}), 20)
        if value['ok'] is not True: raise ValueError('节点控制能力未通过')
        caps = value['result']; role = next(key for key, value in self.control['roles'].items() if value == node)
        if caps.get('node_id') != node or caps.get('role') != role or caps.get('generation') != self.control['generation'] or type(caps.get('enabled')) is not bool:
            raise ValueError('节点控制身份、角色或控制权版本不匹配')
        return caps

    def receipt(self, node, params):
        query = {key: params[key] for key in ('node_id', 'generation', 'task_id', 'action_id')}
        value = self.exchange(node, self.request('receipt', query), 30)
        if value['ok'] is not True or value['result'].get('action_id') != params['action_id']:
            raise ValueError('节点动作回执未找到或身份不匹配')
        return value['result']

    def call(self, node, operation, target='', *, expected_boot=None, require_blocked=False):
        if self.control['enabled'] is not True:raise ValueError('协调器模式控制能力尚未启用')
        return self._recorded_call(node,operation,target,expected_boot=expected_boot,require_blocked=require_blocked)

    def _recorded_call(self, node, operation, target='', *, expected_boot=None, require_blocked=False):
        if self.tasks is None or not identifier(self.task_id):raise ValueError('协调器任务未绑定')
        self.command(node)
        if not isinstance(operation, str) or not operation or len(operation) > 80 or not isinstance(target, str) or len(target) > 128 or type(require_blocked) is not bool:
            raise ValueError('固定节点动作字段无效')
        if operation != 'block' and (not isinstance(expected_boot, str) or not expected_boot or len(expected_boot) > 128): raise ValueError('节点动作必须绑定启动身份')
        action_id = uuid.uuid4().hex
        params = {'node_id': node, 'generation': self.control['generation'], 'task_id': self.task_id, 'action_id': action_id,
                  'operation': operation, 'target': target, 'expected_boot': expected_boot, 'require_blocked': require_blocked}
        request = self.request('action', params)
        self.tasks.record_node_intent(self.task_id, action_id, request)
        observation = {}; result = None
        try:
            result = self.exchange(node, request, action_timeout(operation))
            observation = {'via': 'response', 'response': result}
        except (OSError, ValueError, subprocess.SubprocessError):
            try:
                receipt = self.receipt(node, params)
                observation = {'via': 'receipt', 'receipt': receipt}
                if receipt.get('status') == 'succeeded' and isinstance(receipt.get('response'), dict) and receipt['response'].get('ok') is True and isinstance(receipt['response'].get('result'), dict): result = receipt['response']
            except (OSError, ValueError, subprocess.SubprocessError):
                observation = {'via': 'unavailable', 'action_id': action_id}
        try:
            self.tasks.checkpoint(self.task_id, 'node-result:' + action_id, observation)
        except Exception as exc:
            raise UnconfirmedNodeAction('节点动作已发送但协调器回执保存未确认：' + node + '/' + action_id) from exc
        if result is None:
            raise UnconfirmedNodeAction('节点动作仍在执行或回执未确认，未重发：' + node + '/' + action_id)
        if result['ok'] is not True:
            error = result['error']; code = error.get('code')
            if code == 'control_rejected': raise ValueError('节点固定操作被拒绝：' + node)
            raise UnconfirmedNodeAction('节点动作结果未确认，保留现场核查：' + node + '/' + action_id)
        return result['result']
