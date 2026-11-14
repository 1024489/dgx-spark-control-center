"""模式是版本化数据；预检查生成计划，不直接操作设备。"""
import hashlib
import json
import math
import re
import time
import uuid
from .database import Database, canonical

SCHEMA = '''
CREATE TABLE IF NOT EXISTS modes(id TEXT PRIMARY KEY, latest INTEGER NOT NULL, archived INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS mode_revisions(mode_id TEXT NOT NULL REFERENCES modes(id), revision INTEGER NOT NULL,
 payload TEXT NOT NULL, PRIMARY KEY(mode_id, revision));
CREATE TABLE IF NOT EXISTS mode_refs(mode_id TEXT NOT NULL, revision INTEGER NOT NULL, kind TEXT NOT NULL,
 ref_id TEXT NOT NULL, PRIMARY KEY(mode_id, revision, kind, ref_id),
 FOREIGN KEY(mode_id, revision) REFERENCES mode_revisions(mode_id, revision));
'''


def identifier(value):
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', value) is not None


def validate_mode(data):
    if not isinstance(data, dict) or set(data) != {'name', 'description', 'scope', 'desired'}:
        raise ValueError('模式字段不完整或包含不支持的字段')
    for field, maximum in [('name', 80), ('description', 2000)]:
        value = data[field]
        if not isinstance(value, str) or len(value) > maximum or any(ord(c) < 32 for c in value):
            raise ValueError('模式文本无效：' + field)
    if not data['name'].strip():
        raise ValueError('模式名称不能为空')
    scope = data['scope']
    if not isinstance(scope, list) or not scope or not all(identifier(n) for n in scope) or len(set(scope)) != len(scope):
        raise ValueError('设备范围为空、重复或无效')
    desired = data['desired']
    if not isinstance(desired, dict) or not desired or not all(identifier(k) and v in ('running', 'stopped') for k, v in desired.items()):
        raise ValueError('服务目标不能为空且只能为 running 或 stopped')


def recovery_mode_fingerprint(mode):
    """完整模式修订摘要；该摘要本身不是批准凭据。"""
    if not isinstance(mode,dict) or set(mode)!={'id','revision','catalog_revision','name','description','scope','desired'} or not identifier(mode['id']) or type(mode['revision']) is not int or mode['revision']<1 or type(mode['catalog_revision']) is not int or mode['catalog_revision']<1:raise ValueError('恢复模式身份、修订或登记目录无效')
    validate_mode({k:mode[k] for k in ('name','description','scope','desired')})
    return hashlib.sha256(canonical(mode).encode()).hexdigest()


def require_recovery_mode_approval(mode,*,latest_revision,archived,catalog_revision,approval):
    """核对可信审批记录的绑定；不创建审批、不授权节点执行。"""
    digest=recovery_mode_fingerprint(mode)
    if type(latest_revision) is not int or latest_revision!=mode['revision'] or archived is not False or type(catalog_revision) is not int or catalog_revision!=mode['catalog_revision']:raise ValueError('模式已归档、修订或登记目录已变化')
    required={'approval_id','purpose','mode_id','revision','mode_sha256','catalog_revision','approved_by','status'}
    if not isinstance(approval,dict) or set(approval)!=required or not identifier(approval['approval_id']) or approval['purpose']!='maintenance_recovery' or approval['status']!='approved' or approval['mode_id']!=mode['id'] or type(approval['revision']) is not int or approval['revision']!=mode['revision'] or approval['mode_sha256']!=digest or type(approval['catalog_revision']) is not int or approval['catalog_revision']!=catalog_revision or not isinstance(approval['approved_by'],str) or not approval['approved_by'].strip() or len(approval['approved_by'])>200 or any(ord(c)<32 for c in approval['approved_by']):raise ValueError('缺少绑定当前模式修订的有效恢复批准')
    return digest


