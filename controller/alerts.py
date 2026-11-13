"""显式规则的持久告警；缺失观察不能完成持续时间或恢复。"""
import json
import math
import time
import uuid

from core.database import canonical
from core.modes import identifier
from .store import TaskStore

ACTIONS = frozenset(('alert_rule_save', 'alert_acknowledge', 'alert_silence'))
NODE_METRICS = frozenset(('node_unreachable', 'memory_percent', 'disk_free_gib', 'temperature_c', 'collector_error'))
SERVICE_METRICS = frozenset(('service_unready', 'queue_waiting'))
BOOLEAN_METRICS = frozenset(('node_unreachable', 'service_unready', 'collector_error'))
MAX_GAP = 30
MAX_REVISION = 2**31-1
SCHEMA = '''
CREATE TABLE IF NOT EXISTS alert_rules(id TEXT PRIMARY KEY,revision INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS alert_rule_revisions(rule_id TEXT NOT NULL REFERENCES alert_rules(id),
 revision INTEGER NOT NULL,payload TEXT NOT NULL,PRIMARY KEY(rule_id,revision));
CREATE TABLE IF NOT EXISTS alert_states(rule_id TEXT PRIMARY KEY REFERENCES alert_rules(id),payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS alert_incidents(seq INTEGER PRIMARY KEY AUTOINCREMENT,id TEXT UNIQUE NOT NULL,
 rule_id TEXT NOT NULL,rule_revision INTEGER NOT NULL,opened_at REAL NOT NULL,resolved_at REAL,
 close_reason TEXT,version INTEGER NOT NULL,acknowledged_by TEXT,acknowledged_at REAL,silenced_until REAL,
 FOREIGN KEY(rule_id,rule_revision) REFERENCES alert_rule_revisions(rule_id,revision));
CREATE UNIQUE INDEX IF NOT EXISTS alert_active_rule ON alert_incidents(rule_id) WHERE resolved_at IS NULL;
CREATE TABLE IF NOT EXISTS alert_events(seq INTEGER PRIMARY KEY AUTOINCREMENT,rule_id TEXT NOT NULL REFERENCES alert_rules(id),
 incident_id TEXT REFERENCES alert_incidents(id),kind TEXT NOT NULL,at REAL NOT NULL,actor TEXT,payload TEXT NOT NULL);
'''


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def timestamp(value):
    if not number(value) or value < 0: raise ValueError('告警时间无效')
    return value


def fields(value, required):
    if not isinstance(value, dict) or set(value) != set(required): raise ValueError('告警字段缺失或不支持')


def revision(value, zero=False):
    if type(value) is not int or not (0 if zero else 1) <= value < MAX_REVISION: raise ValueError('告警修订或版本无效')


def check_payload(action, payload):
    if action == 'alert_rule_save':
        fields(payload, ('rule_id', 'expected_revision', 'catalog_revision', 'document'))
        if not identifier(payload['rule_id']): raise ValueError('告警规则身份无效')
        revision(payload['expected_revision'], True); revision(payload['catalog_revision'])
        value = payload['document']
        fields(value, ('name', 'metric', 'target', 'threshold', 'clear_threshold', 'for_seconds', 'recover_seconds', 'enabled'))
        if not isinstance(value['name'], str) or not value['name'].strip() or len(value['name']) > 80 or any(ord(c) < 32 for c in value['name']): raise ValueError('告警名称无效')
        if value['metric'] not in NODE_METRICS | SERVICE_METRICS or not identifier(value['target']): raise ValueError('告警类型或目标无效')
        if type(value['enabled']) is not bool: raise ValueError('告警启用标志无效')
        for key in ('for_seconds', 'recover_seconds'):
            if type(value[key]) is not int or not 0 <= value[key] <= 86400: raise ValueError('告警持续时间无效')
        high, clear = value['threshold'], value['clear_threshold']
        if not number(high) or not number(clear) or min(high, clear) < 0: raise ValueError('告警阈值无效')
        if value['metric'] in BOOLEAN_METRICS:
            if high != 1 or clear != 0: raise ValueError('状态规则阈值固定为异常1和正常0')
        elif value['metric'] == 'disk_free_gib':
            if clear <= high: raise ValueError('磁盘恢复阈值须高于触发阈值')
        elif clear >= high: raise ValueError('恢复阈值须低于触发阈值')
        if value['metric'] == 'memory_percent' and high > 100 or value['metric'] == 'temperature_c' and high > 150: raise ValueError('告警阈值超出指标范围')
    elif action in ('alert_acknowledge', 'alert_silence'):
        fields(payload, ('incident_id', 'expected_version', 'seconds') if action == 'alert_silence' else ('incident_id', 'expected_version'))
        if not identifier(payload['incident_id']): raise ValueError('告警事件身份无效')
        revision(payload['expected_version'])
        if action == 'alert_silence' and (type(payload['seconds']) is not int or not 0 <= payload['seconds'] <= 86400): raise ValueError('静默时间超出范围')
    else: raise ValueError('不支持的告警动作')


