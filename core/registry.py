"""登记目录保存能力与依赖，运行状态只来自设备实时采样。"""
import copy
import json
import math
from .database import Database, canonical
from .modes import identifier

SCHEMA = '''CREATE TABLE IF NOT EXISTS registry_revisions(revision INTEGER PRIMARY KEY,payload TEXT NOT NULL);'''


def nonnegative(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def validate_registry(data):
    if not isinstance(data, dict) or set(data) != {'version', 'nodes', 'services'} or type(data['version']) is not int or data['version'] != 1:
        raise ValueError('登记目录格式或版本无效')
    nodes, services = data['nodes'], data['services']
    if not isinstance(nodes, dict) or not 1 <= len(nodes) <= 32 or not isinstance(services, dict) or len(services) > 128:
        raise ValueError('登记节点或服务数量无效')
    for key, spec in nodes.items():
        if not identifier(key) or not isinstance(spec, dict) or set(spec) != {'label', 'role', 'reserved_memory_gib'}:
            raise ValueError('登记节点字段无效')
        if not isinstance(spec['label'], str) or not 1 <= len(spec['label']) <= 80 or spec['role'] not in ('spark', 'integration', 'guard') or not nonnegative(spec['reserved_memory_gib']):
            raise ValueError('节点名称、类型或资源保留无效')
    fields = {'label', 'node', 'driver', 'members', 'allocations', 'depends_on', 'protected', 'claims', 'actions'}
    actual_bindings = set()
    for key, spec in services.items():
        if not identifier(key) or not isinstance(spec, dict) or set(spec) != fields:
            raise ValueError('登记服务字段无效，不允许命令或脚本字段')
        if not isinstance(spec['label'], str) or not 1 <= len(spec['label']) <= 80 or spec['node'] not in nodes:
            raise ValueError('服务名称或主节点无效')
        if spec['driver'] not in ('legacy_engine', 'legacy_video', 'legacy_route', 'observe') or type(spec['protected']) is not bool:
            raise ValueError('服务驱动或保护配置无效')
        members, allocations = spec['members'], spec['allocations']
        if not isinstance(members, dict) or not members or spec['node'] not in members or not all(n in nodes and identifier(binding) for n, binding in members.items()):
            raise ValueError('服务参与节点或绑定无效')
        for node, binding in members.items():
            if (node, binding) in actual_bindings:
                raise ValueError('同一实际节点绑定不能重复登记为多个服务')
            actual_bindings.add((node, binding))
        if not isinstance(allocations, dict) or set(allocations) != set(members):
            raise ValueError('必须逐参与节点登记资源预算')
        for node, reservation in allocations.items():
            if nodes[node]['role'] != 'spark' or not isinstance(reservation, dict) or len(reservation) != 1:
                raise ValueError('资源预算节点或格式无效')
            kind, value = next(iter(reservation.items()))
            if kind == 'exclusive':
                if value is not True: raise ValueError('独占保留必须显式启用')
            elif kind not in ('fraction', 'gib') or not nonnegative(value) or (kind == 'fraction' and value > 1):
                raise ValueError('资源预算数值无效')
        dependencies = spec['depends_on']
        if not isinstance(dependencies, list) or not all(isinstance(v, str) and v in services for v in dependencies) or len(set(dependencies)) != len(dependencies):
            raise ValueError('服务依赖未登记或重复')
        claims, actions = spec['claims'], spec['actions']
        if not isinstance(claims, dict) or not all(identifier(k) and identifier(v) for k, v in claims.items()):
            raise ValueError('兼容关系声明无效')
        if not isinstance(actions, list) or len(set(actions)) != len(actions) or not set(actions) <= {'start', 'stop'}:
            raise ValueError('服务动作能力无效')
    visited, visiting = set(), set()
    def visit(key):
        if key in visiting: raise ValueError('服务依赖形成循环')
        if key in visited: return
        visiting.add(key)
        for dependency in services[key]['depends_on']: visit(dependency)
        visiting.remove(key); visited.add(key)
    for key in services: visit(key)


class RegistryStore(Database):
    def __init__(self, path):
        super().__init__(path, SCHEMA)

    def get(self, revision=None):
        with self.connect() as db:
            row = db.execute('SELECT payload FROM registry_revisions ORDER BY revision DESC LIMIT 1').fetchone() if revision is None else db.execute('SELECT payload FROM registry_revisions WHERE revision=?', (revision,)).fetchone()
            if row is None: return None
            return json.loads(row['payload'])

    def save(self, document, expected_revision):
        with self.connect(write=True) as db:
            return self._save(db, document, expected_revision)

    @staticmethod
    def _save(db, document, expected_revision):
        validate_registry(document)
        latest = db.execute('SELECT COALESCE(MAX(revision),0) FROM registry_revisions').fetchone()[0]
        if type(expected_revision) is not int or latest != expected_revision:
            raise ValueError('登记目录修订冲突')
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tasks'").fetchone():
            if db.execute("SELECT 1 FROM tasks WHERE status NOT IN ('succeeded','failed','cancelled','rolled_back') LIMIT 1").fetchone():
                raise ValueError('存在待执行或待核查任务，不能更改登记目录')
        payload = dict(document, revision=latest + 1)
        db.execute('INSERT INTO registry_revisions VALUES (?,?)', (latest + 1, canonical(payload)))
        return payload


def build_catalog(registry, observed):
    result = {'registry_revision': registry['revision'], 'nodes': {}, 'services': {},
              'guard_nodes': [key for key, value in registry['nodes'].items() if value['role'] == 'guard']}
    for key, spec in registry['nodes'].items():
        sample = observed.get(key, {})
        total = sample.get('memory', {}).get('total')
        memory_gib = total / 1024 ** 3 if nonnegative(total) and total > 0 else None
        result['nodes'][key] = dict(spec, online=sample.get('online') is True,
                                   memory_gib=memory_gib, sampled_at=sample.get('observed_at'),
                                   error=sample.get('error'))
    for key, spec in registry['services'].items():
        readings = [observed.get(node, {}).get('services', {}).get(binding, {})
                    if observed.get(node, {}).get('online') is True else {}
                    for node, binding in spec['members'].items()]
        states = [r.get('state', 'unknown') for r in readings]
        if all(s == 'stopped' for s in states): state = 'stopped'
        elif all(s == 'running' for s in states): state = 'running' if all(r.get('ready') is True for r in readings) else 'loading'
        else: state = 'unknown'
        allocations = {}
        for node, reservation in spec['allocations'].items():
            total = result['nodes'][node]['memory_gib']
            kind, value = next(iter(reservation.items()))
            if kind == 'gib': allocations[node] = value
            elif total is None: allocations[node] = None
            elif kind == 'fraction': allocations[node] = total * value
            else: allocations[node] = max(0, total - result['nodes'][node]['reserved_memory_gib'])
        result['services'][key] = dict(copy.deepcopy(spec), state=state, allocations=allocations,
                                       model=next((r.get('model') for r in readings if r.get('model')), None))
    return result