class ModeStore(Database):
    def __init__(self, path):
        super().__init__(path, SCHEMA)

    def save(self, data, mode_id=None, expected_revision=None, catalog_revision=None):
        with self.connect(write=True) as db:
            return self._save(db, data, mode_id, expected_revision, catalog_revision)

    @staticmethod
    def _save(db, data, mode_id=None, expected_revision=None, catalog_revision=None):
        validate_mode(data)
        if mode_id is None:
            mode_id, revision = uuid.uuid4().hex, 1
            db.execute('INSERT INTO modes(id,latest) VALUES (?,?)', (mode_id, revision))
        else:
            row = db.execute('SELECT latest,archived FROM modes WHERE id=?', (mode_id,)).fetchone()
            if row is None or row['archived']:
                raise ValueError('模式不存在或已归档')
            if type(expected_revision) is not int or expected_revision != row['latest']:
                raise ValueError('修订冲突，请重新读取后编辑')
            if catalog_revision is None:
                previous = db.execute('SELECT payload FROM mode_revisions WHERE mode_id=? AND revision=?', (mode_id, row['latest'])).fetchone()
                catalog_revision = json.loads(previous['payload']).get('catalog_revision')
            revision = row['latest'] + 1
            db.execute('UPDATE modes SET latest=? WHERE id=?', (revision, mode_id))
        payload = dict(data, id=mode_id, revision=revision)
        if catalog_revision is not None:
            if type(catalog_revision) is not int or catalog_revision < 1:
                raise ValueError('登记目录修订无效')
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='registry_revisions'").fetchone():
                latest = db.execute('SELECT MAX(revision) FROM registry_revisions').fetchone()[0]
                if latest is not None and latest != catalog_revision:
                    raise ValueError('登记目录已变化，请刷新目录后再保存模式修订')
            payload['catalog_revision'] = catalog_revision
        db.execute('INSERT INTO mode_revisions VALUES (?,?,?)', (mode_id, revision, canonical(payload)))
        return payload

    def get(self, mode_id, revision):
        with self.connect() as db:
            row = db.execute('SELECT payload FROM mode_revisions WHERE mode_id=? AND revision=?', (mode_id, revision)).fetchone()
            if row is None:
                raise ValueError('模式修订不存在')
            return json.loads(row['payload'])

    def list(self):
        with self.connect() as db:
            rows = db.execute('SELECT r.payload FROM modes m JOIN mode_revisions r ON m.id=r.mode_id AND m.latest=r.revision WHERE m.archived=0 ORDER BY m.id').fetchall()
            return [json.loads(row['payload']) for row in rows]

    def clone(self, mode_id, revision, name):
        payload = self.get(mode_id, revision)
        return self.save({**{k: payload[k] for k in ('name', 'description', 'scope', 'desired')}, 'name': name}, catalog_revision=payload.get('catalog_revision'))

    def reference(self, mode_id, revision, kind, ref_id):
        with self.connect(write=True) as db:
            db.execute('INSERT OR IGNORE INTO mode_refs VALUES (?,?,?,?)', (mode_id, revision, kind, ref_id))

    def archive(self, mode_id):
        with self.connect(write=True) as db:
            if not db.execute('UPDATE modes SET archived=1 WHERE id=?', (mode_id,)).rowcount:
                raise ValueError('模式不存在')

    def delete(self, mode_id):
        with self.connect(write=True) as db:
            if db.execute('SELECT 1 FROM mode_refs WHERE mode_id=? LIMIT 1', (mode_id,)).fetchone():
                raise ValueError('模式仍被引用，不能删除')
            db.execute('DELETE FROM mode_revisions WHERE mode_id=?', (mode_id,))
            if not db.execute('DELETE FROM modes WHERE id=?', (mode_id,)).rowcount:
                raise ValueError('模式不存在')