def object_value(value):
    return value if isinstance(value, dict) else {}


def measure(rule, registry, observed, *, now):
    """仅保留固定原因码、数值及时间，不保存原始错误或设备响应。"""
    metric, target = rule['metric'], rule['target']
    def result(value=None, at=None, reason='missing'):
        return {'value': value, 'sample_at': at, 'reason': reason}
    def fresh(node):
        sample = object_value(observed.get(node))
        at = sample.get('observed_at')
        return sample.get('online') is True and sample.get('node_id') == node and number(at) and 0 <= now-at <= MAX_GAP
    if metric in NODE_METRICS:
        sample = object_value(observed.get(target))
        if sample.get('online') is False:
            return result(1, now, 'valid') if metric in ('node_unreachable', 'collector_error') else result(reason='unreachable')
        if not fresh(target):
            return result(1, now, 'valid') if metric == 'collector_error' else result(reason='stale_or_missing')
        at, resources = sample['observed_at'], object_value(sample.get('resources'))
        if metric == 'node_unreachable': return result(0, at, 'valid')
        if metric == 'collector_error':
            resource_at = resources.get('sampled_at')
            invalid_resources = registry['nodes'][target]['role'] == 'spark' and (not isinstance(resources.get('errors'), dict) or not number(resource_at) or not 0 <= now-resource_at <= MAX_GAP)
            return result(int(invalid_resources or bool(resources.get('errors')) or sample.get('identity_matches') is False), at, 'valid')
        if metric == 'memory_percent':
            memory = object_value(sample.get('memory')); total, available = memory.get('total'), memory.get('available')
            if not number(total) or not number(available) or total <= 0 or not 0 <= available <= total: return result()
            return result(100*(total-available)/total, at, 'valid')
        resource_at = resources.get('sampled_at')
        if not number(resource_at) or not 0 <= now-resource_at <= MAX_GAP: return result(reason='stale_or_missing')
        if metric == 'disk_free_gib':
            disk = object_value(resources.get('disk')); total, free = disk.get('total'), disk.get('free')
            if not number(total) or not number(free) or total <= 0 or not 0 <= free <= total: return result()
            return result(free/1024**3, min(at, resource_at), 'valid')
        value = object_value(resources.get('gpu')).get('temperature_c')
        return result(value, min(at, resource_at), 'valid') if number(value) and 0 <= value <= 150 else result()
    service = object_value(object_value(registry.get('services')).get(target))
    members = object_value(service.get('members'))
    if not members: return result(reason='not_registered')
    nodes = [service.get('node')] if metric == 'queue_waiting' else list(members)
    if not all(fresh(node) for node in nodes): return result(reason='stale_or_missing')
    readings = [object_value(object_value(observed[node].get('services')).get(members.get(node))) for node in nodes]
    at = min(observed[node]['observed_at'] for node in nodes)
    if metric == 'queue_waiting':
        reading = readings[0]
        if reading.get('state') != 'running' or reading.get('ready') is not True: return result()
        value = reading.get('num_requests_waiting') if 'num_requests_waiting' in reading else reading.get('waiting')
        return result(value, at, 'valid') if number(value) and value >= 0 else result()
    if not all(r.get('state') in ('running', 'stopped') and type(r.get('ready')) is bool for r in readings): return result()
    return result(int(not all(r['state'] == 'running' and r['ready'] for r in readings)), at, 'valid')


