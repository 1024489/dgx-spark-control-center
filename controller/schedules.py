"""版本化预约与触发任务在同一事务持久；不在调度事务内访问设备。"""
import json
import math
import time
import uuid

from core.database import canonical
from core.modes import identifier, validate_mode
from core.registry import RegistryStore
from .configuration_tasks import fields, revision, MAX_REVISION
from .store import TaskStore, TERMINAL

ACTIONS = frozenset(('schedule_save', 'schedule_archive'))
MAX_TIME = 253402300799
SCHEMA = '''
CREATE TABLE IF NOT EXISTS schedules(seq INTEGER PRIMARY KEY AUTOINCREMENT,id TEXT NOT NULL UNIQUE,
 latest INTEGER NOT NULL,archived INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS schedule_revisions(schedule_id TEXT NOT NULL REFERENCES schedules(id),revision INTEGER NOT NULL,
 payload TEXT NOT NULL,PRIMARY KEY(schedule_id,revision));
CREATE TABLE IF NOT EXISTS schedule_runtime(schedule_id TEXT PRIMARY KEY REFERENCES schedules(id),revision INTEGER NOT NULL,
 next_index INTEGER NOT NULL,next_at REAL,last_at REAL,last_status TEXT NOT NULL,
 FOREIGN KEY(schedule_id,revision) REFERENCES schedule_revisions(schedule_id,revision));
CREATE TABLE IF NOT EXISTS schedule_runs(seq INTEGER PRIMARY KEY AUTOINCREMENT,schedule_id TEXT NOT NULL,
 revision INTEGER NOT NULL,slot_index INTEGER NOT NULL,scheduled_at REAL NOT NULL,observed_at REAL NOT NULL,
 skipped_slots INTEGER NOT NULL,status TEXT NOT NULL,reason TEXT,task_id TEXT UNIQUE REFERENCES tasks(id),
 FOREIGN KEY(schedule_id,revision) REFERENCES schedule_revisions(schedule_id,revision),UNIQUE(schedule_id,revision,slot_index));
'''


def timestamp(value):
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= MAX_TIME:
        raise ValueError('预约时间无效')
    return value


def check_payload(action, payload):
    if action == 'schedule_archive':
        fields(payload, ('schedule_id', 'expected_revision'))
    elif action == 'schedule_save':
        fields(payload, ('document',), ('schedule_id', 'expected_revision'))
        if ('schedule_id' in payload) != ('expected_revision' in payload): raise ValueError('编辑预约需要明确身份及修订')
        d = payload['document']
        fields(d, ('name', 'description', 'action', 'payload', 'first_run_at', 'interval_seconds', 'timezone', 'enabled', 'grace_seconds'))
        for key, maximum in (('name', 80), ('description', 2000)):
            if not isinstance(d[key], str) or len(d[key]) > maximum or any(ord(c) < 32 for c in d[key]): raise ValueError('预约文本无效')
        if not d['name'].strip() or type(d['enabled']) is not bool: raise ValueError('预约名称或启用状态无效')
        timestamp(d['first_run_at'])
        if d['interval_seconds'] is not None and (type(d['interval_seconds']) is not int or not 60 <= d['interval_seconds'] <= 2592000): raise ValueError('预约间隔须为60秒至30天')
        if d['timezone'] not in ('Asia/Shanghai', 'UTC'): raise ValueError('预约时区不支持')
        if type(d['grace_seconds']) is not int or not 1 <= d['grace_seconds'] <= 300: raise ValueError('预约执行窗口须为1至300秒')
        if d['action'] in ('inspect','create_backup'): fields(d['payload'], ())
        elif d['action'] == 'apply_mode':
            fields(d['payload'], ('mode_id', 'revision', 'control_generation'))
            if not identifier(d['payload']['mode_id']): raise ValueError('预约模式身份无效')
            revision(d['payload']['revision'])
            generation = d['payload']['control_generation']
            if not isinstance(generation, str) or not 1 <= len(generation) <= 128 or any(ord(c) < 32 for c in generation): raise ValueError('预约控制权版本无效')
        else: raise ValueError('预约动作尚未支持')
    else: raise ValueError('预约配置动作不支持')
    if 'schedule_id' in payload:
        if not identifier(payload['schedule_id']): raise ValueError('预约身份无效')
        revision(payload['expected_revision'])
        if action == 'schedule_save' and payload['expected_revision'] == MAX_REVISION: raise ValueError('预约修订已达上限')


