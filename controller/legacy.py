"""既有引擎、视频和路由的固定驱动；运行模式名称不参与执行逻辑。"""
import copy
import math
import time
from concurrent.futures import ThreadPoolExecutor

from core.registry import build_catalog, validate_registry
from .errors import UnconfirmedNodeAction


def count(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError('请求或队列计数未知，不能确认排空')
    return value


class LegacyModeAdapter:
    """每个任务创建一个实例；同一任务的补偿继续使用其原始入口基线。"""
    def __init__(self, registry, reader, client, roles, *, sleep=time.sleep, clock=time.monotonic,
                 poll_interval=5, drain_timeout=3600, load_timeout=1500, cancelled=lambda: False, report=lambda message: None):
        validate_registry({key: value for key, value in registry.items() if key != 'revision'})
        if type(registry.get('revision')) is not int or registry['revision'] < 1:
            raise ValueError('固定驱动需要绑定登记目录修订')
        if set(roles) != {'head', 'worker', 'business'} or len(set(roles.values())) != 3 or not set(roles.values()) <= set(registry['nodes']):
            raise ValueError('既有环境节点角色不完整或重复')
        if any(registry['nodes'][roles[r]]['role'] != ('guard' if r == 'business' else 'spark') for r in roles):
            raise ValueError('既有环境与节点登记角色不匹配')
        self.registry = copy.deepcopy(registry); self.roles = dict(roles)
        self.reader, self.client = reader, client
        self.sleep, self.clock, self.poll_interval = sleep, clock, poll_interval
        self.drain_timeout, self.load_timeout = drain_timeout, load_timeout
        self.cancelled, self.report = cancelled, report
        self.origin = None; self.latest_entries = None; self.drained = False

    def snapshot(self):
        observed = self.reader.collect(self.registry['nodes'])
        catalog = build_catalog(self.registry, observed)
        entries = {}
        for role, node in self.roles.items():
            sample = observed.get(node, {}); guard = sample.get('guard') or {}
            if role == 'head': entries[node] = {'boot_id': sample.get('resources', {}).get('boot_id'), 'gates': guard.get('gates')}
            elif role == 'worker': entries[node] = {'boot_id': sample.get('resources', {}).get('boot_id'), 'blocked': (guard.get('video') or {}).get('blocked')}
            else: entries[node] = {'boot_id': guard.get('boot_id'), 'blocked': guard.get('blocked')}
        self.latest_entries = copy.deepcopy(entries)
        return dict(catalog, observed=observed, entries=entries)

    def _validate_entries(self, entries, required=None):
        for role, node in self.roles.items():
            if required is not None and node not in required: continue
            value = entries.get(node, {})
            if not isinstance(value.get('boot_id'), str) or not value['boot_id']:
                raise ValueError('节点启动身份未知：' + node)
            if role == 'head':
                gates = value.get('gates')
                if not isinstance(gates, dict) or set(gates) != {'qwen', 'deepseek'} or any(v not in ('open', 'blocked') for v in gates.values()):
                    raise ValueError('模型入口状态未知：' + node)
            elif type(value.get('blocked')) is not bool: raise ValueError('业务或视频入口状态未知：' + node)

    def _state(self, required=None):
        catalog = self.snapshot(); required = list(self.roles.values()) if required is None else required
        self._validate_entries(catalog['entries'], required)
        for node in required:
            status = catalog['nodes'][node]; sampled = status.get('sampled_at')
            if status.get('online') is not True or type(sampled) not in (int, float) or not math.isfinite(sampled) or not -5 <= time.time() - sampled <= 30:
                raise ValueError('节点采样缺失、离线或过期：' + node)
            if self.origin is not None and self.origin[node]['boot_id'] != catalog['entries'][node]['boot_id']:
                raise ValueError('排空或执行期间节点发生重启：' + node)
        return catalog

    def _call(self, node, operation, target='', guarded=False):
        preconditions = {'expected_boot': self.origin[node]['boot_id'], 'require_blocked': guarded} if guarded or operation == 'open' else {}
        value = self.client.call(node, operation, target, **preconditions)
        valid = isinstance(value, dict) and (value.get('passed') is True if operation.startswith('probe-') else value.get('ok') is True)
        if operation == 'route': valid = valid and value.get('verified') is True and value.get('mode') == target
        if not valid: raise ValueError('固定操作结果未通过校验：' + node + '/' + operation)
        return value

    def _wait(self, condition, timeout, stable=1, cancellable=False):
        deadline = self.clock() + timeout; matched = 0
        while True:
            if cancellable and self.cancelled(): raise ValueError('排空等待收到取消请求')
            matched = matched + 1 if condition() else 0
            if matched >= stable: return
            if self.clock() >= deadline: raise ValueError('等待排空或目标就绪超时，保留当前状态待核查')
            self.sleep(self.poll_interval)

    def _binding(self, node, binding):
        role = next((role for role, identity in self.roles.items() if identity == node), None)
        if role == 'head' and binding in ('qwen', 'deepseek'): return binding
        if role == 'worker' and binding in ('qwen', 'embedding'): return binding
        if role == 'worker' and binding == 'container.spark-deepseek-v4-flash': return 'deepseek'
        raise ValueError('该既有驱动不支持此节点部署绑定')

    def _spec(self, step, *, allow_protected=False):
        if not isinstance(step, dict) or set(step) != {'service', 'node', 'action'} or step['service'] not in self.registry['services']:
            raise ValueError('服务步骤未登记')
        spec = self.registry['services'][step['service']]
        if step['node'] != spec['node'] or step['action'] not in spec['actions'] or (step['action'] == 'stop' and spec['protected'] and not allow_protected):
            raise ValueError('服务步骤超出能力或保护范围')
        driver = spec['driver']
        if driver == 'legacy_engine':
            engines = {self._binding(node, binding) for node, binding in spec['members'].items()}
            if len(engines) != 1: raise ValueError('一个逻辑引擎不能混用不同部署类型')
            if 'deepseek' in engines and (set(spec['members']) != {self.roles['head'], self.roles['worker']} or spec['node'] != self.roles['head']):
                raise ValueError('既有分布式引擎必须同时登记主从参与者')
        elif driver == 'legacy_video':
            if spec['members'] != {self.roles['worker']: 'video'}: raise ValueError('视频驱动绑定无效')
        elif driver == 'legacy_route':
            if spec['members'] != {self.roles['head']: 'route'}: raise ValueError('路由驱动绑定无效')
        else: raise ValueError('该服务没有经过验证的停启驱动')
        return spec

    def drain(self, plan): self._drain(plan, cancellable=True)

    def drain_for_recovery(self, plan): self._drain(plan, cancellable=False)

    def _assert_closed(self, current):
        entries = current['entries']; head, worker, guard = (self.roles[key] for key in ('head', 'worker', 'business'))
        if any(value != 'blocked' for value in entries[head]['gates'].values()) or entries[worker]['blocked'] is not True or entries[guard]['blocked'] is not True:
            raise ValueError('模型、视频或业务入口保护未持续生效')

    def _queues_idle(self, current):
        self._assert_closed(current); total = 0
        for role, bindings in (('head', ('qwen', 'deepseek')), ('worker', ('qwen', 'embedding', 'video'))):
            for binding in bindings:
                reading = current['observed'][self.roles[role]].get('services', {}).get(binding, {})
                if reading.get('state') == 'stopped': continue
                if reading.get('state') != 'running' or reading.get('ready') is not True:
                    raise ValueError('已有引擎正在加载或状态未知，拒绝卸载')
                fields = ('running', 'waiting') if binding == 'video' else ('num_requests_running', 'num_requests_waiting')
                total += sum(count(reading.get(key)) for key in fields)
        return total == 0

    def _before_write(self):
        if not self._queues_idle(self._state()): raise ValueError('排空后又出现活动请求，停止执行新步骤')

    def _drain(self, plan, cancellable):
        for step in plan['steps']: self._spec(step)
        if self.origin is None:
            if self.latest_entries is None: self.snapshot()
            self.origin = copy.deepcopy(self.latest_entries)
        self._validate_entries(self.origin)
        if cancellable and self.cancelled(): raise ValueError('排空等待收到取消请求')
        self.drained = False; failures = []
        self.report('暂停新增业务和视频请求，保留已有工作流继续调用模型')
        # 一处入口失联仍要尝试暂停另一处，不能因第一个错误跳过业务保护。
        for node in (self.roles['worker'], self.roles['business']):
            try: self._call(node, 'block', 'all' if node == self.roles['worker'] else '')
            except UnconfirmedNodeAction: raise
            except Exception as exc: failures.append(exc)
        if failures: raise RuntimeError('新增业务或视频接入暂停未确认') from failures[0]
        def workflows_idle():
            state = self._state([self.roles['business']])['observed'][self.roles['business']]['guard']
            if state.get('blocked') is not True: raise ValueError('业务入口保护未生效')
            return count(state.get('active_workflows')) + count(state.get('db_running')) == 0
        self._wait(workflows_idle, self.drain_timeout, stable=2, cancellable=cancellable)
        self._call(self.roles['head'], 'block', 'all')
        self.report('业务工作流已结束，等待引擎与视频队列连续为空')
        self._wait(lambda: self._queues_idle(self._state()), self.drain_timeout, stable=3, cancellable=cancellable)
        self.drained = True

    def apply(self, step):
        spec = self._spec(step)
        if not self.drained: raise ValueError('入口和队列尚未排空')
        self._before_write()
        action = step['action']; service_id = step['service']; driver = spec['driver']
        self.report(('启动' if action == 'start' else '停止') + '服务：' + service_id)
        if driver == 'legacy_route':
            self._call(spec['node'], 'route', 'production' if action == 'start' else 'head', guarded=True)
        elif driver == 'legacy_video': self._call(spec['node'], action, 'video', guarded=True)
        else:
            members = {node: self._binding(node, binding) for node, binding in spec['members'].items()}
            if action == 'start' and len(members) > 1:
                with ThreadPoolExecutor(max_workers=len(members)) as pool:
                    pending = [pool.submit(self._call, node, action, binding, guarded=True) for node, binding in members.items()]
                    errors = []
                    for future in pending:
                        try: future.result()
                        except Exception as exc: errors.append(exc)
                for error in errors:
                    if isinstance(error, UnconfirmedNodeAction): raise error
                if errors: raise RuntimeError('协同启动未全部确认，按实际状态核查') from errors[0]
            else:
                for node in [spec['node']] + sorted(set(members) - {spec['node']}):
                    self._before_write()
                    self._call(node, action, members[node], guarded=True)
        expected = 'running' if action == 'start' else 'stopped'
        self._wait(lambda: self._state()['services'][service_id]['state'] == expected, self.load_timeout)
        if action == 'start' and driver == 'legacy_engine':
            for node, binding in spec['members'].items():
                if binding.startswith('container.'): continue
                self._call(node, 'probe', binding, guarded=True)

    def verify(self, desired):
        current = self._state()
        if self.drained: self._assert_closed(current)
        return all(key in current['services'] and current['services'][key]['state'] == state for key, state in desired.items())

    def _set_flags(self, entries):
        self._validate_entries(entries)
        current = self._state()
        if any(current['entries'][node]['boot_id'] != value['boot_id'] for node, value in entries.items()):
            raise ValueError('原入口启动身份变化，拒绝自动恢复')
        head, worker = (self.roles[key] for key in ('head', 'worker'))
        for engine, state in entries[head]['gates'].items(): self._call(head, 'open' if state == 'open' else 'block', engine)
        self._call(worker, 'block' if entries[worker]['blocked'] else 'open', 'all')

    def _verify_flags(self, expected):
        if self._state()['entries'] != expected: raise ValueError('入口恢复后的实际状态未通过')
        self.drained = False

    def restore_entries(self, entries):
        if self.origin is None: self.origin = copy.deepcopy(entries)
        self._state()
        self._call(self.roles['business'], 'block')
        self._set_flags(entries)
        self._finish_entries(entries)

    def _finish_entries(self, entries):
        head, guard = self.roles['head'], self.roles['business']
        if not entries[guard]['blocked']:
            current = self._state()
            active = [engine for engine, flag in entries[head]['gates'].items()
                      if flag == 'open' and current['observed'][head]['services'].get(engine, {}).get('ready') is True]
            if not active: raise ValueError('没有可验证的问答入口，保留业务暂停')
            for engine in active: self._call(guard, 'probe-' + engine, guarded=True)
        self._call(guard, 'block' if entries[guard]['blocked'] else 'open')
        self._verify_flags(entries)

    def open_entries(self, desired):
        if self.origin is None or not self.verify(desired): raise ValueError('目标服务未就绪，不开放业务入口')
        head, worker, guard = (self.roles[key] for key in ('head', 'worker', 'business'))
        entries = copy.deepcopy(self.origin); explicit_llm = False
        for key, state in desired.items():
            spec = self.registry['services'][key]
            for node, binding in spec['members'].items():
                if node == head and binding in ('qwen', 'deepseek'):
                    entries[head]['gates'][binding] = 'open' if state == 'running' else 'blocked'; explicit_llm = True
                if node == worker and binding == 'video': entries[worker]['blocked'] = state != 'running'
        current = self._state()
        active = [engine for engine, flag in entries[head]['gates'].items()
                  if flag == 'open' and current['observed'][head]['services'].get(engine, {}).get('ready') is True]
        if explicit_llm: entries[guard]['blocked'] = not active
        self._set_flags(entries)
        # 成功和恢复均先验证将开放的提供商；不恢复已归档的Dify应用。
        self._finish_entries(entries)
