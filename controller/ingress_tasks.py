"""迁移原记录、持久预览及发送前意图；显式恢复请求先持久确认，公开后台另行接入。"""
import json
import time
import uuid

from core.database import canonical
from core.modes import identifier
from core.system_versions import finite
from .ingress_transport import checked_source, checked_observation, checked_command, checked_predecessor, sha, migration_id
from .power_transport import boot, fingerprint
from .recipes import fields
from .store import TaskStore, TERMINAL
from .ingress_schema import initialize, preflight, require_successor_format

ACTION='migrate_ingress'
SUCCESSOR_ACTION='migrate_ingress_successor'
SCHEMA='''
CREATE TABLE IF NOT EXISTS ingress_previews(id TEXT PRIMARY KEY,actor TEXT NOT NULL,plan TEXT NOT NULL,sha256 TEXT NOT NULL,
 expires_at REAL NOT NULL,task_id TEXT UNIQUE REFERENCES tasks(id));
CREATE TABLE IF NOT EXISTS ingress_tasks(task_id TEXT PRIMARY KEY REFERENCES tasks(id),migration_id TEXT NOT NULL REFERENCES ingress_origins(migration_id));
CREATE TABLE IF NOT EXISTS ingress_commands(migration_id TEXT NOT NULL REFERENCES ingress_origins(migration_id),revision INTEGER NOT NULL,
 task_id TEXT NOT NULL REFERENCES ingress_tasks(task_id),attempt TEXT NOT NULL,operation TEXT NOT NULL,command TEXT NOT NULL,
 PRIMARY KEY(migration_id,revision),UNIQUE(task_id,attempt,operation));
CREATE TABLE IF NOT EXISTS ingress_successor_links(migration_id TEXT PRIMARY KEY REFERENCES ingress_origins(migration_id),
 predecessor_id TEXT NOT NULL REFERENCES ingress_origins(migration_id),predecessor TEXT NOT NULL);
'''


def check_payload(value):
    fields(value,('preview_id','plan_sha256','control_generation'))
    if not migration_id(value['preview_id']) or not sha(value['plan_sha256']) or not identifier(value['control_generation']):raise ValueError('迁移确认编号、摘要或代次无效')


def text(value):
    if not isinstance(value,str) or not 1<=len(value)<=200 or any(ord(c)<32 or ord(c)==127 for c in value):raise ValueError('迁移身份或幂等键无效')


class MigrationBusy(ValueError):pass


