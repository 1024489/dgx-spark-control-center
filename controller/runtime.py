"""按实际受限节点能力装配执行器；不因存在连接配置自动获得控制权。"""
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .fleet import run_isolated
from .legacy import LegacyModeAdapter
from .node_client import NodeController, load_control


class ConfiguredModeFactory:
    def __init__(self, service, root, *, home=None, runner=run_isolated):
        self.service, self.root, self.home, self.runner = service, Path(root), home, runner
        client = NodeController(root, home=home, runner=runner)
        if client.control['enabled'] is not True: raise ValueError('协调服务控制配置未启用')
        self.control, self.fleet = client.control, client.fleet
        self.generation = client.control['generation']
        self.check_nodes(client)

    def check_nodes(self, client):
        with ThreadPoolExecutor(max_workers=3) as pool:
            capabilities = list(pool.map(client.capabilities, self.control['roles'].values()))
        for caps in capabilities:
            if caps.get('enabled') is not True or caps.get('component_version') not in ('0.5.0', '0.6.0', '0.7.0', '0.8.0','0.9.0','0.10.0','0.10.1','0.10.2','0.10.3','0.11.0','0.12.0','0.13.0','0.14.0','0.15.0','0.16.0') or not isinstance(caps.get('component_digest'), str) or not re.fullmatch(r'[0-9a-f]{64}', caps['component_digest']) or caps.get('writer') != {'prepared': True, 'owner': 'manager', 'generation': self.generation}:
                raise ValueError('控制节点未完成交接、未启用或组件版本不兼容')

    def current_client(self, task_id=None):
        client = NodeController(self.root, self.service.tasks, task_id, home=self.home, runner=self.runner)
        if client.control != self.control or client.fleet != self.fleet: raise ValueError('执行配置或节点连接已变化，请重新交接并重启协调服务')
        return client

    def ready(self):
        try:
            self.current_client()
            return True
        except (OSError, ValueError): return False

    def __call__(self, task_id):
        try:
            client = self.current_client(task_id); task = self.service.tasks.get(task_id)
            if task['action'] != 'apply_mode' or task['status'] != 'queued' or task['payload'].get('control_generation') != self.generation:
                raise ValueError('任务类型、阶段或提交时控制权版本不匹配')
            registry = self.service.registry.get()
            if registry is None: raise ValueError('服务目录尚未登记')
            self.check_nodes(client)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError('执行前配置或能力连接检查未完成，未发送节点动作') from exc
        return LegacyModeAdapter(registry, self.service.fleet, client, self.control['roles'],
            cancelled=lambda: self.service.tasks.cancel_requested(task_id), report=lambda message: self.service.tasks.progress(task_id, message))


def configure_execution(service, root, *, home=None, runner=run_isolated):
    service.mode_adapter_factory = None; service.control_generation = None
    service.control_message = '模式控制尚未启用或未交接'
    path = Path(root) / 'control.json'
    if service.read_only or not path.exists(): return
    try:
        control = load_control(root)
        if control['enabled'] is not True: return
        factory = ConfiguredModeFactory(service, root, home=home, runner=runner)
        service.mode_adapter_factory = factory; service.control_generation = factory.generation
        service.control_message = '固定控制节点已交接，任务执行前仍会重新检查'
    except (OSError, ValueError, subprocess.SubprocessError):
        service.control_message = '模式控制配置或节点交接未通过，请检查连接和实际控制权'