class ScheduleStore(TaskStore):
    def __init__(self, path):
        super().__init__(path); RegistryStore(path)
        with self.connect() as db: db.executescript(SCHEMA)

    @staticmethod
    def _revision(db, schedule_id, version):
        row = db.execute('SELECT payload FROM schedule_revisions WHERE schedule_id=? AND revision=?', (schedule_id, version)).fetchone()
        if row is None: raise ValueError('预约修订不存在')
        return json.loads(row['payload'])

    @staticmethod
    def _mode_configuration_reason(db, d):
        if d['action'] != 'apply_mode': return None
        p = d['payload']
        current = db.execute('SELECT archived FROM modes WHERE id=?', (p['mode_id'],)).fetchone()
        raw = db.execute('SELECT payload FROM mode_revisions WHERE mode_id=? AND revision=?', (p['mode_id'], p['revision'])).fetchone()
        if current is None or raw is None: return 'mode_missing'
        if current['archived']: return 'mode_archived'
        mode = json.loads(raw['payload'])
        try: validate_mode({k:v for k,v in mode.items() if k not in ('id','revision','catalog_revision')})
        except ValueError: return 'mode_invalid'
        catalog = db.execute('SELECT MAX(revision) FROM registry_revisions').fetchone()[0]
        if mode.get('catalog_revision') != catalog: return 'catalog_changed'
        return None

    @classmethod
    def _mode_reason(cls, db, d, generation):
        if d['action']=='apply_mode' and (generation is None or d['payload']['control_generation']!=generation): return 'control_generation_changed'
        return cls._mode_configuration_reason(db,d)

    @staticmethod
    def _next(d, now, creating):
        if not d['enabled']: return 0, None
        first, interval = d['first_run_at'], d['interval_seconds']
        if first > now: return 0, first
        if creating or interval is None: raise ValueError('预约首次执行时间须在服务端当前时间之后')
        index = math.floor((now-first)/interval)+1
        at = first+index*interval
        return index, at if at <= MAX_TIME else None

    def perform(self, actor, key, action, payload, *, generation=None):
        check_payload(action, payload)
        if not all(isinstance(v,str) and v.strip() and len(v)<=200 and not any(ord(c)<32 for c in v) for v in (actor,key)): raise ValueError('预约任务身份或幂等键无效')
        encoded = canonical(payload); now = timestamp(time.time())
        with self.connect(write=True) as db:
            self.reject_recovery_key(db, actor, key)
            prior = db.execute('SELECT * FROM tasks WHERE actor=? AND idem_key=?', (actor,key)).fetchone()
            if prior:
                if prior['action'] != action or prior['payload'] != encoded: raise ValueError('幂等键已被不同请求使用')
                task_id = prior['id']
            else:
                blocked = db.execute('SELECT action,payload FROM submission_withdrawals WHERE actor=? AND idem_key=?',(actor,key)).fetchone()
                if blocked:
                    if blocked['action'] != action or blocked['payload'] != encoded: raise ValueError('幂等键已被不同请求使用')
                    raise ValueError('本次预约配置已撤销，请创建新请求')
                schedule_id = payload.get('schedule_id'); before = None
                if schedule_id is not None:
                    row = db.execute('SELECT latest,archived FROM schedules WHERE id=?',(schedule_id,)).fetchone()
                    if row is None or row['archived']: raise ValueError('预约不存在或已归档')
                    if row['latest'] != payload['expected_revision']: raise ValueError('预约修订冲突，请重新读取')
                    before = self._revision(db,schedule_id,row['latest'])
                if action == 'schedule_archive':
                    db.execute('UPDATE schedules SET archived=1 WHERE id=?',(schedule_id,))
                    db.execute("UPDATE schedule_runtime SET next_at=NULL,last_status='archived' WHERE schedule_id=?",(schedule_id,))
                    after = {'id':schedule_id,'revision':before['revision'],'archived':True}
                else:
                    d = payload['document']; reason = self._mode_reason(db,d,generation)
                    if reason: raise ValueError('预约模式配置未通过：'+reason)
                    index, at = self._next(d,now,creating=before is None)
                    version = before['revision']+1 if before else 1
                    if before is None:
                        if db.execute('SELECT COUNT(*) FROM schedules WHERE archived=0').fetchone()[0] >= 128: raise ValueError('活跃预约已达128项上限')
                        schedule_id = uuid.uuid4().hex
                        db.execute('INSERT INTO schedules(id,latest,archived) VALUES (?,?,0)',(schedule_id,version))
                    else: db.execute('UPDATE schedules SET latest=? WHERE id=?',(version,schedule_id))
                    after = {'id':schedule_id,'revision':version,'owner':actor,'created_at':now,'document':d}
                    db.execute('INSERT INTO schedule_revisions VALUES (?,?,?)',(schedule_id,version,canonical(after)))
                    db.execute('INSERT INTO schedule_runtime VALUES (?,?,?,?,?,?) ON CONFLICT(schedule_id) DO UPDATE SET revision=excluded.revision,next_index=excluded.next_index,next_at=excluded.next_at,last_at=excluded.last_at,last_status=excluded.last_status',
                               (schedule_id,version,index,at,None,'scheduled' if at is not None else 'paused'))
                    if d['action'] == 'apply_mode':
                        db.execute('INSERT INTO mode_refs VALUES (?,?,?,?)',(d['payload']['mode_id'],d['payload']['revision'],'schedule',schedule_id+':'+str(version)))
                task_id = uuid.uuid4().hex
                db.execute('INSERT INTO tasks VALUES (?,?,?,?,?,?,?)',(task_id,actor,key,action,encoded,'succeeded',now))
                for status,message in [('queued','预约配置已受理'),('checking','预约修订和范围已核对'),('running','保存预约配置'),('verifying','预约及任务结果同事务核对'),('succeeded','预约已保存，执行由独立调度处理')]: self._event(db,task_id,status,message)
                db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(task_id,'schedule',canonical({'operation':action,'before':before,'after':after})))
        return self.get(task_id)

    def definition(self, schedule_id, version):
        if not identifier(schedule_id): raise ValueError('预约身份无效')
        revision(version)
        with self.connect() as db: return self._revision(db,schedule_id,version)

    @staticmethod
    def _bounds(limit, before):
        if type(limit) is not int or not 1 <= limit <= 200: raise ValueError('预约查询条数超出范围')
        if before is not None and (type(before) is not int or not 1 <= before <= 2**63-1): raise ValueError('预约查询游标无效')

    def listing(self, limit=100, before=None, include_archived=False):
        self._bounds(limit,before)
        if type(include_archived) is not bool: raise ValueError('预约归档筛选无效')
        conditions,params = [],[]
        if not include_archived: conditions.append('s.archived=0')
        if before is not None: conditions.append('s.seq<?');params.append(before)
        where = ' WHERE '+' AND '.join(conditions) if conditions else ''
        with self.connect() as db:
            rows=db.execute('SELECT s.seq,s.archived,r.payload,st.revision,st.next_index,st.next_at,st.last_at,st.last_status FROM schedules s JOIN schedule_revisions r ON r.schedule_id=s.id AND r.revision=s.latest JOIN schedule_runtime st ON st.schedule_id=s.id'+where+' ORDER BY s.seq DESC LIMIT ?',(*params,limit+1)).fetchall()
        items=[{'seq':row['seq'],'archived':bool(row['archived']),'definition':json.loads(row['payload']),
                'runtime':{k:row[k] for k in ('revision','next_index','next_at','last_at','last_status')}} for row in rows[:limit]]
        return {'schema_version':1,'items':items,'next_before':items[-1]['seq'] if len(rows)>limit else None}

    def runs(self, limit=100, before=None, schedule_id=None):
        self._bounds(limit,before); conditions,params=[],[]
        if schedule_id is not None:
            if not identifier(schedule_id): raise ValueError('预约身份无效')
            conditions.append('r.schedule_id=?');params.append(schedule_id)
        if before is not None: conditions.append('r.seq<?');params.append(before)
        where=' WHERE '+' AND '.join(conditions) if conditions else ''
        with self.connect() as db:
            if schedule_id is not None and not db.execute('SELECT 1 FROM schedules WHERE id=?',(schedule_id,)).fetchone(): raise ValueError('预约不存在')
            rows=db.execute('SELECT r.*,t.status AS task_status FROM schedule_runs r LEFT JOIN tasks t ON t.id=r.task_id'+where+' ORDER BY r.seq DESC LIMIT ?',(*params,limit+1)).fetchall()
        items=[dict(row) for row in rows[:limit]]
        return {'schema_version':1,'items':items,'next_before':items[-1]['seq'] if len(rows)>limit else None}

    @staticmethod
    def _policy_reason(saved, roles, read_only, execute_modes, generation, mode_reason):
        d=saved['document']
        if roles.get(saved['owner']) not in ('admin','operator'): return 'role_revoked'
        if d['action']=='create_backup' and roles.get(saved['owner'])!='admin':return 'role_revoked'
        if read_only: return 'read_only'
        if not d['enabled']: return 'schedule_disabled'
        if d['action']=='apply_mode' and not execute_modes: return 'capability_unavailable'
        if d['action']=='apply_mode' and (generation is None or d['payload']['control_generation']!=generation): return 'control_generation_changed'
        return mode_reason

    @classmethod
    def _reason(cls, db, saved, roles, read_only, execute_modes, generation):
        mode_reason=cls._mode_configuration_reason(db,saved['document'])
        current_roles=roles() if callable(roles) else roles
        return cls._policy_reason(saved,current_roles,read_only,execute_modes,generation,mode_reason)

    @staticmethod
    def _overlap(db, schedule_id, d):
        terminal=tuple(sorted(TERMINAL)); marks=','.join('?' for _ in terminal)
        if db.execute('SELECT 1 FROM schedule_runs r JOIN tasks t ON t.id=r.task_id WHERE r.schedule_id=? AND t.status NOT IN ('+marks+') LIMIT 1',(schedule_id,*terminal)).fetchone(): return True
        if d['action']=='create_backup':
            return bool(db.execute("SELECT 1 FROM tasks WHERE action IN ('create_backup','verify_backup') AND status NOT IN ("+marks+') LIMIT 1',terminal).fetchone() or db.execute("SELECT 1 FROM resource_locks WHERE resource='controller:backups'").fetchone())
        if d['action']!='apply_mode': return False
        if db.execute("SELECT 1 FROM tasks WHERE action='apply_mode' AND status NOT IN ("+marks+') LIMIT 1',terminal).fetchone(): return True
        raw=db.execute('SELECT payload FROM mode_revisions WHERE mode_id=? AND revision=?',(d['payload']['mode_id'],d['payload']['revision'])).fetchone()
        mode=json.loads(raw['payload']); resources=['entry:managed']+['node:'+node for node in mode['scope']]+['service:'+service for service in mode['desired']]
        return db.execute('SELECT 1 FROM resource_locks WHERE resource IN ('+','.join('?' for _ in resources)+') LIMIT 1',resources).fetchone() is not None

    def tick(self, roles, *, read_only, execute_modes, generation, now=None):
        now=timestamp(time.time() if now is None else now); summary={'considered':0,'submitted':0,'skipped':0}
        with self.connect(write=True) as db:
            rows=db.execute('SELECT s.id,s.latest,st.revision,st.next_index,st.next_at FROM schedules s JOIN schedule_runtime st ON st.schedule_id=s.id WHERE s.archived=0 AND st.next_at<=? ORDER BY st.next_at,s.seq LIMIT 128',(now,)).fetchall()
            for row in rows:
                if row['latest']!=row['revision']: raise ValueError('预约当前修订和调度状态不一致')
                saved=self._revision(db,row['id'],row['revision']);d=saved['document'];check_payload('schedule_save',{'document':d})
                interval=d['interval_seconds'];index=row['next_index'] if interval is None else max(row['next_index'],math.floor((now-d['first_run_at'])/interval))
                at=d['first_run_at']+(index*interval if interval else 0)
                if at>now: raise ValueError('预约起点和调度游标不一致')
                task_id=None;status='submitted';reason=None
                if now-at>d['grace_seconds']: status,reason='missed','expired'
                else:
                    reason=self._reason(db,saved,roles,read_only,execute_modes,generation)
                    if reason: status='skipped_authorization' if reason=='role_revoked' else 'skipped_capability' if reason in ('read_only','capability_unavailable') else 'skipped_configuration'
                    elif self._overlap(db,row['id'],d): status,reason='skipped_overlap','active_task_or_lock'
                if status=='submitted':
                    key='schedule:'+row['id']+':'+str(row['revision'])+':'+str(index)
                    conflict=db.execute('SELECT 1 FROM tasks WHERE actor=? AND idem_key=?',(saved['owner'],key)).fetchone() or db.execute('SELECT 1 FROM submission_withdrawals WHERE actor=? AND idem_key=?',(saved['owner'],key)).fetchone()
                    try: self.reject_recovery_key(db,saved['owner'],key)
                    except ValueError: conflict=True
                    if conflict: status,reason='skipped_key_conflict','request_key_in_use'
                    else:
                        task_id=uuid.uuid4().hex
                        db.execute('INSERT INTO tasks VALUES (?,?,?,?,?,?,?)',(task_id,saved['owner'],key,d['action'],canonical(d['payload']),'queued',now))
                        db.execute('INSERT INTO task_events VALUES (?,?,?,?,?)',(task_id,1,'queued','原预约触发已持久入队',now))
                        db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(task_id,'schedule',canonical({'schedule_id':row['id'],'revision':row['revision'],'slot_index':index,'scheduled_at':at,'owner':saved['owner']})))
                        if d['action']=='apply_mode': db.execute('INSERT INTO mode_refs VALUES (?,?,?,?)',(d['payload']['mode_id'],d['payload']['revision'],'task',task_id))
                skipped=index-row['next_index']+(0 if task_id else 1)
                db.execute('INSERT INTO schedule_runs(schedule_id,revision,slot_index,scheduled_at,observed_at,skipped_slots,status,reason,task_id) VALUES (?,?,?,?,?,?,?,?,?)',(row['id'],row['revision'],index,at,now,skipped,status,reason,task_id))
                next_at=d['first_run_at']+(index+1)*interval if interval and d['enabled'] else None
                if next_at is not None and next_at>MAX_TIME: next_at=None
                db.execute('UPDATE schedule_runtime SET next_index=?,next_at=?,last_at=?,last_status=? WHERE schedule_id=?',(index+1,next_at,now,status,row['id']))
                summary['considered']+=1;summary['submitted' if task_id else 'skipped']+=1
        return summary

    def has_task(self, task_id):
        with self.connect() as db: return db.execute('SELECT 1 FROM schedule_runs WHERE task_id=?',(task_id,)).fetchone() is not None

    def task_rejection(self, task_id, authority, *, now=None, completion_only=False):
        if now is not None: timestamp(now)
        with self.connect() as db:
            row=db.execute('SELECT r.scheduled_at,s.payload AS definition,t.actor,t.action,t.payload AS task_payload FROM schedule_runs r JOIN schedule_revisions s ON s.schedule_id=r.schedule_id AND s.revision=r.revision JOIN tasks t ON t.id=r.task_id WHERE r.task_id=?',(task_id,)).fetchone()
            if row is None: return None
            saved=json.loads(row['definition']);d=saved['document']
            if row['actor']!=saved['owner'] or row['action']!=d['action'] or canonical(json.loads(row['task_payload']))!=canonical(d['payload']): return 'task_mismatch'
            mode_reason=self._mode_configuration_reason(db,d)
            # 所有可能等待的SQL读取完成后，再取当前权限和能力，不能沿用进入检查前的快照。
            state=authority(d['action'])
            reason=self._policy_reason(saved,state['roles'],state['read_only'],state['execute_modes'],state['generation'],mode_reason)
            if reason: return reason
            # 已发布归档只补记原任务；权限仍须有效，不重新复制过期预约。
            if completion_only and d['action']=='create_backup': return None
            current=timestamp(time.time() if now is None else now)
            if current<row['scheduled_at']: return 'not_due'
            if current-row['scheduled_at']>d['grace_seconds']: return 'expired'
        return None