class IngressStore(TaskStore):
    def __init__(self,path,*,clock=time.time):
        preflight(path)
        super().__init__(path);self.clock=clock
        with self.connect(write=True,exclusive=True) as db:
            initialize(db)
            for sql in SCHEMA.split(';'):
                if sql.strip():db.execute(sql)

    @staticmethod
    def permission(actor,authority,*,generation=None,execute=False,mutate=False):
        value=authority(actor)
        if not isinstance(value,dict) or value.get('role')!='admin' or (execute or mutate) and value.get('read_only') is not False:raise ValueError('迁移需要当前管理员及相应服务权限')
        if execute and (value.get('ingress_migration') is not True or value.get('execution_ready') is not True or value.get('generation')!=generation):raise ValueError('迁移独立开关、后台或代次尚未就绪')

    @staticmethod
    def validate_plan(plan):
        version=plan.get('schema_version') if isinstance(plan,dict) else None
        fields(plan,('schema_version','preview_id','actor','spec','direction','migration_id','current_boot','node_plan_sha256','command_revision','origin_spec_sha256','required_locks','control_generation','created_at','expires_at','plan_sha256')+(('predecessor','predecessor_spec_sha256') if type(version) is int and version==2 else ()))
        spec=plan['spec'];fields(spec,('node_id','generation','component_version','component_digest','transport_pin','control_sha256','source_sha256','expected_boot','source'));checked_source(spec['source'])
        if type(version) is not int or version not in (1,2) or not migration_id(plan['preview_id']) or not migration_id(plan['migration_id']) or plan['direction'] not in ('apply','rollback') or not boot(plan['current_boot']) or plan['node_plan_sha256'] is not None and not sha(plan['node_plan_sha256']) or type(plan['command_revision']) is not int or not 0<=plan['command_revision']<=2**31-1 or not identifier(spec['node_id']) or not identifier(spec['generation']) or plan['control_generation']!=spec['generation'] or spec['expected_boot']!=spec['source']['boot_id'] or any(spec[k]!=spec['source'][k] for k in ('node_id','generation','component_version','component_digest','source_sha256')) or not sha(spec['transport_pin']) or not sha(spec['control_sha256']):raise ValueError('迁移预览原来源或范围无效')
        text(plan['actor'])
        if not sha(plan['origin_spec_sha256']) or plan['direction']=='apply' and plan['node_plan_sha256'] is None and plan['current_boot']!=spec['expected_boot']:raise ValueError('未准备迁移必须明确本次原来源及启动身份')
        if version==2:
            checked_predecessor(plan['predecessor'])
            if plan['direction']!='apply' or plan['node_plan_sha256'] is not None or plan['migration_id']==plan['predecessor']['migration_id'] or plan['command_revision']!=plan['predecessor']['command_revision'] or plan['origin_spec_sha256']!=fingerprint(spec) or not sha(plan['predecessor_spec_sha256']):raise ValueError('继任预览与原屏障或新来源不符')
        if plan['required_locks']!=sorted(['node:'+spec['node_id'],'entry:managed']) or not finite(plan['created_at']) or plan['expires_at']!=plan['created_at']+120 or plan['plan_sha256']!=fingerprint({k:v for k,v in plan.items() if k!='plan_sha256'}):raise ValueError('迁移预览锁、期限或摘要不符')

    @staticmethod
    def origin_row(row):
        if row is None:return None
        value=dict(row);value['spec']=json.loads(value['spec']);return value

    def origin(self,node_id,generation):
        with self.connect() as db:return self.current_origin(db,node_id,generation)

    @classmethod
    def current_origin(cls,db,node_id,generation):
        return cls.origin_row(db.execute('SELECT o.* FROM ingress_origin_slots s JOIN ingress_origins o ON o.migration_id=s.migration_id AND o.node_id=s.node_id AND o.generation=s.generation WHERE s.node_id=? AND s.generation=?',(node_id,generation)).fetchone())

    @staticmethod
    def active_origin(db,original):
        return db.execute("SELECT 1 FROM ingress_tasks i JOIN tasks t ON i.task_id=t.id WHERE i.migration_id=? AND t.status NOT IN ('succeeded','cancelled','failed','rolled_back')",(original,)).fetchone() is not None

    @classmethod
    def validate_successor_fence(cls,db,origin,value):
        fields(value,('protocol_version','scope','node_id','generation','component_digest','predecessor','command','revoked_without_plan'))
        if origin is None or cls.current_origin(db,origin['node_id'],origin['generation'])!=origin or origin['node_plan_sha256'] is not None or cls.active_origin(db,origin['migration_id']):raise ValueError('当前原记录不具备已关闭的无备份屏障')
        spec=origin['spec'];command=value['command'];predecessor=value['predecessor']
        checked_command(command,spec,origin['migration_id']);checked_predecessor(predecessor)
        if type(value['protocol_version']) is not int or value['protocol_version']!=1 or value['scope']!='ingress_successor_fence' or value['revoked_without_plan'] is not True or any(value[k]!=spec[k] for k in ('node_id','generation','component_digest')) or command['operation']!='rollback' or command['plan_sha256'] is not None or command['command_revision']!=origin['last_revision'] or any(predecessor[k]!=command[k] for k in ('migration_id','source_sha256','command_revision')):raise ValueError('前驱屏障不属于当前已撤销原记录')
        row=db.execute('SELECT command FROM ingress_commands WHERE migration_id=? AND revision=?',(origin['migration_id'],origin['last_revision'])).fetchone()
        if row is None or row[0]!=canonical(command):raise ValueError('节点前驱命令不是协调端持久记录，不能收养')
        return dict(predecessor)

    @staticmethod
    def validate_successor_source(origin,spec,now,predecessor):
        fields(spec,('node_id','generation','component_version','component_digest','transport_pin','control_sha256','source_sha256','expected_boot','source'))
        checked_source(spec['source']);checked_predecessor(predecessor)
        if any(spec[k]!=origin['spec'][k] for k in ('node_id','generation','component_version','component_digest','transport_pin','control_sha256')) or any(spec[k]!=spec['source'][k] for k in ('node_id','generation','component_version','component_digest','source_sha256')) or spec['expected_boot']!=spec['source']['boot_id'] or predecessor['migration_id']!=origin['migration_id'] or predecessor['source_sha256']!=origin['spec']['source_sha256'] or predecessor['command_revision']!=origin['last_revision'] or not finite(now) or not -5<=now-spec['source']['checked_at']<=30:raise ValueError('继任来源、控制身份或新鲜度不符')

    def create_successor_preview(self,actor,spec,fence,authority,*,observed_at=None):
        text(actor);spec=json.loads(canonical(spec));fence=json.loads(canonical(fence));observed_at=self.clock() if observed_at is None else observed_at
        with self.connect(write=True,exclusive=True) as db:
            self.permission(actor,authority,mutate=True);now=self.clock()
            if not finite(now) or not finite(observed_at) or not -5<=now-observed_at<=30:raise ValueError('前驱屏障观测已过期')
            origin=self.current_origin(db,spec['node_id'],spec['generation']);predecessor=self.validate_successor_fence(db,origin,fence)
            self.validate_successor_source(origin,spec,now,predecessor)
            plan=dict(schema_version=2,preview_id=uuid.uuid4().hex,actor=actor,spec=spec,direction='apply',migration_id=uuid.uuid4().hex,current_boot=spec['expected_boot'],node_plan_sha256=None,command_revision=predecessor['command_revision'],origin_spec_sha256=fingerprint(spec),predecessor=predecessor,predecessor_spec_sha256=fingerprint(origin['spec']),required_locks=sorted(['node:'+spec['node_id'],'entry:managed']),control_generation=spec['generation'],created_at=now,expires_at=now+120)
            plan['plan_sha256']=fingerprint(plan);self.validate_plan(plan)
            db.execute('INSERT INTO ingress_previews VALUES (?,?,?,?,?,NULL)',(plan['preview_id'],actor,canonical(plan),plan['plan_sha256'],plan['expires_at']))
        return plan

    def create_preview(self,actor,spec,authority,*,direction='apply',migration_id=None,observed=None,current_boot=None):
        text(actor);checked_source(spec['source']);observed_at=self.clock() if observed is not None else None
        with self.connect(write=True,exclusive=True) as db:
            self.permission(actor,authority,mutate=True);origin=self.current_origin(db,spec['node_id'],spec['generation'])
            now=self.clock()
            if observed is not None and (not finite(observed_at) or not finite(now) or not -5<=now-observed_at<=30):raise ValueError('原迁移节点观测在等锁或权限核对期间过期')
            origin_spec_sha=fingerprint(origin['spec'] if origin is not None else spec)
            if origin is None:
                if migration_id is not None or observed is not None or direction!='apply' or not finite(now) or not -5<=now-spec['source']['checked_at']<=30:raise ValueError('新迁移必须使用新鲜完整来源')
                original=uuid.uuid4().hex;plan_sha=None;revision=0;current_boot=spec['expected_boot'] if current_boot is None else current_boot
            else:
                if migration_id!=origin['migration_id'] or self.active_origin(db,migration_id):raise ValueError('原迁移仍未结束或原记录不同')
                changed=canonical(spec)!=canonical(origin['spec'])
                if changed and (direction!='apply' or origin['last_revision'] or origin['node_plan_sha256'] is not None or db.execute('SELECT 1 FROM ingress_commands WHERE migration_id=?',(migration_id,)).fetchone()):raise ValueError('已有命令的原迁移不能重新绑定来源')
                if direction=='apply' and origin['last_revision']==0 and origin['node_plan_sha256'] is None and (not finite(now) or not -5<=now-spec['source']['checked_at']<=30):raise ValueError('未发送命令的来源必须重新取得新鲜完整快照')
                original=migration_id;plan_sha=origin['node_plan_sha256'];revision=origin['last_revision']
                if observed is not None:
                    command=self.known_observation(db,origin,observed)
                    if (command['command_revision'] if command else 0)!=revision or (observed['status']['plan_sha256'] if observed['found'] else None)!=plan_sha:raise ValueError('迁移预览未核对最新原记录')
                    if current_boot is None:current_boot=observed['status']['current_boot'] if observed['found'] else spec['expected_boot']
                elif revision or plan_sha is not None:raise ValueError('再次迁移必须先核对原节点记录')
                else:current_boot=spec['expected_boot'] if current_boot is None else current_boot
            plan=dict(schema_version=1,preview_id=uuid.uuid4().hex,actor=actor,spec=json.loads(canonical(spec)),direction=direction,migration_id=original,current_boot=current_boot,node_plan_sha256=plan_sha,command_revision=revision,origin_spec_sha256=origin_spec_sha,required_locks=sorted(['node:'+spec['node_id'],'entry:managed']),control_generation=spec['generation'],created_at=now,expires_at=now+120)
            plan['plan_sha256']=fingerprint(plan);self.validate_plan(plan)
            db.execute('INSERT INTO ingress_previews VALUES (?,?,?,?,?,NULL)',(plan['preview_id'],actor,canonical(plan),plan['plan_sha256'],plan['expires_at']))
        return plan

    def preview_db(self,db,actor,preview_id):
        row=db.execute('SELECT * FROM ingress_previews WHERE id=?',(preview_id,)).fetchone()
        if row is None or row['actor']!=actor:raise ValueError('迁移预览不存在或不属于原身份')
        plan=json.loads(row['plan']);self.validate_plan(plan)
        if plan['preview_id']!=preview_id or plan['actor']!=actor or plan['plan_sha256']!=row['sha256'] or plan['expires_at']!=row['expires_at']:raise ValueError('迁移预览持久关联不符')
        return row,plan

    def get_preview(self,actor,preview_id):
        with self.connect() as db:return self.preview_db(db,actor,preview_id)[1]

    def live(self,plan,actor,authority):
        self.permission(actor,authority,generation=plan['control_generation'],execute=True)
        now=self.clock()
        if not finite(now) or not plan['created_at']-5<=now<=plan['expires_at']:raise ValueError('迁移原确认窗口已过期')

    def submit_migration(self,actor,key,payload,authority):
        text(actor);text(key);check_payload(payload);encoded=canonical(payload)
        with self.connect(write=True,exclusive=True) as db:
            self.permission(actor,authority);self.reject_recovery_key(db,actor,key);prior=db.execute('SELECT * FROM tasks WHERE actor=? AND idem_key=?',(actor,key)).fetchone()
            if prior is not None:
                if prior['action']!=ACTION or prior['payload']!=encoded:raise ValueError('迁移原键已被其他参数使用')
                task_id=prior['id']
            else:
                if db.execute('SELECT 1 FROM submission_withdrawals WHERE actor=? AND idem_key=?',(actor,key)).fetchone():raise ValueError('原迁移提交已经撤销')
                row,plan=self.preview_db(db,actor,payload['preview_id'])
                if plan['schema_version']==2:raise ValueError('继任任务的持久关系与槽位切换尚未接通')
                if row['task_id'] is not None or any(plan[k]!=v for k,v in payload.items()):raise ValueError('迁移预览已使用或确认参数改变')
                self.live(plan,actor,authority);original=plan['migration_id'];origin=self.current_origin(db,plan['spec']['node_id'],plan['control_generation'])
                if origin is not None and (origin['migration_id']!=original or fingerprint(origin['spec'])!=plan['origin_spec_sha256'] or origin['last_revision']!=plan['command_revision'] or origin['node_plan_sha256']!=plan['node_plan_sha256'] or self.active_origin(db,original)):raise ValueError('原迁移记录已变化或仍有未结束任务')
                changed=origin is not None and canonical(origin['spec'])!=canonical(plan['spec'])
                if changed and (origin['last_revision'] or origin['node_plan_sha256'] is not None or db.execute('SELECT 1 FROM ingress_commands WHERE migration_id=?',(original,)).fetchone()):raise ValueError('已发送原意图不能重新绑定来源')
                task_id=original if origin is None else uuid.uuid4().hex
                db.execute('INSERT INTO tasks VALUES (?,?,?,?,?,?,?)',(task_id,actor,key,ACTION,encoded,'queued',self.clock()))
                if origin is None:
                    db.execute('INSERT INTO ingress_origins VALUES (?,?,?,?,?,NULL)',(original,plan['spec']['node_id'],plan['control_generation'],canonical(plan['spec']),0))
                    db.execute('INSERT INTO ingress_origin_slots VALUES (?,?,?)',(plan['spec']['node_id'],plan['control_generation'],original))
                elif changed:db.execute('UPDATE ingress_origins SET spec=? WHERE migration_id=?',(canonical(plan['spec']),original))
                db.execute('INSERT INTO ingress_tasks VALUES (?,?)',(task_id,original));db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(task_id,'ingress-plan',canonical(plan)))
                db.execute('UPDATE ingress_previews SET task_id=? WHERE id=?',(task_id,row['id']));self._event(db,task_id,'queued','迁移原确认已持久受理，尚未发送节点命令')
        return self.get(task_id)

    def withdraw_migration(self,actor,key,payload,authority):
        check_payload(payload)
        return self.withdraw(actor,key,ACTION,payload,before_write=lambda:self.permission(actor,authority,mutate=True))

    def submit_successor(self,actor,key,payload,fence,authority):
        text(actor);text(key);check_payload(payload);encoded=canonical(payload);fence=json.loads(canonical(fence));observed_at=self.clock()
        with self.connect(write=True,exclusive=True) as db:
            self.permission(actor,authority);self.reject_recovery_key(db,actor,key);prior=db.execute('SELECT * FROM tasks WHERE actor=? AND idem_key=?',(actor,key)).fetchone()
            if prior is not None:
                if prior['action']!=SUCCESSOR_ACTION or prior['payload']!=encoded:raise ValueError('继任原键已被其他参数使用')
                task_id=prior['id']
            else:
                if db.execute('SELECT 1 FROM submission_withdrawals WHERE actor=? AND idem_key=?',(actor,key)).fetchone():raise ValueError('继任提交已经撤销')
                row,plan=self.preview_db(db,actor,payload['preview_id'])
                if plan['schema_version']!=2 or row['task_id'] is not None or any(plan[k]!=v for k,v in payload.items()):raise ValueError('继任预览已使用或确认参数改变')
                self.live(plan,actor,authority);now=self.clock()
                if not finite(observed_at) or not finite(now) or not -5<=now-observed_at<=30:raise ValueError('前驱屏障观测已过期')
                origin=self.current_origin(db,plan['spec']['node_id'],plan['control_generation']);predecessor=self.validate_successor_fence(db,origin,fence)
                if predecessor!=plan['predecessor'] or fingerprint(origin['spec'])!=plan['predecessor_spec_sha256']:raise ValueError('继任原屏障或原来源已变化')
                self.validate_successor_source(origin,plan['spec'],now,predecessor);task_id=plan['migration_id']
                require_successor_format(db)
                db.execute('INSERT INTO tasks VALUES (?,?,?,?,?,?,?)',(task_id,actor,key,SUCCESSOR_ACTION,encoded,'queued',now))
                db.execute('INSERT INTO ingress_origins VALUES (?,?,?,?,?,NULL)',(task_id,plan['spec']['node_id'],plan['control_generation'],canonical(plan['spec']),predecessor['command_revision']))
                db.execute('INSERT INTO ingress_successor_links VALUES (?,?,?)',(task_id,origin['migration_id'],canonical(predecessor)))
                db.execute('INSERT INTO ingress_tasks VALUES (?,?)',(task_id,task_id));db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(task_id,'ingress-plan',canonical(plan)))
                db.execute('UPDATE ingress_previews SET task_id=? WHERE id=?',(task_id,row['id']));self._event(db,task_id,'queued','继任任务与原屏障已保存，尚未切换当前记录或发送命令')
        return self.get(task_id)

    def task_plan(self,db,task_id):
        task=db.execute('SELECT * FROM tasks WHERE id=?',(task_id,)).fetchone();saved=db.execute("SELECT payload FROM task_checkpoints WHERE task_id=? AND name='ingress-plan'",(task_id,)).fetchone()
        if task is None or task['action'] not in (ACTION,SUCCESSOR_ACTION) or saved is None:raise ValueError('原迁移任务或计划不存在')
        plan=json.loads(saved[0]);self.validate_plan(plan);origin=self.origin_row(db.execute('SELECT o.* FROM ingress_origins o JOIN ingress_tasks t ON o.migration_id=t.migration_id WHERE t.task_id=?',(task_id,)).fetchone())
        if task['actor']!=plan['actor'] or json.loads(task['payload'])!={k:plan[k] for k in ('preview_id','plan_sha256','control_generation')} or origin is None or origin['migration_id']!=plan['migration_id']:raise ValueError('迁移原任务与记录关联不符')
        if task['action']==SUCCESSOR_ACTION:
            link=db.execute('SELECT * FROM ingress_successor_links WHERE migration_id=?',(origin['migration_id'],)).fetchone()
            if plan['schema_version']!=2 or link is None or link['predecessor_id']!=plan['predecessor']['migration_id'] or link['predecessor']!=canonical(plan['predecessor']):raise ValueError('继任任务与不可变前驱关联不符')
        elif plan['schema_version']!=1:raise ValueError('普通迁移任务不能使用继任计划')
        if canonical(origin['spec'])!=canonical(plan['spec']) and (task['status'] not in TERMINAL or db.execute('SELECT 1 FROM ingress_commands WHERE task_id=?',(task_id,)).fetchone()):raise ValueError('有原意图或未结束任务的来源不允许变化')
        return task,plan,origin

    @staticmethod
    def holds(db,task_id,plan):
        actual={row[0] for row in db.execute('SELECT resource FROM resource_locks WHERE task_id=?',(task_id,))}
        if not set(plan['required_locks'])<=actual:raise ValueError('迁移原影响锁未完整持有')

    def claim_migration(self,task_id,authority):
        with self.connect(write=True,exclusive=True) as db:
            task,plan,_=self.task_plan(db,task_id)
            if task['action']!=ACTION:raise ValueError('继任任务须等待独立槽位切换执行流程')
            if task['status']!='queued':raise ValueError('原迁移任务不能重复开始')
            self.live(plan,task['actor'],authority)
            if any(db.execute('SELECT 1 FROM resource_locks WHERE resource=?',(resource,)).fetchone() for resource in plan['required_locks']):raise MigrationBusy('原迁移影响资源正在使用')
            db.executemany('INSERT INTO resource_locks VALUES (?,?)',[(resource,task_id) for resource in plan['required_locks']]);db.execute("UPDATE tasks SET status='checking' WHERE id=?",(task_id,));self._event(db,task_id,'checking','原影响锁已取得，尚未发送迁移命令')

    def claim_successor(self,task_id,authority):
        with self.connect(write=True,exclusive=True) as db:
            task,plan,origin=self.task_plan(db,task_id)
            if task['action']!=SUCCESSOR_ACTION or task['status']!='queued' or origin['last_revision']!=plan['command_revision'] or origin['node_plan_sha256'] is not None:raise ValueError('继任任务不能重复领取或原序号已改变')
            self.live(plan,task['actor'],authority)
            previous=self.current_origin(db,plan['spec']['node_id'],plan['control_generation'])
            if previous is None or previous['migration_id']!=plan['predecessor']['migration_id'] or previous['last_revision']!=plan['command_revision'] or fingerprint(previous['spec'])!=plan['predecessor_spec_sha256'] or self.active_origin(db,previous['migration_id']):raise ValueError('原槽位或前驱状态已变化')
            if any(db.execute('SELECT 1 FROM resource_locks WHERE resource=?',(resource,)).fetchone() for resource in plan['required_locks']):raise MigrationBusy('继任影响资源正在使用')
            db.executemany('INSERT INTO resource_locks VALUES (?,?)',[(resource,task_id) for resource in plan['required_locks']]);db.execute("UPDATE tasks SET status='checking' WHERE id=?",(task_id,));self._event(db,task_id,'checking','继任影响锁已取得，原槽位尚未切换')

    def new_successor_command(self,task_id,fence,authority):
        fence=json.loads(canonical(fence));observed_at=self.clock()
        with self.connect(write=True,exclusive=True) as db:
            task,plan,origin=self.task_plan(db,task_id);self.holds(db,task_id,plan);self.live(plan,task['actor'],authority);now=self.clock()
            if task['action']!=SUCCESSOR_ACTION or task['status']!='checking' or db.execute('SELECT 1 FROM cancel_requests WHERE task_id=?',(task_id,)).fetchone() or origin['last_revision']!=plan['command_revision'] or origin['node_plan_sha256'] is not None or not finite(observed_at) or not finite(now) or not -5<=now-observed_at<=30:raise ValueError('继任任务、原序号或屏障观测无效')
            previous=self.current_origin(db,plan['spec']['node_id'],plan['control_generation']);predecessor=self.validate_successor_fence(db,previous,fence)
            if predecessor!=plan['predecessor'] or fingerprint(previous['spec'])!=plan['predecessor_spec_sha256'] or predecessor['command_revision']>=2**31-1:raise ValueError('继任原屏障或来源已改变')
            self.validate_successor_source(previous,plan['spec'],now,predecessor)
            command={k:plan['spec'][k] for k in ('node_id','generation','component_digest','source_sha256')};command.update(migration_id=task_id,operation='prepare',expected_boot=plan['current_boot'],command_revision=predecessor['command_revision']+1,command_key=uuid.uuid4().hex,predecessor=predecessor)
            checked_command(command,plan['spec'],task_id)
            changed=db.execute('UPDATE ingress_origin_slots SET migration_id=? WHERE node_id=? AND generation=? AND migration_id=?',(task_id,plan['spec']['node_id'],plan['control_generation'],previous['migration_id'])).rowcount
            if changed!=1:raise ValueError('继任当前槽位已经改变')
            db.execute('UPDATE ingress_origins SET last_revision=? WHERE migration_id=?',(command['command_revision'],task_id));db.execute('INSERT INTO ingress_commands VALUES (?,?,?,?,?,?)',(task_id,command['command_revision'],task_id,'initial','prepare',canonical(command)))
            db.execute("UPDATE tasks SET status='running' WHERE id=?",(task_id,));self._event(db,task_id,'running','继任首命令和当前槽位已原子保存，尚未确认节点受理')
        return command

    def admit_successor(self,task_id,command,authority):
        with self.connect(write=True,exclusive=True) as db:
            self.initial_only(db,task_id);task,plan,origin=self.task_plan(db,task_id);self.holds(db,task_id,plan);self.live(plan,task['actor'],authority);checked_command(command,plan['spec'],task_id)
            if task['action']!=SUCCESSOR_ACTION or task['status']!='running' or db.execute('SELECT 1 FROM cancel_requests WHERE task_id=?',(task_id,)).fetchone() or self.current_origin(db,origin['node_id'],origin['generation'])!=origin or command['operation']=='prepare' and command.get('predecessor')!=plan['predecessor'] or command['operation']=='apply' and command['plan_sha256']!=origin['node_plan_sha256'] or command['operation'] not in ('prepare','apply'):raise ValueError('继任准入的原任务、槽位或屏障已变化')
            row=db.execute('SELECT task_id,attempt,command FROM ingress_commands WHERE migration_id=? AND revision=?',(task_id,command['command_revision'])).fetchone()
            if row is None or row['task_id']!=task_id or row['attempt']!='initial' or row['command']!=canonical(command) or command['command_revision']!=origin['last_revision']:raise ValueError('继任命令不是原持久意图')

    def new_successor_apply(self,task_id,authority):
        with self.connect(write=True,exclusive=True) as db:
            self.initial_only(db,task_id);task,plan,origin=self.task_plan(db,task_id);self.holds(db,task_id,plan);self.live(plan,task['actor'],authority)
            if task['action']!=SUCCESSOR_ACTION or task['status']!='running' or db.execute('SELECT 1 FROM cancel_requests WHERE task_id=?',(task_id,)).fetchone() or self.current_origin(db,origin['node_id'],origin['generation'])!=origin or origin['node_plan_sha256'] is None or origin['last_revision']>=2**31-1:raise ValueError('继任任务未准备、已取消或当前槽位改变')
            saved=db.execute("SELECT payload FROM task_checkpoints WHERE task_id=? AND name='ingress-observation'",(task_id,)).fetchone()
            if saved is None:raise ValueError('继任准备回执未确认')
            observation=json.loads(saved['payload'])['observation'];previous=self.known_observation(db,origin,observation)
            if not observation['found'] or observation['status']['phase']!='prepared' or observation['status']['current_boot']!=plan['current_boot'] or previous is None or previous['operation']!='prepare' or previous.get('predecessor')!=plan['predecessor'] or previous['command_revision']!=origin['last_revision']:raise ValueError('继任准备回执不是本次最新原意图')
            if db.execute("SELECT 1 FROM ingress_commands WHERE task_id=? AND attempt='initial' AND operation='apply'",(task_id,)).fetchone():raise ValueError('继任应用已有持久意图，不能自动重发')
            command={k:plan['spec'][k] for k in ('node_id','generation','component_digest','source_sha256')};command.update(migration_id=task_id,operation='apply',expected_boot=plan['current_boot'],command_revision=origin['last_revision']+1,command_key=uuid.uuid4().hex,plan_sha256=origin['node_plan_sha256'])
            checked_command(command,plan['spec'],task_id)
            db.execute('UPDATE ingress_origins SET last_revision=? WHERE migration_id=?',(command['command_revision'],task_id));db.execute('INSERT INTO ingress_commands VALUES (?,?,?,?,?,?)',(task_id,command['command_revision'],task_id,'initial','apply',canonical(command)));self._event(db,task_id,'running','继任应用意图已持久保存，尚未确认节点受理')
        return command

    @staticmethod
    def initial_only(db,task_id):
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ingress_recoveries'").fetchone() and db.execute('SELECT 1 FROM ingress_recoveries WHERE task_id=?',(task_id,)).fetchone():raise ValueError('原任务已进入明确恢复流程，初始尝试不能再发出或完成')

    def admit_db(self,db,task_id,authority):
        self.initial_only(db,task_id)
        task,plan,origin=self.task_plan(db,task_id);self.holds(db,task_id,plan);self.live(plan,task['actor'],authority)
        if task['action']!=ACTION or task['status'] not in ('checking','running','verifying') or db.execute('SELECT 1 FROM cancel_requests WHERE task_id=?',(task_id,)).fetchone():raise ValueError('原迁移已取消或不在初始执行阶段')
        return task,plan,origin

    def new_command(self,task_id,operation,current_boot,authority):
        with self.connect(write=True,exclusive=True) as db:
            task,plan,origin=self.admit_db(db,task_id,authority)
            if operation not in (('prepare','apply') if plan['direction']=='apply' else ('rollback',)) or current_boot!=plan['current_boot'] or operation=='prepare' and origin['node_plan_sha256'] is not None or operation=='apply' and origin['node_plan_sha256'] is None or origin['last_revision']>=2**31-1:raise ValueError('迁移步骤、计划摘要或原明确启动身份不符')
            if db.execute("SELECT 1 FROM ingress_commands WHERE task_id=? AND attempt='initial' AND operation=?",(task_id,operation)).fetchone():raise ValueError('原迁移步骤已有持久意图，不能自动重发')
            command={k:plan['spec'][k] for k in ('node_id','generation','component_digest','source_sha256')};command.update(migration_id=origin['migration_id'],operation=operation,expected_boot=current_boot,command_revision=origin['last_revision']+1,command_key=uuid.uuid4().hex)
            if operation!='prepare':command['plan_sha256']=origin['node_plan_sha256']
            checked_command(command,plan['spec'],origin['migration_id'])
            db.execute('UPDATE ingress_origins SET last_revision=? WHERE migration_id=?',(command['command_revision'],origin['migration_id']));db.execute('INSERT INTO ingress_commands VALUES (?,?,?,?,?,?)',(origin['migration_id'],command['command_revision'],task_id,'initial',operation,canonical(command)))
            db.execute("UPDATE tasks SET status='running' WHERE id=?",(task_id,));self._event(db,task_id,'running','原迁移命令意图已持久保存：'+operation)
        return command

    def command(self,original,revision):
        with self.connect() as db:
            row=db.execute('SELECT command FROM ingress_commands WHERE migration_id=? AND revision=?',(original,revision)).fetchone()
            if row is None:raise ValueError('原迁移命令不存在')
            return json.loads(row[0])

    def admit(self,task_id,command,authority):
        with self.connect(write=True,exclusive=True) as db:
            _,plan,origin=self.admit_db(db,task_id,authority);checked_command(command,plan['spec'],origin['migration_id'])
            row=db.execute('SELECT * FROM ingress_commands WHERE migration_id=? AND revision=?',(origin['migration_id'],command['command_revision'])).fetchone()
            if row is None or row['task_id']!=task_id or row['attempt']!='initial' or row['command']!=canonical(command) or command['command_revision']!=origin['last_revision']:raise ValueError('原命令未持久绑定当前尝试或已经被替代')

    @staticmethod
    def known_observation(db,origin,value):
        checked_observation(value,origin['spec'],origin['migration_id']);command=value['command']
        if command is not None:
            row=db.execute('SELECT command FROM ingress_commands WHERE migration_id=? AND revision=?',(origin['migration_id'],command['command_revision'])).fetchone()
            if row is None or row[0]!=canonical(command):raise ValueError('节点命令不属于已持久记录的原意图，不能收养')
        elif value['found']:raise ValueError('节点计划没有本系统的原命令记录')
        if value['found'] and origin['node_plan_sha256'] is not None and origin['node_plan_sha256']!=value['status']['plan_sha256']:raise ValueError('节点原完整计划摘要变化')
        return command

    def save_observation(self,db,task_id,origin,value):
        command=self.known_observation(db,origin,value)
        if value['found'] and origin['node_plan_sha256'] is None:db.execute('UPDATE ingress_origins SET node_plan_sha256=? WHERE migration_id=?',(value['status']['plan_sha256'],origin['migration_id']))
        payload=canonical(dict(observed_at=self.clock(),observation=value));db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(task_id,'ingress-observation:'+uuid.uuid4().hex,payload))
        db.execute('INSERT INTO task_checkpoints VALUES (?,?,?) ON CONFLICT(task_id,name) DO UPDATE SET payload=excluded.payload',(task_id,'ingress-observation',payload))
        return command

    def observe(self,task_id,value,authority):
        with self.connect(write=True,exclusive=True) as db:
            task,plan,origin=self.task_plan(db,task_id);self.holds(db,task_id,plan);self.permission(task['actor'],authority,mutate=True)
            if task['action']==SUCCESSOR_ACTION:self.initial_only(db,task_id)
            if task['status'] in TERMINAL:raise ValueError('不能改写已结束的迁移任务')
            self.save_observation(db,task_id,origin,value)

    def finish(self,task_id,value,authority):
        with self.connect(write=True,exclusive=True) as db:
            self.initial_only(db,task_id)
            task,plan,origin=self.task_plan(db,task_id);self.holds(db,task_id,plan);self.permission(task['actor'],authority,mutate=True)
            if task['status'] in TERMINAL or db.execute('SELECT 1 FROM cancel_requests WHERE task_id=?',(task_id,)).fetchone():raise ValueError('原迁移已结束或已要求取消，需沿明确恢复处理')
            command=self.known_observation(db,origin,value)
            if command is None or command['command_revision']!=origin['last_revision'] or command['operation']!=plan['direction']:raise ValueError('原迁移最新明确命令尚未完成')
            row=db.execute('SELECT task_id,attempt FROM ingress_commands WHERE migration_id=? AND revision=?',(origin['migration_id'],command['command_revision'])).fetchone()
            if row['task_id']!=task_id or row['attempt']!='initial':raise ValueError('不能用其他尝试的回执完成本任务')
            if plan['direction']=='apply':
                if not value['found'] or value['status']['phase']!='installed_closed':raise ValueError('完整迁移文件组尚未确认')
                status='succeeded'
            else:
                if not value['revoked_without_plan'] and (not value['found'] or value['status']['phase']!='rolled_back'):raise ValueError('原撤销屏障或整组回退尚未确认')
                status='cancelled' if value['revoked_without_plan'] else 'rolled_back'
            self.save_observation(db,task_id,origin,value);db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(task_id,'ingress-result',canonical(dict(schema_version=1,direction=plan['direction'],migration_id=origin['migration_id'],observation=value))))
            self._event(db,task_id,'verifying','原文件组及持久命令已核对，未恢复运行服务');db.execute('UPDATE tasks SET status=? WHERE id=?',(status,task_id));self._event(db,task_id,status,'原文件迁移或回退已确认；运行配置和业务恢复仍未确认');db.execute('DELETE FROM resource_locks WHERE task_id=?',(task_id,))

    def request_cancel(self,task_id,actor,authority):
        with self.connect(write=True,exclusive=True) as db:
            task,_,_=self.task_plan(db,task_id);self.permission(actor,authority,mutate=True)
            if task['status'] in TERMINAL:return
            db.execute('INSERT OR IGNORE INTO cancel_requests VALUES (?,?)',(task_id,self.clock()));sent=db.execute('SELECT 1 FROM ingress_commands WHERE task_id=?',(task_id,)).fetchone()
            status='cancelled' if sent is None else 'needs_attention';db.execute('UPDATE tasks SET status=? WHERE id=?',(status,task_id));self._event(db,task_id,status,'未发送命令，本次迁移已取消' if status=='cancelled' else '原意图可能已受理，保留影响锁，须明确核对及回退')
            if status=='cancelled':db.execute('DELETE FROM resource_locks WHERE task_id=?',(task_id,))

    def attention(self,task_id):
        with self.connect(write=True) as db:
            task,_,_=self.task_plan(db,task_id)
            if task['status'] not in TERMINAL:db.execute("UPDATE tasks SET status='needs_attention' WHERE id=?",(task_id,));self._event(db,task_id,'needs_attention','迁移原步骤或回执未确认，保留原意图和影响锁，未自动重发')

    def fail_or_attention(self,task_id):
        with self.connect(write=True,exclusive=True) as db:
            task,_,_=self.task_plan(db,task_id)
            if task['status'] in TERMINAL:return
            sent=db.execute('SELECT 1 FROM ingress_commands WHERE task_id=?',(task_id,)).fetchone()
            status='failed' if sent is None and task['status'] in ('queued','checking','needs_attention') else 'needs_attention'
            db.execute('UPDATE tasks SET status=? WHERE id=?',(status,task_id));self._event(db,task_id,status,'本次迁移没有持久节点意图，未发出受管命令' if status=='failed' else '原迁移意图可能已受理，保留影响锁，未自动重发')
            if status=='failed':db.execute('DELETE FROM resource_locks WHERE task_id=?',(task_id,))