def plan_mode(data, catalog):
    validate_mode({k: v for k, v in data.items() if k not in ('id', 'revision', 'catalog_revision')})
    if catalog.get('registry_revision') is not None and data.get('catalog_revision') is None:
        raise ValueError('模式尚未绑定登记目录，请编辑并保存新修订')
    if data.get('catalog_revision') is not None and data['catalog_revision'] != catalog.get('registry_revision'):
        raise ValueError('登记目录已变化，请创建绑定新目录的模式修订')
    nodes, services = catalog['nodes'], catalog['services']
    scope, desired = data['scope'], data['desired']

    def check_node(node):
        if node not in nodes or nodes[node].get('online') is not True:
            raise ValueError('设备离线或状态未知：' + node)
        sampled = nodes[node].get('sampled_at')
        if type(sampled) not in (float, int) or not math.isfinite(sampled) or not -5 <= time.time() - sampled <= 30:
            raise ValueError('设备采样缺失或过期：' + node)

    for node in set(scope) | set(catalog.get('guard_nodes', [])):
        check_node(node)
    def allocations(service):
        return service.get('allocations', {service['node']: service.get('memory_gib')})

    final = {key: service.get('state') for key, service in services.items()}
    for key, state in desired.items():
        if key not in services or not set(allocations(services[key])) <= set(scope):
            raise ValueError('服务未登记或不在设备范围：' + key)
        if state == 'stopped' and services[key].get('protected'):
            raise ValueError('服务受保护，不能停止：' + key)
        final[key] = state
        action = 'start' if state == 'running' else 'stop'
        if services[key].get('state') != state and action not in services[key].get('actions', ['start', 'stop']):
            raise ValueError('服务未登记该操作能力：' + key)
    ordered, visiting, visited = [], set(), set()
    relevant = set(desired)
    changed = {key for key in desired if services[key].get('state') != desired[key]}
    # 变更的反向依赖也受影响；无关设备上的故障不阻塞独立模式。
    while True:
        dependents = {key for key, service in services.items()
                      if set(service.get('depends_on', [])) & changed}
        expanded = changed | dependents
        if expanded == changed:
            break
        changed = expanded
    relevant |= changed

    def visit(key):
        if key in visiting:
            raise ValueError('服务依赖形成循环')
        if key in visited:
            return
        if key not in services:
            raise ValueError('服务依赖未登记：' + key)
        for node in allocations(services[key]): check_node(node)
        if services[key].get('state') not in ('running', 'stopped'):
            raise ValueError('依赖或目标服务状态未知：' + key)
        visiting.add(key)
        for dependency in services[key].get('depends_on', []):
            visit(dependency)
            if final[key] == 'running' and final[dependency] != 'running':
                raise ValueError('服务依赖未运行：' + dependency)
        visiting.remove(key); visited.add(key); ordered.append(key)

    for key in sorted(relevant):
        visit(key)
    claim_resources = {resource for key, service in services.items()
                       if key in visited or set(allocations(service)) & set(scope)
                       for resource in service.get('claims', {})}
    claims = {}
    for key, service in services.items():
        if not set(service.get('claims', {})) & claim_resources: continue
        for node in allocations(service): check_node(node)
        if final[key] not in ('running', 'stopped'):
            raise ValueError('相关共享资源占用状态未知：' + key)
        if final[key] != 'running': continue
        for resource, value in service.get('claims', {}).items():
            if resource not in claim_resources: continue
            if resource in claims and claims[resource] != value:
                raise ValueError('服务资源配置不兼容：' + resource)
            claims[resource] = value
    estimates = {}
    for node in scope:
        total = nodes[node].get('memory_gib')
        reserved = nodes[node].get('reserved_memory_gib', 0)
        if any(type(v) not in (float, int) or not math.isfinite(v) or v < 0 for v in (total, reserved)):
            raise ValueError('节点资源预算未知：' + node)
        required = reserved
        for key, service in services.items():
            if node not in allocations(service):
                continue
            if service.get('state') not in ('running', 'stopped'):
                raise ValueError('服务状态未知或正在加载：' + key)
            if final[key] == 'running':
                memory = allocations(service)[node]
                if type(memory) not in (int, float) or not math.isfinite(memory) or memory < 0:
                    raise ValueError('服务资源估计未知：' + key)
                required += memory
        if required > total:
            raise ValueError('节点资源预算不足：' + node)
        estimates[node] = required
    stopping = [key for key in reversed(ordered) if key in desired and services[key]['state'] != desired[key] and desired[key] == 'stopped']
    starting = [key for key in ordered if key in desired and services[key]['state'] != desired[key] and desired[key] == 'running']
    steps = [{'service': key, 'node': services[key]['node'], 'action': 'stop' if key in stopping else 'start'} for key in stopping + starting]
    return {'steps': steps, 'estimated_memory_gib': estimates, 'scope': list(scope), 'desired': dict(desired),
            'lock_resources': sorted({'service:' + key for key in visited}
                                     | {'node:' + node for key in visited for node in allocations(services[key])}
                                     | {'guard:' + node for node in catalog.get('guard_nodes', [])}
                                     | {'profile:' + resource for resource in claim_resources})}
