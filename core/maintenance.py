"""登记范围内的维护影响分析；预览不形成电源执行授权。"""
import hashlib

from .database import canonical
from .modes import identifier
from .registry import validate_registry
from .system_versions import finite


def check_request(registry, request):
    if not isinstance(registry, dict) or set(registry) != {'version', 'nodes', 'services', 'revision'}:
        raise ValueError('维护预览需要已登记目录')
    validate_registry({key: value for key, value in registry.items() if key != 'revision'})
    if not isinstance(request, dict) or set(request) != {'action', 'nodes', 'registry_revision'}:
        raise ValueError('维护预览参数缺失或包含不支持字段')
    revision = request['registry_revision']
    if type(revision) is not int or not 1 <= revision <= 2**31 - 1 or revision != registry['revision']:
        raise ValueError('登记目录修订已变化，请重新读取')
    nodes = request['nodes']
    if request['action'] not in ('reboot', 'poweroff') or not isinstance(nodes, list) or not 1 <= len(nodes) <= 32 or not all(identifier(node) for node in nodes) or len(set(nodes)) != len(nodes):
        raise ValueError('维护动作或设备范围无效')
    if any(node not in registry['nodes'] or registry['nodes'][node]['role'] != 'spark' for node in nodes):
        raise ValueError('电源目标只能是已登记Spark设备，不能包含业务保护节点')


def maintenance_impact(registry, request, observed, coordinator_node, now):
    check_request(registry, request)
    if coordinator_node not in registry['nodes'] or registry['nodes'][coordinator_node]['role'] != 'spark':
        raise ValueError('协调节点身份未登记为Spark，不能猜测自身维护顺序')
    if not finite(now) or not isinstance(observed, dict):
        raise ValueError('维护预览时间或采样无效')
    power_nodes = sorted(request['nodes']); services = registry['services']
    affected = {key for key, spec in services.items() if set(spec['members']) & set(power_nodes)}
    while True:
        expanded = affected | {key for key, spec in services.items() if set(spec['depends_on']) & affected}
        if expanded == affected: break
        affected = expanded
    affected_nodes = set(power_nodes) | {node for key in affected for node in services[key]['members']}
    guards = sorted(node for node, spec in registry['nodes'].items() if spec['role'] == 'guard')
    order, visited = [], set()
    def visit(key):
        if key in visited: return
        for dependency in sorted(services[key]['depends_on']):
            if dependency in affected: visit(dependency)
        visited.add(key); order.append(key)
    for key in sorted(affected): visit(key)
    warnings, observations = [], {}
    for node in sorted(affected_nodes | set(guards)):
        sample = observed.get(node); sample = sample if isinstance(sample, dict) else {}
        stamp = sample.get('observed_at'); stamp = stamp if finite(stamp) else None
        status = 'unknown' if sample.get('online') is not True else 'fresh' if stamp is not None and -5 <= now - stamp <= 30 else 'stale'
        observations[node] = dict(status=status, sampled_at=stamp)
        if status != 'fresh': warnings.append(dict(code='node_state_unknown' if status == 'unknown' else 'node_sample_stale', object=node))
    projected = []
    for key in sorted(affected):
        spec = services[key]; readings = []
        for node, binding in spec['members'].items():
            sample = observed.get(node, {})
            values = sample.get('services', {}) if isinstance(sample, dict) else {}
            reading = values.get(binding, {}) if isinstance(values, dict) else {}
            readings.append(reading if isinstance(reading, dict) and observations[node]['status'] == 'fresh' else {})
        states = [value.get('state') for value in readings]
        state = 'stopped' if all(value == 'stopped' for value in states) else 'running' if all(value == 'running' for value in states) and all(value.get('ready') is True for value in readings) else 'loading' if all(value == 'running' for value in states) else 'unknown'
        if state not in ('running', 'stopped'): warnings.append(dict(code='service_state_unknown', object=key))
        if spec['protected']: warnings.append(dict(code='protected_service_affected', object=key))
        managed_stop = spec['driver'] != 'observe' and 'stop' in spec['actions']
        if not managed_stop: warnings.append(dict(code='stop_capability_unavailable', object=key))
        projected.append(dict(id=key, label=spec['label'], members=sorted(spec['members']), depends_on=sorted(spec['depends_on']), protected=spec['protected'], state=state, managed_stop=managed_stop))
    resources = ({'node:' + node for node in affected_nodes} | {'guard:' + node for node in guards}
                 | {'service:' + key for key in affected} | {'entry:managed'}
                 | {'profile:' + claim for key in affected for claim in services[key]['claims']})
    return dict(schema_version=1, scope='registered_maintenance_impact', action=request['action'], registry_revision=registry['revision'],
                registry_sha256=hashlib.sha256(canonical(registry).encode()).hexdigest(), checked_at=now,
                power_nodes=power_nodes, power_order=[node for node in power_nodes if node != coordinator_node] + ([coordinator_node] if coordinator_node in power_nodes else []),
                coordinator_targeted=coordinator_node in power_nodes, affected_nodes=sorted(affected_nodes), guard_nodes=guards,
                services=projected, dependency_stop_order=list(reversed(order)), protected_services=sorted(key for key in affected if services[key]['protected']),
                node_observations=observations, required_locks=sorted(resources), warnings=warnings,
                recovery_policy='manual', execution_available=False, drain_verified=False, power_confirmed=False, business_verified=False,
                limitations=['registered_objects_only', 'unregistered_workloads_not_checked', 'queues_not_checked', 'node_identity_and_boot_not_verified', 'no_power_command', 'not_execution_authorization'])