class IngressJobs:
    def __init__(self,store,transport,authority,*,stopping=lambda:False):
        if transport is None:raise ValueError('迁移固定通道未配置')
        self.store,self.transport,self.authority,self.stopping=store,transport,authority,stopping

    def preview(self,actor,*,direction='apply'):
        roles=self.transport.topology['roles'];origin=self.store.origin(roles['head'],self.transport.topology['generation'])
        if origin is None:return self.store.create_preview(actor,self.transport.catalog(),self.authority,direction=direction)
        if origin['last_revision']==0 and origin['node_plan_sha256'] is None and direction=='apply':return self.store.create_preview(actor,self.transport.catalog(),self.authority,direction=direction,migration_id=origin['migration_id'])
        observation=self.transport.exchange('find',origin['spec'],origin['migration_id'])
        return self.store.create_preview(actor,origin['spec'],self.authority,direction=direction,migration_id=origin['migration_id'],observed=observation)

    def successor_preview(self,actor):
        self.store.permission(actor,self.authority,mutate=True);sampled=self.store.clock();roles=self.transport.topology['roles']
        origin=self.store.origin(roles['head'],self.transport.topology['generation'])
        if origin is None:raise ValueError('没有可接续的原迁移记录')
        fence=self.transport.fence(origin['spec'],origin['migration_id']);fresh=self.transport.catalog()
        return self.store.create_successor_preview(actor,fresh,fence,self.authority,observed_at=sampled)

    def submit_successor(self,actor,key,payload):
        try:
            plan=self.store.get_preview(actor,payload['preview_id']);self.store.live(plan,actor,self.authority)
            if plan['schema_version']!=2:raise ValueError('继任提交需要原schema2确认')
            with self.store.connect() as db:previous=self.store.origin_row(db.execute('SELECT * FROM ingress_origins WHERE migration_id=?',(plan['predecessor']['migration_id'],)).fetchone())
            if previous is None:raise ValueError('继任原前驱不存在')
            fence=self.transport.fence(previous['spec'],previous['migration_id'])
            return self.store.submit_successor(actor,key,payload,fence,self.authority)
        except Exception:
            self.store.permission(actor,self.authority)
            prior=self.store.find(actor,key)
            if prior is None:raise
            if prior['action']!=SUCCESSOR_ACTION or canonical(prior['payload'])!=canonical(payload):raise ValueError('继任原键已被其他参数使用')
            return prior

    def plan(self,task_id):
        with self.store.connect() as db:return self.store.task_plan(db,task_id)

    def admit(self,task_id,command):
        if self.stopping():raise ValueError('迁移工作线程正在停止，未发送新命令')
        self.store.admit(task_id,command,self.authority)
        if self.stopping():raise ValueError('迁移SQL准入后已停止，未发送新命令')

    def step(self,task_id,operation):
        if self.stopping():raise ValueError('迁移工作线程正在停止，未分配新命令')
        _,plan,_=self.plan(task_id);command=self.store.new_command(task_id,operation,plan['current_boot'],self.authority)
        args=dict(current_boot=command['expected_boot'],command_revision=command['command_revision'],command_key=command['command_key'],admit=lambda:self.admit(task_id,command))
        if operation!='prepare':args['plan_sha256']=command['plan_sha256']
        value=self.transport.exchange(operation,plan['spec'],plan['migration_id'],**args)
        self.store.observe(task_id,value,self.authority);return value

    def successor_admit(self,task_id,command):
        if self.stopping():raise ValueError('继任后台正在停止，未发送新命令')
        self.store.admit_successor(task_id,command,self.authority)
        if self.stopping():raise ValueError('继任SQL准入后已停止，未发送新命令')

    def run_successor(self,task_id):
        task=self.store.get(task_id)
        if task['action']!=SUCCESSOR_ACTION:raise ValueError('任务不是入口继任')
        if task['status'] in TERMINAL or self.stopping():return task
        if task['status']!='queued':raise ValueError('原继任任务已经开始或等待核查，不会重新执行')
        try:self.store.claim_successor(task_id,self.authority)
        except MigrationBusy:return self.store.get(task_id)
        except Exception:
            self.store.fail_if_queued(task_id,'继任任务尚未取得执行权，确认或权限未通过');raise
        try:
            _,plan,_=self.plan(task_id)
            with self.store.connect() as db:previous=self.store.origin_row(db.execute('SELECT * FROM ingress_origins WHERE migration_id=?',(plan['predecessor']['migration_id'],)).fetchone())
            if previous is None or self.stopping():raise ValueError('继任原记录不存在或后台正在停止')
            fresh=self.transport.catalog(write=True)
            if any(fresh[k]!=plan['spec'][k] for k in ('node_id','generation','component_version','component_digest','transport_pin','control_sha256','source_sha256','expected_boot')):raise ValueError('继任新来源在执行前变化')
            fence=self.transport.fence(previous['spec'],previous['migration_id'])
            if self.stopping():raise ValueError('继任后台正在停止，未分配原意图')
            command=self.store.new_successor_command(task_id,fence,self.authority)
            value=self.transport.exchange('prepare',plan['spec'],task_id,current_boot=command['expected_boot'],command_revision=command['command_revision'],command_key=command['command_key'],predecessor=command['predecessor'],admit=lambda:self.successor_admit(task_id,command))
            self.store.observe(task_id,value,self.authority)
            if self.stopping():raise ValueError('继任后台正在停止，未分配应用意图')
            command=self.store.new_successor_apply(task_id,self.authority)
            value=self.transport.exchange('apply',plan['spec'],task_id,plan_sha256=command['plan_sha256'],current_boot=command['expected_boot'],command_revision=command['command_revision'],command_key=command['command_key'],admit=lambda:self.successor_admit(task_id,command))
            self.store.observe(task_id,value,self.authority);self.store.finish(task_id,value,self.authority)
        except Exception:
            self.store.fail_or_attention(task_id);raise
        return self.store.get(task_id)

    def reconcile_successor(self,task_id):
        task=self.store.get(task_id)
        if task['action']!=SUCCESSOR_ACTION:raise ValueError('任务不是入口继任')
        if task['status'] in TERMINAL or task['status']=='queued':return task
        _,plan,_=self.plan(task_id)
        try:
            observation=self.transport.exchange('find',plan['spec'],task_id,predecessor=plan['predecessor']);self.store.observe(task_id,observation,self.authority)
            try:self.store.finish(task_id,observation,self.authority)
            except ValueError:self.store.attention(task_id)
        except Exception:
            self.store.attention(task_id);raise
        return self.store.get(task_id)

    def run(self,task_id):
        task=self.store.get(task_id)
        if task['action']!=ACTION:raise ValueError('任务不是入口迁移')
        if task['status'] in TERMINAL or self.stopping():return task
        if task['status']!='queued':raise ValueError('原迁移已经开始或等待核查，不会重新执行')
        try:
            self.store.claim_migration(task_id,self.authority)
        except MigrationBusy:return self.store.get(task_id)
        except Exception:
            self.store.fail_if_queued(task_id,'原迁移尚未取得执行权，确认或权限未通过');raise
        try:
            _,plan,origin=self.plan(task_id)
            if plan['direction']=='apply' and origin['node_plan_sha256'] is None:
                current=self.transport.catalog(write=True)
                if any(current[k]!=plan['spec'][k] for k in ('node_id','generation','component_version','component_digest','transport_pin','control_sha256','source_sha256','expected_boot')):raise ValueError('迁移命令发出前完整来源已变化')
                self.step(task_id,'prepare')
            self.step(task_id,plan['direction'])
            observation=self.transport.exchange('find',plan['spec'],plan['migration_id']);self.store.observe(task_id,observation,self.authority);self.store.finish(task_id,observation,self.authority)
        except Exception:
            self.store.fail_or_attention(task_id);raise
        return self.store.get(task_id)

    def reconcile(self,task_id):
        task=self.store.get(task_id)
        if task['status'] in TERMINAL or task['status']=='queued':return task
        _,plan,_=self.plan(task_id)
        try:
            observation=self.transport.exchange('find',plan['spec'],plan['migration_id']);self.store.observe(task_id,observation,self.authority)
            try:self.store.finish(task_id,observation,self.authority)
            except ValueError:self.store.attention(task_id)
        except Exception:
            self.store.attention(task_id);raise
        return self.store.get(task_id)


