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


class ModeRecoveryApprovals(ModeStore):
    """内部可信审批账本；调用方负责认证身份，不直接接收客户端审批对象。"""
    def __init__(self,path,*,daemon_lock=None):
        super().__init__(path);self.daemon_lock=daemon_lock

    def guard(self,db):
        from controller.ingress_schema import require_approval_format, require_daemon_lock
        require_daemon_lock(self.path.parent,self.daemon_lock);require_approval_format(db)
        require_daemon_lock(self.path.parent,self.daemon_lock)

    APPROVALS="CREATE TABLE mode_recovery_approvals(id TEXT PRIMARY KEY,mode_id TEXT NOT NULL,revision INTEGER NOT NULL,payload TEXT NOT NULL,status TEXT NOT NULL,approved_at REAL NOT NULL,FOREIGN KEY(mode_id,revision) REFERENCES mode_revisions(mode_id,revision))"
    REQUESTS="CREATE TABLE mode_recovery_approval_requests(actor TEXT NOT NULL,request_key TEXT NOT NULL,operation TEXT NOT NULL,body TEXT NOT NULL,result TEXT NOT NULL,created_at REAL NOT NULL,PRIMARY KEY(actor,request_key))"

    @classmethod
    def schema(cls,db,create=False):
        names={'mode_recovery_approvals':cls.APPROVALS,'mode_recovery_approval_requests':cls.REQUESTS}
        objects=db.execute("SELECT name,type,sql FROM sqlite_master WHERE lower(name) IN ('mode_recovery_approvals','mode_recovery_approval_requests')").fetchall()
        if not objects and create:
            for sql in names.values():db.execute(sql)
            objects=db.execute("SELECT name,type,sql FROM sqlite_master WHERE lower(name) IN ('mode_recovery_approvals','mode_recovery_approval_requests')").fetchall()
        if not objects:return False
        normalize=lambda sql:re.sub(r'[\s"`\[\];]','',sql.lower())
        if len(objects)!=2 or any(row[0] not in names or row[1]!='table' or normalize(row[2])!=normalize(names[row[0]]) for row in objects) or db.execute("SELECT 1 FROM sqlite_master WHERE type IN ('trigger','index') AND sql IS NOT NULL AND lower(tbl_name) IN ('mode_recovery_approvals','mode_recovery_approval_requests')").fetchone():raise ValueError('恢复审批账本结构未知')
        return True

    @staticmethod
    def authorize(actor,authority,*,write=True):
        if not isinstance(actor,str) or not actor.strip() or len(actor)>200 or any(ord(c)<32 for c in actor):raise ValueError('审批身份无效')
        value=authority(actor)
        if not isinstance(value,dict) or value.get('role')!='admin' or type(value.get('read_only')) is not bool or write and value['read_only'] is not False:raise ValueError('恢复审批需要当前管理员')

    @staticmethod
    def current(db,mode_id,revision):
        if not identifier(mode_id) or type(revision) is not int or revision<1:raise ValueError('模式身份或修订无效')
        row=db.execute('SELECT m.latest,m.archived,r.payload FROM modes m JOIN mode_revisions r ON r.mode_id=m.id AND r.revision=? WHERE m.id=?',(revision,mode_id)).fetchone()
        catalog=db.execute('SELECT MAX(revision) FROM registry_revisions').fetchone() if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='registry_revisions'").fetchone() else None
        if row is None or row['latest']!=revision or row['archived']!=0 or catalog is None or catalog[0] is None:raise ValueError('模式修订、归档或登记目录不可用于恢复')
        mode=json.loads(row['payload']);digest=recovery_mode_fingerprint(mode)
        if mode['id']!=mode_id or mode['revision']!=revision or mode['catalog_revision']!=catalog[0]:raise ValueError('模式与当前登记目录不符')
        return mode,digest,catalog[0]

    @staticmethod
    def request(db,actor,key,operation,body):
        if not isinstance(key,str) or not key.strip() or len(key)>200 or any(ord(c)<32 for c in key):raise ValueError('审批请求编号无效')
        row=db.execute('SELECT operation,body,result FROM mode_recovery_approval_requests WHERE actor=? AND request_key=?',(actor,key)).fetchone()
        if row is None:return None
        if row['operation']!=operation or row['body']!=canonical(body):raise ValueError('审批请求编号已用于其他操作')
        return json.loads(row['result'])

    @staticmethod
    def approval_version(db,mode_id):
        version=0
        for row in db.execute('SELECT operation,result FROM mode_recovery_approval_requests'):
            result=json.loads(row['result'])
            if row['operation'] not in ('approve','revoke','fence') or not isinstance(result,dict) or not identifier(result.get('mode_id')):raise ValueError('恢复审批历史记录无效')
            if result['mode_id']==mode_id:version+=1
        return version

    def fence(self,actor,key,mode_id,revision,authority,*,expected_approval_version):
        """为此前未知请求建立迟到屏障；不批准或撤销模式。"""
        if type(expected_approval_version) is not int or expected_approval_version<0:raise ValueError('审批状态版本无效')
        body=dict(mode_id=mode_id,revision=revision,approval_version=expected_approval_version)
        with self.connect(write=True,exclusive=True) as db:
            self.authorize(actor,authority);self.guard(db);prior=self.request(db,actor,key,'fence',body)
            if prior is not None:self.authorize(actor,authority);return prior
            self.current(db,mode_id,revision)
            if self.approval_version(db,mode_id)!=expected_approval_version:raise ValueError('审批状态已变化，请重新预览')
            result=dict(mode_id=mode_id,revision=revision,approval_version=expected_approval_version+1)
            self.authorize(actor,authority)
            self.guard(db);self.authorize(actor,authority)
            db.execute('INSERT INTO mode_recovery_approval_requests VALUES (?,?,?,?,?,?)',(actor,key,'fence',canonical(body),canonical(result),time.time()))
        return result

    def approve(self,actor,key,mode_id,revision,authority,*,expected_sha256,expected_catalog_revision,expected_approval_version):
        if not isinstance(expected_sha256,str) or re.fullmatch(r'[0-9a-f]{64}',expected_sha256) is None or type(expected_catalog_revision) is not int or expected_catalog_revision<1:raise ValueError('审批需要明确模式摘要及登记目录')
        if type(expected_approval_version) is not int or expected_approval_version<0:raise ValueError('审批状态版本无效')
        body=dict(mode_id=mode_id,revision=revision,mode_sha256=expected_sha256,catalog_revision=expected_catalog_revision,approval_version=expected_approval_version)
        with self.connect(write=True,exclusive=True) as db:
            self.authorize(actor,authority);self.guard(db);prior=self.request(db,actor,key,'approve',body)
            if prior is not None:self.authorize(actor,authority);return prior
            mode,digest,catalog=self.current(db,mode_id,revision)
            if self.approval_version(db,mode_id)!=expected_approval_version:raise ValueError('审批状态已变化，请重新预览')
            if digest!=expected_sha256 or catalog!=expected_catalog_revision:raise ValueError('审批前模式内容或登记目录已变化')
            if db.execute("SELECT 1 FROM mode_recovery_approvals WHERE mode_id=? AND revision=? AND status='approved'",(mode_id,revision)).fetchone():raise ValueError('该模式修订已有有效批准')
            result=dict(approval_id=uuid.uuid4().hex,purpose='maintenance_recovery',mode_id=mode_id,revision=revision,mode_sha256=digest,catalog_revision=catalog,approved_by=actor,status='approved')
            self.authorize(actor,authority);now=time.time()
            self.guard(db);self.authorize(actor,authority)
            db.execute('INSERT INTO mode_recovery_approvals VALUES (?,?,?,?,?,?)',(result['approval_id'],mode_id,revision,canonical(result),'approved',now))
            db.execute('INSERT INTO mode_recovery_approval_requests VALUES (?,?,?,?,?,?)',(actor,key,'approve',canonical(body),canonical(result),now))
            db.execute('INSERT OR IGNORE INTO mode_refs VALUES (?,?,?,?)',(mode_id,revision,'recovery-approval',result['approval_id']))
        return result

    def revoke(self,actor,key,approval_id,authority,*,expected_approval_version):
        if not identifier(approval_id):raise ValueError('审批编号无效')
        if type(expected_approval_version) is not int or expected_approval_version<0:raise ValueError('审批状态版本无效')
        body=dict(approval_id=approval_id,approval_version=expected_approval_version)
        with self.connect(write=True,exclusive=True) as db:
            self.authorize(actor,authority)
            self.guard(db)
            prior=self.request(db,actor,key,'revoke',body)
            if prior is not None:self.authorize(actor,authority);return prior
            row=db.execute('SELECT * FROM mode_recovery_approvals WHERE id=?',(approval_id,)).fetchone()
            if row is None or row['status']!='approved':raise ValueError('恢复批准不存在或已撤销')
            if self.approval_version(db,row['mode_id'])!=expected_approval_version:raise ValueError('审批状态已变化，请重新预览')
            result=json.loads(row['payload']);result['status']='revoked';self.authorize(actor,authority);now=time.time()
            self.guard(db);self.authorize(actor,authority)
            db.execute("UPDATE mode_recovery_approvals SET status='revoked',payload=? WHERE id=?",(canonical(result),approval_id))
            db.execute('INSERT INTO mode_recovery_approval_requests VALUES (?,?,?,?,?,?)',(actor,key,'revoke',canonical(body),canonical(result),now))
        return result

    def preview(self,actor,mode_id,revision,authority):
        """只读取当前模式及当前批准，不创建批准或执行计划。"""
        with self.connect() as db:
            self.authorize(actor,authority,write=False);mode,digest,catalog=self.current(db,mode_id,revision)
            approval=None;approval_version=0
            if self.schema(db):
                approval_version=self.approval_version(db,mode_id)
                rows=db.execute("SELECT id FROM mode_recovery_approvals WHERE mode_id=? AND revision=? AND status='approved'",(mode_id,revision)).fetchall()
                if rows:approval=self.active_db(db,mode_id,revision)
            self.authorize(actor,authority,write=False)
            return dict(mode=mode,mode_sha256=digest,catalog_revision=catalog,approval=approval,approval_version=approval_version,execution_available=False)

    @classmethod
    def active_db(cls,db,mode_id,revision):
        """由调用方在同一事务中核对审批与后续受理。"""
        if not db.in_transaction:raise ValueError('恢复审批核对需要调用方事务')
        if not cls.schema(db):raise ValueError('恢复审批记录不存在')
        mode,digest,catalog=cls.current(db,mode_id,revision)
        rows=db.execute("SELECT * FROM mode_recovery_approvals WHERE mode_id=? AND revision=? AND status='approved'",(mode_id,revision)).fetchall()
        if len(rows)!=1:raise ValueError('恢复模式没有唯一有效批准')
        result=json.loads(rows[0]['payload'])
        if result.get('approval_id')!=rows[0]['id']:raise ValueError('恢复批准记录不一致')
        require_recovery_mode_approval(mode,latest_revision=revision,archived=False,catalog_revision=catalog,approval=result)
        return result

    def active(self,mode_id,revision):
        with self.connect() as db:return self.active_db(db,mode_id,revision)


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