class AlertStore(TaskStore):
    def __init__(self, path):
        super().__init__(path)
        with self.connect() as db: db.executescript(SCHEMA)

    @staticmethod
    def _rule(db, rule_id, version=None):
        if version is None:
            row = db.execute('SELECT revision FROM alert_rules WHERE id=?', (rule_id,)).fetchone()
            if row is None: raise ValueError('告警规则不存在')
            version = row[0]
        row = db.execute('SELECT payload FROM alert_rule_revisions WHERE rule_id=? AND revision=?', (rule_id, version)).fetchone()
        if row is None: raise ValueError('告警规则修订不存在')
        return json.loads(row[0])

    def rule(self, rule_id, version=None):
        with self.connect() as db: return self._rule(db, rule_id, version)

    def rules(self):
        with self.connect() as db: return [self._rule(db, row[0]) for row in db.execute('SELECT id FROM alert_rules ORDER BY id')]

    def states(self):
        with self.connect() as db: return [dict(json.loads(row['payload']), rule_id=row['rule_id']) for row in db.execute('SELECT * FROM alert_states ORDER BY rule_id')]

    @staticmethod
    def _alert_event(db, rule_id, incident_id, kind, now, payload=None, actor=None):
        db.execute('INSERT INTO alert_events(rule_id,incident_id,kind,at,actor,payload) VALUES (?,?,?,?,?,?)',
                   (rule_id, incident_id, kind, now, actor, canonical(payload or {})))

    @classmethod
    def _incident(cls, db, incident_id):
        row = db.execute('SELECT * FROM alert_incidents WHERE id=?', (incident_id,)).fetchone()
        if row is None: raise ValueError('告警事件不存在')
        return dict(row, rule=cls._rule(db, row['rule_id'], row['rule_revision']))

    def incident(self, incident_id):
        with self.connect() as db: return self._incident(db, incident_id)

    def incidents(self, limit=100, before=None, active_only=False):
        if type(limit) is not int or not 1 <= limit <= 200 or type(active_only) is not bool or before is not None and (type(before) is not int or before < 1): raise ValueError('告警分页参数无效')
        with self.connect() as db:
            rows = db.execute('SELECT id,seq FROM alert_incidents WHERE (? IS NULL OR seq<?) AND (?=0 OR resolved_at IS NULL) ORDER BY seq DESC LIMIT ?', (before, before, int(active_only), limit+1)).fetchall()
            return {'items': [self._incident(db, row['id']) for row in rows[:limit]], 'next_before': rows[limit-1]['seq'] if len(rows) > limit else None}

    def alert_events(self, after=0, limit=100, incident_id=None):
        if type(after) is not int or after < 0 or type(limit) is not int or not 1 <= limit <= 200 or incident_id is not None and not identifier(incident_id): raise ValueError('告警事件游标无效')
        with self.connect() as db:
            rows = db.execute('SELECT * FROM alert_events WHERE seq>? AND (? IS NULL OR incident_id=?) ORDER BY seq LIMIT ?', (after, incident_id, incident_id, limit)).fetchall()
            return {'items': [dict(row, payload=json.loads(row['payload'])) for row in rows], 'next_after': rows[-1]['seq'] if rows else after}

    @classmethod
    def _close(cls, db, incident, now, reason):
        db.execute('UPDATE alert_incidents SET resolved_at=?,close_reason=?,version=version+1 WHERE id=?', (now, reason, incident['id']))
        cls._alert_event(db, incident['rule_id'], incident['id'], reason, now)

    def _mutate(self, db, actor, action, payload, now):
        if action == 'alert_rule_save':
            row = db.execute('SELECT payload FROM registry_revisions ORDER BY revision DESC LIMIT 1').fetchone()
            catalog = json.loads(row[0]) if row else None
            document = payload['document']
            if catalog is None or catalog['revision'] != payload['catalog_revision']: raise ValueError('告警绑定的登记目录已变化')
            targets = catalog['services'] if document['metric'] in SERVICE_METRICS else catalog['nodes']
            if document['target'] not in targets: raise ValueError('告警目标未登记')
            if document['metric'] in ('memory_percent', 'disk_free_gib', 'temperature_c') and targets[document['target']]['role'] != 'spark': raise ValueError('该节点未登记为支持资源采样的Spark')
            rule_id = payload['rule_id']; row = db.execute('SELECT revision FROM alert_rules WHERE id=?', (rule_id,)).fetchone()
            current = row[0] if row else 0
            if current != payload['expected_revision']: raise ValueError('告警规则修订冲突')
            before = self._rule(db, rule_id) if row else None
            if row is None and db.execute('SELECT COUNT(*) FROM alert_rules').fetchone()[0] >= 256: raise ValueError('告警规则数量已达上限')
            after = {'id': rule_id, 'revision': current+1, 'catalog_revision': catalog['revision'], 'document': document}
            db.execute('INSERT OR REPLACE INTO alert_rules VALUES (?,?)', (rule_id, current+1))
            db.execute('INSERT INTO alert_rule_revisions VALUES (?,?,?)', (rule_id, current+1, canonical(after)))
            incident = db.execute('SELECT * FROM alert_incidents WHERE rule_id=? AND resolved_at IS NULL', (rule_id,)).fetchone()
            if incident: self._close(db, incident, now, 'reconfigured' if document['enabled'] else 'disabled')
            state = {'status': 'normal' if document['enabled'] else 'disabled', 'pending_since': None, 'recover_since': None, 'last_at': None, 'sample_at': None, 'value': None, 'reason': 'configured'}
            db.execute('INSERT OR REPLACE INTO alert_states VALUES (?,?)', (rule_id, canonical(state)))
            self._alert_event(db, rule_id, None, 'rule_saved', now, {'revision': current+1}, actor)
        else:
            before = self._incident(db, payload['incident_id'])
            if before['resolved_at'] is not None or before['version'] != payload['expected_version']: raise ValueError('告警已关闭或版本变化，请重新读取')
            if action == 'alert_acknowledge':
                db.execute('UPDATE alert_incidents SET acknowledged_by=?,acknowledged_at=?,version=version+1 WHERE id=?', (actor, now, before['id']))
                kind = 'acknowledged'
            else:
                until = now+payload['seconds'] if payload['seconds'] else None
                db.execute('UPDATE alert_incidents SET silenced_until=?,version=version+1 WHERE id=?', (until, before['id']))
                kind = 'silenced' if until else 'unsilenced'
            self._alert_event(db, before['rule_id'], before['id'], kind, now, actor=actor)
            after = self._incident(db, before['id'])
        return {'operation': action, 'before': before, 'after': after}

    def perform(self, actor, key, action, payload, *, now=None):
        check_payload(action, payload); now = timestamp(time.time() if now is None else now)
        if not all(isinstance(v, str) and v.strip() and len(v) <= 200 and not any(ord(c) < 32 for c in v) for v in (actor, key)): raise ValueError('告警操作身份或幂等键无效')
        encoded = canonical(payload)
        with self.connect(write=True) as db:
            self.reject_recovery_key(db, actor, key)
            prior = db.execute('SELECT * FROM tasks WHERE actor=? AND idem_key=?', (actor, key)).fetchone()
            if prior:
                if prior['action'] != action or prior['payload'] != encoded: raise ValueError('幂等键已被不同请求使用')
                task_id = prior['id']
            else:
                if db.execute('SELECT 1 FROM submission_withdrawals WHERE actor=? AND idem_key=?', (actor, key)).fetchone(): raise ValueError('本次告警请求已撤销，请创建新请求')
                result = self._mutate(db, actor, action, payload, now)
                task_id = uuid.uuid4().hex
                db.execute('INSERT INTO tasks VALUES (?,?,?,?,?,?,?)', (task_id, actor, key, action, encoded, 'succeeded', now))
                for status, message in [('queued', '告警操作已受理'), ('running', '保存告警管理状态'), ('succeeded', '告警管理状态及回执已保存，未执行设备动作')]: self._event(db, task_id, status, message)
                db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)', (task_id, 'alert', canonical(result)))
        return self.get(task_id)

    def evaluate(self, registry, observed, *, now=None, rule_revisions=None):
        now = timestamp(time.time() if now is None else now)
        with self.connect(write=True) as db:
            row = db.execute('SELECT payload FROM registry_revisions ORDER BY revision DESC LIMIT 1').fetchone()
            current = json.loads(row[0]) if row else None
            catalog_matches = registry is not None and registry == current
            for row in db.execute('SELECT id FROM alert_rules ORDER BY id').fetchall():
                rule = self._rule(db, row['id']); document = rule['document']
                if not document['enabled']: continue
                state = json.loads(db.execute('SELECT payload FROM alert_states WHERE rule_id=?', (rule['id'],)).fetchone()[0])
                incident = db.execute('SELECT * FROM alert_incidents WHERE rule_id=? AND resolved_at IS NULL', (rule['id'],)).fetchone()
                if incident and incident['silenced_until'] is not None and now >= incident['silenced_until']:
                    db.execute('UPDATE alert_incidents SET silenced_until=NULL,version=version+1 WHERE id=?', (incident['id'],))
                    self._alert_event(db, rule['id'], incident['id'], 'silence_expired', now)
                evidence = measure(document, registry, observed, now=now) if catalog_matches and registry.get('revision') == rule['catalog_revision'] else {'value': None, 'sample_at': None, 'reason': 'catalog_changed'}
                if rule_revisions is not None and rule_revisions.get(rule['id']) != rule['revision']:
                    evidence = {'value': None, 'sample_at': None, 'reason': 'rule_changed_during_collection'}
                value, sample_at, reason = evidence['value'], evidence['sample_at'], evidence['reason']
                if state['last_at'] is not None and (now < state['last_at'] or now-state['last_at'] > MAX_GAP):
                    state['pending_since'] = state['recover_since'] = None
                    if now < state['last_at']:
                        state['sample_at'] = None
                        value, reason = None, 'clock_regressed'
                if value is not None and state['sample_at'] is not None and sample_at <= state['sample_at']: value, reason = None, 'duplicate'
                if value is None:
                    if state['status'] != 'unknown': self._alert_event(db, rule['id'], incident['id'] if incident else None, 'unknown', now, {'reason': reason})
                    state.update(status='unknown', pending_since=None, recover_since=None)
                else:
                    state['sample_at'] = sample_at
                    low = document['metric'] == 'disk_free_gib'
                    bad = value <= document['threshold'] if low else value >= document['threshold']
                    good = value >= document['clear_threshold'] if low else value <= document['clear_threshold']
                    if incident is None:
                        state['recover_since'] = None
                        state['pending_since'] = (now if state['pending_since'] is None else state['pending_since']) if bad else None
                        state['status'] = 'pending' if bad else 'normal'
                        if bad and now-state['pending_since'] >= document['for_seconds']:
                            incident_id = uuid.uuid4().hex
                            db.execute('INSERT INTO alert_incidents(id,rule_id,rule_revision,opened_at,version) VALUES (?,?,?,?,1)', (incident_id, rule['id'], rule['revision'], now))
                            self._alert_event(db, rule['id'], incident_id, 'firing', now, {'value': value})
                            state.update(status='firing', pending_since=None)
                    else:
                        state['pending_since'] = None
                        state['recover_since'] = (now if state['recover_since'] is None else state['recover_since']) if good else None
                        state['status'] = 'recovering' if good else 'firing'
                        if good and now-state['recover_since'] >= document['recover_seconds']:
                            self._close(db, incident, now, 'recovered')
                            state.update(status='normal', recover_since=None)
                state.update(last_at=now, value=value, reason=reason)
                db.execute('UPDATE alert_states SET payload=? WHERE rule_id=?', (canonical(state), rule['id']))