class IngressRecoveryStore(IngressStore):
    def __init__(self,path,*,clock=time.time):
        super().__init__(path,clock=clock)
        with self.connect() as db:db.executescript('''
CREATE TABLE IF NOT EXISTS ingress_recovery_previews(id TEXT PRIMARY KEY,actor TEXT NOT NULL,plan TEXT NOT NULL,
 request_id TEXT UNIQUE REFERENCES tasks(id));
CREATE TABLE IF NOT EXISTS ingress_recoveries(serial INTEGER PRIMARY KEY AUTOINCREMENT,request_id TEXT NOT NULL UNIQUE REFERENCES tasks(id),
 task_id TEXT NOT NULL REFERENCES ingress_tasks(task_id),preview_id TEXT NOT NULL UNIQUE REFERENCES ingress_recovery_previews(id));
''')

    @staticmethod
    def reconfirmed_spec(spec,original=None):
        fields(spec,('node_id','generation','component_version','component_digest','transport_pin','control_sha256','source_sha256','expected_boot','source'));checked_source(spec['source'])
        if any(spec[k]!=spec['source'][k] for k in ('node_id','generation','component_version','component_digest','source_sha256')) or spec['expected_boot']!=spec['source']['boot_id'] or not sha(spec['transport_pin']) or not sha(spec['control_sha256']):raise ValueError('重新确认来源的身份、完整摘要或启动绑定无效')
        if original is not None and any(spec[k]!=original[k] for k in ('node_id','generation','component_version','component_digest','transport_pin','control_sha256')):raise ValueError('重新确认不能更换原节点、组件、认证连接或控制策略')

    @staticmethod
    def validate_recovery_plan(plan):
        version=plan.get('schema_version') if isinstance(plan,dict) else None
        fields(plan,('schema_version','preview_id','actor','parent_task_id','migration_id','direction','current_boot','node_plan_sha256','command_revision','observed_command_revision','observation','origin_spec_sha256','control_generation','created_at','expires_at','plan_sha256')+(('unprepared_spec',) if type(version) is int and version==2 else ('unprepared_spec','predecessor') if type(version) is int and version==3 else ()))
        if type(version) is not int or version not in (1,2,3) or any(not migration_id(plan[k]) for k in ('preview_id','parent_task_id','migration_id')) or plan['direction'] not in ('apply','rollback') or not boot(plan['current_boot']) or plan['node_plan_sha256'] is not None and not sha(plan['node_plan_sha256']) or any(type(plan[k]) is not int or not 0<=plan[k]<=2**31-1 for k in ('command_revision','observed_command_revision')) or plan['observed_command_revision']>plan['command_revision'] or not sha(plan['origin_spec_sha256']) or not identifier(plan['control_generation']) or not finite(plan['created_at']) or plan['expires_at']!=plan['created_at']+120 or plan['plan_sha256']!=fingerprint({k:v for k,v in plan.items() if k!='plan_sha256'}):raise ValueError('恢复预览范围、原序号、期限或摘要无效')
        if version==3:
            checked_predecessor(plan['predecessor'])
            if plan['predecessor']['migration_id']==plan['migration_id'] or plan['predecessor']['command_revision']>=plan['command_revision']:raise ValueError('继任恢复前驱或序号无效')
        if version==2 or version==3 and plan['unprepared_spec'] is not None:
            IngressRecoveryStore.reconfirmed_spec(plan['unprepared_spec'])
            if plan['direction']!='rollback' or plan['node_plan_sha256'] is not None or plan['observation']['found'] is not False or plan['unprepared_spec']['expected_boot']!=plan['current_boot'] or plan['unprepared_spec']['generation']!=plan['control_generation'] or not -5<=plan['created_at']-plan['unprepared_spec']['source']['checked_at']<=30:raise ValueError('重新确认只允许新鲜来源下的无计划旧意图撤销')
        text(plan['actor'])

    def recovery_preview_db(self,db,actor,preview_id):
        row=db.execute('SELECT * FROM ingress_recovery_previews WHERE id=?',(preview_id,)).fetchone()
        if row is None or row['actor']!=actor:raise ValueError('恢复预览不存在或原身份不同')
        plan=json.loads(row['plan']);self.validate_recovery_plan(plan)
        if plan['preview_id']!=preview_id or plan['actor']!=actor:raise ValueError('恢复预览持久关联不符')
        return row,plan

    def get_recovery_preview(self,actor,preview_id):
        with self.connect() as db:return self.recovery_preview_db(db,actor,preview_id)[1]

    def recovery_parent(self,db,task_id,*,successor=False):
        task,original,origin=self.task_plan(db,task_id);self.holds(db,task_id,original)
        if task['action']!=(SUCCESSOR_ACTION if successor else ACTION):raise ValueError('继任任务需要绑定原前驱的独立恢复流程')
        if successor and self.current_origin(db,origin['node_id'],origin['generation'])!=origin:raise ValueError('继任恢复必须属于当前槽位')
        if task['status']!='needs_attention':raise ValueError('原迁移不在待明确恢复阶段')
        return task,original,origin

    def create_recovery_preview(self,actor,task_id,direction,observed,authority,*,current_boot,observed_at=None,unprepared_spec=None,successor=False):
        text(actor);sampled=self.clock() if observed_at is None else observed_at
        with self.connect(write=True,exclusive=True) as db:
            self.permission(actor,authority,mutate=True);_,original,origin=self.recovery_parent(db,task_id,successor=successor);now=self.clock()
            if not finite(sampled) or not finite(now) or not -5<=now-sampled<=30:raise ValueError('恢复原观测已过期，不能等锁后变新')
            command=self.known_observation(db,origin,observed)
            plan_sha=observed['status']['plan_sha256'] if observed['found'] else None
            if origin['node_plan_sha256'] is not None and plan_sha!=origin['node_plan_sha256'] or not boot(current_boot) or observed['found'] and current_boot!=observed['status']['current_boot'] or not observed['found'] and unprepared_spec is None and current_boot!=original['spec']['expected_boot']:raise ValueError('原计划缺失或明确启动身份不符')
            if unprepared_spec is not None:self.reconfirmed_spec(unprepared_spec,original['spec'])
            # 无Node计划时，调用者还须以新鲜完整来源证明本次boot；Jobs负责实际采样。
            self.save_observation(db,task_id,origin,observed)
            plan=dict(schema_version=1,preview_id=uuid.uuid4().hex,actor=actor,parent_task_id=task_id,migration_id=origin['migration_id'],direction=direction,current_boot=current_boot,node_plan_sha256=plan_sha,command_revision=origin['last_revision'],observed_command_revision=command['command_revision'] if command else 0,observation=observed,origin_spec_sha256=fingerprint(origin['spec']),control_generation=origin['generation'],created_at=now,expires_at=now+120)
            if successor:plan.update(schema_version=3,unprepared_spec=unprepared_spec,predecessor=original['predecessor'])
            elif unprepared_spec is not None:plan.update(schema_version=2,unprepared_spec=unprepared_spec)
            plan['plan_sha256']=fingerprint(plan);self.validate_recovery_plan(plan);db.execute('INSERT INTO ingress_recovery_previews VALUES (?,?,?,NULL)',(plan['preview_id'],actor,canonical(plan)))
        return plan

    @staticmethod
    def snapshot_matches(plan,origin):
        if plan['migration_id']!=origin['migration_id'] or plan['control_generation']!=origin['generation'] or plan['origin_spec_sha256']!=fingerprint(origin['spec']) or plan['command_revision']!=origin['last_revision'] or plan['node_plan_sha256']!=origin['node_plan_sha256']:raise ValueError('恢复确认后原记录或意图已变化')

    def submit_recovery(self,actor,key,payload,authority,*,successor=False):
        text(actor);text(key);check_payload(payload);encoded=canonical(payload)
        with self.connect(write=True,exclusive=True) as db:
            self.permission(actor,authority);self.reject_recovery_key(db,actor,key);prior=db.execute('SELECT * FROM tasks WHERE actor=? AND idem_key=?',(actor,key)).fetchone()
            if prior is not None:
                if prior['action']!='recover_ingress' or prior['payload']!=encoded:raise ValueError('原键已被其他请求使用')
                request_id=prior['id']
            else:
                if db.execute('SELECT 1 FROM submission_withdrawals WHERE actor=? AND idem_key=?',(actor,key)).fetchone():raise ValueError('原恢复申请已经撤销')
                row,plan=self.recovery_preview_db(db,actor,payload['preview_id'])
                if (plan['schema_version']==3)!=successor:raise ValueError('恢复确认必须使用匹配的继任执行通道')
                self.live(plan,actor,authority)
                if row['request_id'] is not None or any(plan[k]!=v for k,v in payload.items()):raise ValueError('恢复预览已使用或原确认不同')
                _,original,origin=self.recovery_parent(db,plan['parent_task_id'],successor=successor);self.snapshot_matches(plan,origin)
                if successor and plan['predecessor']!=original['predecessor']:raise ValueError('继任恢复前驱与原任务不同')
                if db.execute("SELECT 1 FROM ingress_recoveries r JOIN tasks t ON t.id=r.request_id WHERE r.task_id=? AND t.status IN ('queued','checking','running','verifying')",(plan['parent_task_id'],)).fetchone():raise ValueError('已有明确恢复申请正在排队或执行')
                request_id=uuid.uuid4().hex;db.execute('INSERT INTO tasks VALUES (?,?,?,?,?,?,?)',(request_id,actor,key,'recover_ingress',encoded,'queued',self.clock()))
                db.execute('INSERT INTO ingress_recoveries(request_id,task_id,preview_id) VALUES (?,?,?)',(request_id,plan['parent_task_id'],plan['preview_id']));db.execute('UPDATE ingress_recovery_previews SET request_id=? WHERE id=?',(request_id,row['id']));self._event(db,request_id,'queued','明确恢复申请已持久受理；原任务和影响锁保持')
                db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(request_id,'ingress-recovery-plan',canonical(plan)))
        return self.get(request_id)

    def submit_successor_recovery(self,actor,key,payload,authority):
        return self.submit_recovery(actor,key,payload,authority,successor=True)

    def withdraw_recovery(self,actor,key,payload,authority):
        check_payload(payload)
        return self.withdraw(actor,key,'recover_ingress',payload,before_write=lambda:self.permission(actor,authority,mutate=True))

    def recovery_record(self,db,request_id):
        request=db.execute('SELECT * FROM tasks WHERE id=?',(request_id,)).fetchone();ref=db.execute('SELECT * FROM ingress_recoveries WHERE request_id=?',(request_id,)).fetchone()
        if request is None or request['action']!='recover_ingress' or ref is None:raise ValueError('原恢复申请不存在')
        row,plan=self.recovery_preview_db(db,request['actor'],ref['preview_id'])
        if row['request_id']!=request_id or ref['task_id']!=plan['parent_task_id'] or json.loads(request['payload'])!={k:plan[k] for k in ('preview_id','plan_sha256','control_generation')}:raise ValueError('原恢复申请与确认关联不符')
        return request,plan,ref

    def recovery_history(self,request_id):
        with self.connect() as db:return self.recovery_record(db,request_id)[1]

    def recovery_context(self,db,request_id,*,latest=True):
        request,plan,ref=self.recovery_record(db,request_id)
        if latest and db.execute('SELECT request_id FROM ingress_recoveries WHERE task_id=? ORDER BY serial DESC LIMIT 1',(ref['task_id'],)).fetchone()[0]!=request_id:raise ValueError('原恢复申请已经被新确认替代')
        _,original,origin=self.task_plan(db,ref['task_id']);self.known_observation(db,origin,plan['observation'])
        if plan['schema_version']==2:self.reconfirmed_spec(plan['unprepared_spec'],original['spec'])
        if plan['schema_version']==3:
            if original['schema_version']!=2 or plan['predecessor']!=original['predecessor']:raise ValueError('继任恢复前驱与原任务不同')
            if plan['unprepared_spec'] is not None:self.reconfirmed_spec(plan['unprepared_spec'],original['spec'])
        return request,plan,original,origin

    def claim_recovery(self,request_id,authority):
        with self.connect(write=True,exclusive=True) as db:
            request,plan,_,origin=self.recovery_context(db,request_id);self.live(plan,request['actor'],authority);self.recovery_parent(db,plan['parent_task_id'],successor=plan['schema_version']==3);self.snapshot_matches(plan,origin)
            if request['status']!='queued':raise ValueError('原恢复申请不能重新开始')
            db.execute("UPDATE tasks SET status='running' WHERE id=?",(request_id,));self._event(db,request_id,'running','明确恢复申请取得执行权，尚未发送新命令')

    def recovery_admission(self,db,request_id,authority):
        request,plan,original,origin=self.recovery_context(db,request_id);self.live(plan,request['actor'],authority);self.recovery_parent(db,plan['parent_task_id'],successor=plan['schema_version']==3)
        if request['status']!='running' or db.execute('SELECT 1 FROM cancel_requests WHERE task_id=?',(request_id,)).fetchone():raise ValueError('恢复申请已中断或取消，未发送新命令')
        if origin['last_revision']<plan['command_revision'] or plan['origin_spec_sha256']!=fingerprint(origin['spec']) or db.execute('SELECT 1 FROM ingress_commands WHERE migration_id=? AND revision>? AND attempt!=?',(origin['migration_id'],plan['command_revision'],request_id)).fetchone():raise ValueError('本次恢复的原记录已变化')
        if origin['node_plan_sha256']!=plan['node_plan_sha256'] and (plan['node_plan_sha256'] is not None or not db.execute("SELECT 1 FROM ingress_commands WHERE task_id=? AND attempt=? AND operation='prepare'",(plan['parent_task_id'],request_id)).fetchone()):raise ValueError('完整计划不是本次确认或本次准备')
        return request,plan,original,origin

    def new_recovery_command(self,request_id,operation,authority):
        with self.connect(write=True,exclusive=True) as db:
            _,plan,original,origin=self.recovery_admission(db,request_id,authority)
            if operation not in (('prepare','apply') if plan['direction']=='apply' else ('rollback',)) or operation=='prepare' and origin['node_plan_sha256'] is not None or operation=='apply' and origin['node_plan_sha256'] is None or origin['last_revision']>=2**31-1 or db.execute('SELECT 1 FROM ingress_commands WHERE task_id=? AND attempt=? AND operation=?',(plan['parent_task_id'],request_id,operation)).fetchone():raise ValueError('本次恢复步骤无效或已有持久意图，未自动重发')
            command={k:original['spec'][k] for k in ('node_id','generation','component_digest','source_sha256')};command.update(migration_id=origin['migration_id'],operation=operation,expected_boot=plan['current_boot'],command_revision=origin['last_revision']+1,command_key=uuid.uuid4().hex)
            if operation!='prepare':command['plan_sha256']=origin['node_plan_sha256']
            if plan['schema_version']==2 or plan['schema_version']==3 and plan['unprepared_spec'] is not None:command['unprepared_source_sha256']=plan['unprepared_spec']['source_sha256']
            if plan['schema_version']==3 and (operation=='prepare' or operation=='rollback' and origin['node_plan_sha256'] is None):command['predecessor']=plan['predecessor']
            checked_command(command,original['spec'],origin['migration_id']);db.execute('UPDATE ingress_origins SET last_revision=? WHERE migration_id=?',(command['command_revision'],origin['migration_id']));db.execute('INSERT INTO ingress_commands VALUES (?,?,?,?,?,?)',(origin['migration_id'],command['command_revision'],plan['parent_task_id'],request_id,operation,canonical(command)));self._event(db,request_id,'running','本次恢复命令意图已持久保存：'+operation)
        return command

    def admit_recovery(self,request_id,command,authority):
        with self.connect(write=True,exclusive=True) as db:
            _,plan,original,origin=self.recovery_admission(db,request_id,authority);checked_command(command,original['spec'],origin['migration_id']);row=db.execute('SELECT * FROM ingress_commands WHERE migration_id=? AND revision=?',(origin['migration_id'],command['command_revision'])).fetchone()
            if row is None or row['task_id']!=plan['parent_task_id'] or row['attempt']!=request_id or row['command']!=canonical(command) or command['command_revision']!=origin['last_revision']:raise ValueError('命令不属于本次明确恢复的最新持久意图')

    def observe_recovery(self,request_id,value,authority):
        with self.connect(write=True,exclusive=True) as db:
            request,plan,_,origin=self.recovery_context(db,request_id);self.permission(request['actor'],authority,mutate=True);self.recovery_parent(db,plan['parent_task_id'],successor=plan['schema_version']==3)
            if request['status'] in TERMINAL:raise ValueError('已结束的恢复申请不能追加观测')
            self.save_observation(db,plan['parent_task_id'],origin,value)

    def finish_recovery(self,request_id,value,authority):
        with self.connect(write=True,exclusive=True) as db:
            request,plan,_,origin=self.recovery_context(db,request_id);self.permission(request['actor'],authority,mutate=True);self.recovery_parent(db,plan['parent_task_id'],successor=plan['schema_version']==3)
            if request['status'] not in ('running','needs_attention') or db.execute('SELECT 1 FROM cancel_requests WHERE task_id=?',(request_id,)).fetchone():raise ValueError('原恢复未开始、已结束或已取消')
            command=self.known_observation(db,origin,value)
            if command is None or command['command_revision']!=origin['last_revision'] or command['operation']!=plan['direction'] or (value['status']['current_boot'] if value['found'] else command['expected_boot'])!=plan['current_boot']:raise ValueError('最新原命令或本次明确启动身份未完成')
            if (plan['schema_version']==2 or plan['schema_version']==3 and plan['unprepared_spec'] is not None) and command.get('unprepared_source_sha256')!=plan['unprepared_spec']['source_sha256']:raise ValueError('原撤销回执未绑定本次明确来源，保留待核查')
            row=db.execute('SELECT task_id,attempt FROM ingress_commands WHERE migration_id=? AND revision=?',(origin['migration_id'],command['command_revision'])).fetchone()
            acknowledged=command['command_revision']==plan['command_revision']==plan['observed_command_revision'] and command==plan['observation']['command']
            if row['task_id']!=plan['parent_task_id'] or row['attempt']!=request_id and not acknowledged:raise ValueError('不是本次恢复命令或已明确确认的原任务完成回执')
            if plan['direction']=='apply':
                if not value['found'] or value['status']['phase']!='installed_closed':raise ValueError('原完整文件组未确认迁移完成')
                status='succeeded'
            else:
                if not value['revoked_without_plan'] and (not value['found'] or value['status']['phase']!='rolled_back'):raise ValueError('原撤销屏障或完整回退未确认')
                status='cancelled' if value['revoked_without_plan'] else 'rolled_back'
            self.save_observation(db,plan['parent_task_id'],origin,value);result=dict(schema_version=1,direction=plan['direction'],migration_id=origin['migration_id'],recovery_request_id=request_id,observation=value)
            db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(plan['parent_task_id'],'ingress-result',canonical(result)));db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(request_id,'ingress-recovery-result',canonical(result)))
            db.execute('UPDATE tasks SET status=? WHERE id=?',(status,plan['parent_task_id']));self._event(db,plan['parent_task_id'],status,'明确恢复已核对完整文件组；运行服务及业务仍未恢复')
            db.execute("UPDATE tasks SET status='succeeded' WHERE id=?",(request_id,));self._event(db,request_id,'succeeded','本次明确恢复完成，原任务结果已同事务保存');db.execute('DELETE FROM resource_locks WHERE task_id=?',(plan['parent_task_id'],))

    def cancel_recovery(self,request_id,actor,authority):
        with self.connect(write=True,exclusive=True) as db:
            request,plan,_,_=self.recovery_context(db,request_id,latest=False);self.permission(actor,authority,mutate=True)
            if request['status'] in TERMINAL:return
            db.execute('INSERT OR IGNORE INTO cancel_requests VALUES (?,?)',(request_id,self.clock()));sent=db.execute('SELECT 1 FROM ingress_commands WHERE task_id=? AND attempt=?',(plan['parent_task_id'],request_id)).fetchone();status='needs_attention' if sent else 'cancelled'
            db.execute('UPDATE tasks SET status=? WHERE id=?',(status,request_id));self._event(db,request_id,status,'本次恢复停止，原任务、命令及影响锁保持')

    def recovery_attention(self,request_id):
        with self.connect(write=True,exclusive=True) as db:
            request,_,_,_=self.recovery_context(db,request_id,latest=False)
            if request['status'] not in TERMINAL:db.execute("UPDATE tasks SET status='needs_attention' WHERE id=?",(request_id,));self._event(db,request_id,'needs_attention','本次恢复原结果未确认，未自动重发；原任务及影响锁保持')

    def ingress_candidates(self,*,pending=False,after=None):
        where="t.action IN ('migrate_ingress','recover_ingress','migrate_ingress_successor') AND t.status="+"'queued'" if not pending else "t.status IN ('checking','running','verifying','needs_attention') AND ((t.action IN ('migrate_ingress','migrate_ingress_successor') AND NOT EXISTS(SELECT 1 FROM ingress_recoveries r WHERE r.task_id=t.id)) OR (t.action='recover_ingress' AND EXISTS(SELECT 1 FROM ingress_recoveries r WHERE r.request_id=t.id AND r.serial=(SELECT max(new.serial) FROM ingress_recoveries new WHERE new.task_id=r.task_id))))"
        params=[]
        if after is not None:where+=' AND (t.created_at,t.id)>(?,?)';params.extend(after)
        with self.connect() as db:return [dict(row) for row in db.execute('SELECT t.id,t.action,t.created_at FROM tasks t WHERE '+where+' ORDER BY t.created_at,t.id LIMIT 100',params)]

    def confirm_recovery_observation(self,request_id,value,authority):
        with self.connect(write=True,exclusive=True) as db:
            request,plan,_,origin=self.recovery_context(db,request_id);self.permission(request['actor'],authority,mutate=True);self.recovery_parent(db,plan['parent_task_id'],successor=plan['schema_version']==3);self.snapshot_matches(plan,origin)
            command=self.known_observation(db,origin,value);revision=command['command_revision'] if command else 0;plan_sha=value['status']['plan_sha256'] if value['found'] else None
            if request['status']!='running' or not plan['observed_command_revision']<=revision<=plan['command_revision'] or plan_sha!=plan['node_plan_sha256'] or value['found'] and value['status']['current_boot']!=plan['current_boot']:raise ValueError('本次确认后Node原计划、命令或启动身份变化，请重新预览')
            self.save_observation(db,plan['parent_task_id'],origin,value)


class IngressRecoveryJobs(IngressJobs):
    def context(self,request_id,*,latest=True):
        with self.store.connect() as db:return self.store.recovery_context(db,request_id,latest=latest)

    def current(self,request_id):
        with self.store.connect() as db:
            _,plan,_,_=self.store.recovery_context(db,request_id,latest=False)
            return db.execute('SELECT request_id FROM ingress_recoveries WHERE task_id=? ORDER BY serial DESC LIMIT 1',(plan['parent_task_id'],)).fetchone()[0]==request_id

    def unprepared_source(self,original,current_boot,confirmed=None):
        fresh=self.transport.catalog();spec=original['spec'] if confirmed is None else confirmed
        self.store.reconfirmed_spec(fresh,original['spec'])
        if any(fresh[k]!=spec[k] for k in ('node_id','generation','component_version','component_digest','transport_pin','control_sha256','source_sha256','expected_boot')) or fresh['expected_boot']!=current_boot or confirmed is not None and {k:v for k,v in fresh['source'].items() if k!='checked_at'}!={k:v for k,v in confirmed['source'].items() if k!='checked_at'}:raise ValueError('未准备原迁移的本次明确来源或启动身份已变化')
        return fresh

    def recovery_preview(self,actor,task_id,*,direction='apply'):
        self.store.permission(actor,self.authority,mutate=True)
        with self.store.connect() as db:_,original,origin=self.store.recovery_parent(db,task_id)
        sampled=self.store.clock();value=self.transport.exchange('find',original['spec'],origin['migration_id']);current_boot=value['status']['current_boot'] if value['found'] else original['spec']['expected_boot']
        reconfirmed=None
        if not value['found']:
            fresh=self.transport.catalog();self.store.reconfirmed_spec(fresh,original['spec'])
            if any(fresh[k]!=original['spec'][k] for k in ('source_sha256','expected_boot')):
                if direction!='rollback':raise ValueError('来源变化后只能明确撤销旧意图，不能继续旧迁移')
                reconfirmed=fresh;current_boot=fresh['expected_boot']
            else:self.unprepared_source(original,current_boot)
        return self.store.create_recovery_preview(actor,task_id,direction,value,self.authority,current_boot=current_boot,observed_at=sampled,unprepared_spec=reconfirmed)

    def successor_recovery_preview(self,actor,task_id,*,direction='apply'):
        self.store.permission(actor,self.authority,mutate=True)
        with self.store.connect() as db:_,original,origin=self.store.recovery_parent(db,task_id,successor=True)
        sampled=self.store.clock();value=self.transport.exchange('find',original['spec'],origin['migration_id'],predecessor=original['predecessor']);current_boot=value['status']['current_boot'] if value['found'] else original['spec']['expected_boot'];reconfirmed=None
        if not value['found']:
            fresh=self.transport.catalog();self.store.reconfirmed_spec(fresh,original['spec'])
            if any(fresh[k]!=original['spec'][k] for k in ('source_sha256','expected_boot')):
                if direction!='rollback':raise ValueError('来源变化后只能明确撤销旧意图')
                reconfirmed=fresh;current_boot=fresh['expected_boot']
            else:self.unprepared_source(original,current_boot)
        return self.store.create_recovery_preview(actor,task_id,direction,value,self.authority,current_boot=current_boot,observed_at=sampled,unprepared_spec=reconfirmed,successor=True)

    def admit_recovery(self,request_id,command):
        if self.stopping():raise ValueError('迁移恢复工作正在停止，未发送新命令')
        _,plan,original,_=self.context(request_id)
        if plan['schema_version']==2 or plan['schema_version']==3 and plan['unprepared_spec'] is not None:self.unprepared_source(original,plan['current_boot'],plan['unprepared_spec'])
        self.store.admit_recovery(request_id,command,self.authority)
        if self.stopping():raise ValueError('恢复SQL准入后已停止，未发送新命令')

    def recovery_step(self,request_id,operation):
        if self.stopping():raise ValueError('迁移恢复正在停止，未分配新命令')
        _,plan,original,_=self.context(request_id);command=self.store.new_recovery_command(request_id,operation,self.authority)
        args=dict(current_boot=command['expected_boot'],command_revision=command['command_revision'],command_key=command['command_key'],admit=lambda:self.admit_recovery(request_id,command))
        if operation!='prepare':args['plan_sha256']=command['plan_sha256']
        if 'unprepared_source_sha256' in command:args['unprepared_source_sha256']=command['unprepared_source_sha256']
        if 'predecessor' in command:args['predecessor']=command['predecessor']
        value=self.transport.exchange(operation,original['spec'],plan['migration_id'],**args);self.store.observe_recovery(request_id,value,self.authority);return value

    def can_acknowledge(self,request_id,value):
        with self.store.connect() as db:
            _,plan,_,origin=self.store.recovery_context(db,request_id);command=value['command']
            if command is None or command['operation']!=plan['direction'] or command['command_revision']!=origin['last_revision'] or command!=plan['observation']['command'] or command['command_revision']!=plan['command_revision'] or command['command_revision']!=plan['observed_command_revision']:return False
            row=db.execute('SELECT task_id FROM ingress_commands WHERE migration_id=? AND revision=?',(origin['migration_id'],command['command_revision'])).fetchone()
            complete=value['found'] and value['status']['phase']==('installed_closed' if plan['direction']=='apply' else 'rolled_back') or plan['direction']=='rollback' and value['revoked_without_plan']
            if not value['found'] and (command['expected_boot']!=plan['current_boot'] or (plan['schema_version']==2 or plan['schema_version']==3 and plan['unprepared_spec'] is not None) and command.get('unprepared_source_sha256')!=plan['unprepared_spec']['source_sha256']):return False
            return row is not None and row['task_id']==plan['parent_task_id'] and complete

    def run_recovery(self,request_id):
        request=self.store.get(request_id)
        if request['action']!='recover_ingress':raise ValueError('任务不是明确迁移恢复申请')
        if request['status'] in TERMINAL or self.stopping():return request
        if request['status']!='queued':raise ValueError('原恢复已经开始或中断，不会重新发送')
        try:self.store.claim_recovery(request_id,self.authority)
        except Exception:
            self.store.fail_if_queued(request_id,'恢复申请尚未取得执行权，原确认或权限未通过');raise
        try:
            _,plan,original,_=self.context(request_id);value=self.transport.exchange('find',original['spec'],plan['migration_id'],**(dict(predecessor=plan['predecessor']) if plan['schema_version']==3 else {}))
            if not value['found']:self.unprepared_source(original,plan['current_boot'],plan.get('unprepared_spec'))
            self.store.confirm_recovery_observation(request_id,value,self.authority)
            if not self.can_acknowledge(request_id,value):
                if plan['direction']=='apply' and not value['found']:self.recovery_step(request_id,'prepare')
                self.recovery_step(request_id,plan['direction']);value=self.transport.exchange('find',original['spec'],plan['migration_id'],**(dict(predecessor=plan['predecessor']) if plan['schema_version']==3 else {}));self.store.observe_recovery(request_id,value,self.authority)
            self.store.finish_recovery(request_id,value,self.authority)
        except Exception:
            self.store.recovery_attention(request_id);raise
        return self.store.get(request_id)

    def reconcile_recovery(self,request_id):
        request=self.store.get(request_id)
        if request['action']!='recover_ingress':raise ValueError('任务不是明确迁移恢复申请')
        if request['status'] in TERMINAL or request['status']=='queued' or not self.current(request_id):return request
        _,plan,original,_=self.context(request_id)
        try:
            value=self.transport.exchange('find',original['spec'],plan['migration_id'],**(dict(predecessor=plan['predecessor']) if plan['schema_version']==3 else {}));self.store.observe_recovery(request_id,value,self.authority)
            try:self.store.finish_recovery(request_id,value,self.authority)
            except ValueError:self.store.recovery_attention(request_id)
        except Exception:
            self.store.recovery_attention(request_id);raise
        return self.store.get(request_id)
