"""维护的持久预览和原意图；接线执行器前不开放电源任务入口。"""
import json
from contextlib import nullcontext
import re
import time
import uuid

from core.database import canonical
from core.maintenance import check_request, maintenance_impact
from core.modes import identifier
from core.system_versions import finite
from .errors import UnconfirmedNodeAction
from .power_transport import boot, checked_completion, checked_receipt, fingerprint, SCHEDULE
from .maintenance_transport import validate_context, checked_preparation, PARAMS as PREPARATION_PARAMS
from .recipes import fields, text
from .store import TaskStore, TERMINAL
from .maintenance_evidence import validate_observation
from .ingress_schema import require_maintenance_format, require_completion_intent_format, require_completion_sending_format, require_recovery_fence_format, require_completion_parent_fence_format, require_completion_archive_format, require_daemon_lock, has_completion_archive, version as ingress_schema_version

ACTION='maintain_power'
MAX_RECOVERY_DRAFT_COUNT=32
MAX_RECOVERY_DRAFT_BYTES=512*1024
MAX_RECOVERY_FENCE_COUNT=128
SCHEMA='''CREATE TABLE IF NOT EXISTS maintenance_previews(
id TEXT PRIMARY KEY,actor TEXT NOT NULL,plan TEXT NOT NULL,sha256 TEXT NOT NULL,
expires_at REAL NOT NULL,task_id TEXT UNIQUE REFERENCES tasks(id));'''


def check_payload(payload):
    fields(payload,('preview_id','plan_sha256','control_generation'))
    if not isinstance(payload['preview_id'],str) or re.fullmatch(r'[0-9a-f]{32}',payload['preview_id']) is None or not isinstance(payload['plan_sha256'],str) or re.fullmatch(r'[0-9a-f]{64}',payload['plan_sha256']) is None or not identifier(payload['control_generation']):raise ValueError('维护原计划编号、摘要或控制代次无效')


def closed(value):return value['phase']=='rejected' or value['phase']=='cancelled' and value['timer_stop_confirmed'] is True


def checked_archive(row):
    original=json.loads(row['original'])
    if not isinstance(original,dict) or fingerprint(original)!=row['sha256'] or any(original.get(field)!=row[field] for field in ('id','actor','request_key','parent_task_id','node_id')) or original.get('status')!='accepted':raise ValueError('原收尾封存记录不一致')
    return original


class MaintenanceStore(TaskStore):
    def __init__(self,path,*,clock=time.time):
        super().__init__(path);self.clock=clock
        with self.connect() as db:db.execute(SCHEMA)

    @staticmethod
    def permission(actor,authority,*,generation=None,write=False):
        value=authority(actor)
        if not isinstance(value,dict) or value.get('role')!='admin' or value.get('read_only') is not False:raise ValueError('维护需要当前管理员及非只读服务')
        if write and (value.get('power_maintenance') is not True or value.get('execution_ready') is not True or value.get('generation')!=generation):raise ValueError('维护执行器、独立开关或控制代次未就绪')

    @staticmethod
    def registry(db):
        row=db.execute('SELECT payload FROM registry_revisions ORDER BY revision DESC LIMIT 1').fetchone()
        if row is None:raise ValueError('维护缺少登记目录')
        return json.loads(row[0])

    @staticmethod
    def validate_plan(plan):
        version=plan.get('schema_version') if isinstance(plan,dict) else None
        fields(plan,('schema_version','preview_id','actor','request','registry','impact','nodes','coordinator_node','control_generation','created_at','expires_at','plan_sha256')+(('preparation',) if version==2 else ()))
        if type(version) is not int or version not in (1,2) or plan['plan_sha256']!=fingerprint({k:v for k,v in plan.items() if k!='plan_sha256'}) or not finite(plan['created_at']) or not finite(plan['expires_at']) or not plan['created_at']<plan['expires_at'] or not identifier(plan['control_generation']):raise ValueError('维护计划摘要、时间或控制代次无效')
        check_request(plan['registry'],plan['request'])
        expected=maintenance_impact(plan['registry'],plan['request'],{},plan['coordinator_node'],plan['created_at']);impact=plan['impact']
        for key in ('action','registry_revision','registry_sha256','power_nodes','power_order','coordinator_targeted','affected_nodes','guard_nodes','dependency_stop_order','protected_services','required_locks'):
            if canonical(impact.get(key))!=canonical(expected[key]):raise ValueError('维护影响与登记范围或资源锁不符')
        if fingerprint([{k:v for k,v in row.items() if k!='state'} for row in impact.get('services',[])])!=fingerprint([{k:v for k,v in row.items() if k!='state'} for row in expected['services']]):raise ValueError('维护服务影响来源不符')
        if not finite(impact.get('checked_at')) or not -5<=plan['created_at']-impact['checked_at']<=30:raise ValueError('维护影响采样已过期')
        if not isinstance(plan['nodes'],dict) or set(plan['nodes'])!=set(expected['power_nodes']):raise ValueError('维护电源节点范围不符')
        for node,spec in plan['nodes'].items():
            fields(spec,('node_id','generation','component_version','component_digest','transport_pin','control_sha256','helper_sha256','allowed_uid','expected_boot','expires_at','sampled_at','enabled','actions','reason','status'))
            if spec['node_id']!=node or spec['generation']!=plan['control_generation'] or spec['component_version'] not in ('0.10.3','0.11.0','0.12.0','0.13.0','0.14.0','0.15.0','0.16.0') or spec['enabled'] is not True or spec['status']!='available' or spec['reason']!='ready' or not isinstance(spec['actions'],list) or plan['request']['action'] not in spec['actions'] or not all(isinstance(action,str) and action in ('reboot','poweroff') for action in spec['actions']) or len(set(spec['actions']))!=len(spec['actions']) or not boot(spec['expected_boot']) or type(spec['allowed_uid']) is not int or not 1<=spec['allowed_uid']<=2**31-1:raise ValueError('维护节点原授权或协议未确认')
            if any(not isinstance(spec[key],str) or re.fullmatch(r'[0-9a-f]{64}',spec[key]) is None for key in ('component_digest','transport_pin','control_sha256','helper_sha256')) or not finite(spec['expires_at']) or not finite(spec['sampled_at']) or not -5<=plan['created_at']-spec['sampled_at']<=30:raise ValueError('维护节点原来源或授权时间无效')
        if plan['expires_at']!=min(plan['created_at']+120,min(spec['expires_at']-90 for spec in plan['nodes'].values())):raise ValueError('维护确认窗口不符')
        if version==2:
            preparation=plan['preparation'];validate_context(preparation);roles=preparation['roles']
            if preparation['generation']!=plan['control_generation'] or roles['head']!=plan['coordinator_node'] or preparation['power_nodes']!=impact['power_nodes'] or set(roles.values())!=set(impact['affected_nodes'])|set(impact['guard_nodes']) or impact.get('node_boot_ids')!=preparation['boot_ids'] or not -5<=plan['created_at']-preparation['checked_at']<=30:raise ValueError('维护准备完整范围、启动身份或时间不符')
            for role,node in roles.items():
                spec=preparation['nodes'][node]
                if plan['registry']['nodes'][node]['role']!=('guard' if role=='business' else 'spark') or spec['enabled'] is not True or spec['writer']!=dict(prepared=True,owner='manager',generation=plan['control_generation']) or role!='business' and spec['description']['enabled'] is not True:raise ValueError('维护准备角色或原交接未就绪')
                if node in plan['nodes'] and (any(spec[key]!=plan['nodes'][node][key] for key in ('component_version','component_digest','transport_pin')) or preparation['control_sha256']!=plan['nodes'][node]['control_sha256'] or preparation['boot_ids'][node]!=plan['nodes'][node]['expected_boot']):raise ValueError('维护准备与电源来源不一致')

    def create_preview(self,actor,request,report,coordinator_node,authority):
        text(actor,200)
        if any(report.get(key) is not False for key in ('execution_available','drain_verified','power_confirmed','business_verified')):raise ValueError('只接受尚未执行的维护预检查')
        nodes=json.loads(canonical(report['nodes']))
        if not isinstance(nodes,dict) or not nodes or any(not isinstance(value,dict) or value.get('enabled') is not True or not finite(value.get('expires_at')) for value in nodes.values()):raise ValueError('维护节点电源授权未就绪')
        generations={value.get('generation') for value in nodes.values()}
        if len(generations)!=1:raise ValueError('维护节点控制代次不一致')
        with self.connect(write=True,exclusive=True) as db:
            registry=self.registry(db);self.permission(actor,authority);now=self.clock()
            plan=dict(schema_version=1,preview_id=uuid.uuid4().hex,actor=actor,request=json.loads(canonical(request)),registry=registry,impact=json.loads(canonical(report['impact'])),nodes=nodes,coordinator_node=coordinator_node,control_generation=next(iter(generations)),created_at=now,expires_at=min(now+120,min(value['expires_at']-90 for value in nodes.values())))
            if 'preparation' in report:plan.update(schema_version=2,preparation=json.loads(canonical(report['preparation'])))
            plan['plan_sha256']=fingerprint(plan);self.validate_plan(plan)
            if not finite(self.clock()) or self.clock()>plan['expires_at']:raise ValueError('维护预检查在保存期间过期')
            db.execute('INSERT INTO maintenance_previews VALUES (?,?,?,?,?,NULL)',(plan['preview_id'],actor,canonical(plan),plan['plan_sha256'],plan['expires_at']))
        return plan

    def get_preview(self,actor,preview_id):
        with self.connect() as db:return self.preview(db,actor,preview_id)[1]

    def withdraw_maintenance(self,actor,key,payload,authority):
        check_payload(payload)
        return self.withdraw(actor,key,ACTION,payload,before_write=lambda:self.permission(actor,authority))

    def pending_cancellations(self):
        with self.connect() as db:
            return [(row['id'],json.loads(row['payload'])) for row in db.execute("SELECT t.id,c.payload FROM tasks t JOIN task_checkpoints c ON c.task_id=t.id AND c.name='maintenance-cancel-request' WHERE t.action=? AND t.status NOT IN ('succeeded','cancelled','failed','rolled_back') ORDER BY t.created_at,t.id",(ACTION,))]

    def note(self,task_id,message):
        with self.connect(write=True,exclusive=True) as db:
            task,plan=self.task_plan(db,task_id)
            if task['status'] not in TERMINAL:self._event(db,task_id,task['status'],message)

    def pending_observations(self):
        with self.connect() as db:
            return [row[0] for row in db.execute("SELECT t.id FROM tasks t WHERE t.action=? AND t.status IN ('verifying','needs_attention') AND EXISTS(SELECT 1 FROM task_checkpoints c WHERE c.task_id=t.id AND c.name LIKE 'maintenance-intent:%') ORDER BY t.created_at,t.id",(ACTION,))]

    def record_observation(self,task_id,report,*,source=None):
        with self.connect(write=True,exclusive=True) as db:
            task,plan=self.task_plan(db,task_id);self.holds(db,task_id,plan);saved=self.checkpoints_db(db,task_id)
            if report.get('schema_version')==2:
                if task['status'] not in ('verifying','needs_attention') or not callable(source) or self.registry(db)!=plan['registry']:raise ValueError('原维护启动观察阶段、来源或登记已变化')
                intents={node:saved['maintenance-intent:'+node]['request']['params'] for node in plan['nodes'] if 'maintenance-intent:'+node in saved}
                source(plan);validate_observation(plan,task_id,intents,report,self.clock())
                for node,value in report['nodes'].items():
                    if value is None:continue
                    prior=saved.get('maintenance-node:'+node)
                    if prior is not None and closed(prior) and (not closed(value) or prior['phase']!=value['phase']):raise ValueError('原已关闭电源回执不能被观察回退')
                    db.execute('INSERT INTO task_checkpoints VALUES (?,?,?) ON CONFLICT(task_id,name) DO UPDATE SET payload=excluded.payload',(task_id,'maintenance-node:'+node,canonical(value)))
                if report['power_confirmed'] and 'maintenance-reboot-evidence' not in saved:
                    db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(task_id,'maintenance-reboot-evidence',canonical(dict(observed_at=self.clock(),report=report))))
                    db.execute("UPDATE tasks SET status='needs_attention' WHERE id=?",(task_id,));self._event(db,task_id,'needs_attention','已观察到原节点稳定新启动；服务和业务尚待恢复，保留完整锁')
                db.execute('INSERT INTO task_checkpoints VALUES (?,?,?) ON CONFLICT(task_id,name) DO UPDATE SET payload=excluded.payload',(task_id,'maintenance-observation',canonical(dict(observed_at=self.clock(),report=report))))
                return
            if task['status'] not in ('verifying','needs_attention') or report.get('plan_sha256')!=plan['plan_sha256'] or report.get('scope')!='power_arrangements_only' or any(report.get(key) is not False for key in ('services_restored','power_confirmed','business_verified')):raise ValueError('原维护观察范围或成功边界无效')
            expected={node for node in plan['nodes'] if 'maintenance-intent:'+node in saved}
            if set(report['nodes'])!=expected:raise ValueError('原维护观察节点不完整')
            for node,value in report['nodes'].items():checked_receipt(value,saved['maintenance-intent:'+node]['request']['params'])
            db.execute('INSERT INTO task_checkpoints VALUES (?,?,?) ON CONFLICT(task_id,name) DO UPDATE SET payload=excluded.payload',(task_id,'maintenance-observation',canonical(dict(observed_at=self.clock(),report=report))))

    @staticmethod
    def preview(db,actor,preview_id):
        row=db.execute('SELECT * FROM maintenance_previews WHERE id=?',(preview_id,)).fetchone()
        if row is None or row['actor']!=actor:raise ValueError('维护预览不存在或不属于原身份')
        plan=json.loads(row['plan']);MaintenanceStore.validate_plan(plan)
        if plan['actor']!=actor or plan['preview_id']!=preview_id or plan['plan_sha256']!=row['sha256'] or plan['expires_at']!=row['expires_at']:raise ValueError('维护持久预览关联不符')
        return row,plan

    def live(self,db,plan,actor,authority,*,fresh=False):
        if self.registry(db)!=plan['registry']:raise ValueError('维护登记目录已变化')
        self.permission(actor,authority,generation=plan['control_generation'],write=True)
        now=self.clock()
        if not finite(now) or now<plan['created_at']-5 or fresh and now>plan['expires_at'] or any(now+90>spec['expires_at'] for spec in plan['nodes'].values()):raise ValueError('维护确认或原电源授权窗口已过期')

    def submit_maintenance(self,actor,key,payload,authority):
        text(actor,200);text(key,200);check_payload(payload);encoded=canonical(payload)
        with self.connect(write=True,exclusive=True) as db:
            self.permission(actor,authority);self.reject_recovery_key(db,actor,key)
            prior=db.execute('SELECT * FROM tasks WHERE actor=? AND idem_key=?',(actor,key)).fetchone()
            if prior is not None:
                if prior['action']!=ACTION or prior['payload']!=encoded:raise ValueError('维护幂等键已被其他请求占用')
                task_id=prior['id']
            else:
                if db.execute('SELECT 1 FROM submission_withdrawals WHERE actor=? AND idem_key=?',(actor,key)).fetchone():raise ValueError('原维护提交已撤销')
                preview,plan=self.preview(db,actor,payload['preview_id'])
                if preview['task_id'] is not None or any(plan[k]!=v for k,v in payload.items()):raise ValueError('原维护计划已被使用或提交参数不同')
                self.live(db,plan,actor,authority,fresh=True);task_id=uuid.uuid4().hex
                db.execute('INSERT INTO tasks VALUES (?,?,?,?,?,?,?)',(task_id,actor,key,ACTION,encoded,'queued',self.clock()))
                db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(task_id,'maintenance-plan',canonical(plan)))
                db.execute('UPDATE maintenance_previews SET task_id=? WHERE id=?',(task_id,preview['id']));self._event(db,task_id,'queued','维护原计划已受理；尚未排空或安排电源')
        return self.get(task_id)

    def task_plan(self,db,task_id):
        task=db.execute('SELECT * FROM tasks WHERE id=?',(task_id,)).fetchone();row=db.execute("SELECT payload FROM task_checkpoints WHERE task_id=? AND name='maintenance-plan'",(task_id,)).fetchone()
        if task is None or task['action']!=ACTION or row is None:raise ValueError('原维护任务或计划不存在')
        plan=json.loads(row[0]);self.validate_plan(plan)
        if task['actor']!=plan['actor'] or json.loads(task['payload'])!={key:plan[key] for key in ('preview_id','plan_sha256','control_generation')}:raise ValueError('维护原任务与计划不符')
        return task,plan

    def recovery_parent(self,task_id,actor,authority,*,verify=None,write=False,guard=None):
        """核对原维护和锁；默认只读，内部草案可在同一事务保存。"""
        if guard is not None and (not write or not callable(guard)):raise ValueError('恢复保护必须在写事务中使用')
        with self.connect(write=write,exclusive=write) as db:
            with (guard() if guard is not None else nullcontext(None)) as guard_check:
                self.permission(actor,authority);task,plan=self.task_plan(db,task_id);saved=self.checkpoints_db(db,task_id)
                if 'maintenance-drain-intent' not in saved:raise ValueError('原维护没有需要核对的排空意图')
                required=plan['impact']['required_locks']
                if task['status']=='needs_attention':
                    self.holds(db,task_id,plan);mode='parent'
                elif task['status']=='cancelled':
                    report=saved.get('maintenance-result');fields(report,('schema_version','scope','plan_sha256','nodes','service_recovery_required','services_restored','power_confirmed','business_verified'))
                    if report['schema_version']!=1 or type(report['schema_version']) is not int or report['scope']!='power_arrangements_only' or report['plan_sha256']!=plan['plan_sha256'] or report['service_recovery_required'] is not True or any(report[k] is not False for k in ('services_restored','power_confirmed','business_verified')) or saved.get('maintenance-drain-result',{}).get('changes_confirmed') is not True:raise ValueError('原取消结果未确认需要恢复')
                    intents={node:saved['maintenance-intent:'+node]['request']['params'] for node in plan['nodes'] if 'maintenance-intent:'+node in saved}
                    if not isinstance(report['nodes'],dict) or set(report['nodes'])!=set(intents):raise ValueError('原取消节点范围不符')
                    for node,value in report['nodes'].items():
                        checked_receipt(value,intents[node])
                        if not closed(value):raise ValueError('原电源安排未确认关闭')
                    mode='reacquire'
                else:raise ValueError('原维护任务不在可核对恢复的状态')
                conflicts={resource:row['task_id'] for resource in required if (row:=db.execute('SELECT task_id FROM resource_locks WHERE resource=?',(resource,)).fetchone()) is not None and row['task_id']!=task_id}
                self.permission(actor,authority)
                if verify is not None:
                    if guard is None:verify(db)
                    else:verify(db,guard_check)
                result=dict(task_id=task_id,plan=plan,lock_mode=mode,required_locks=required,lock_conflicts=conflicts)
                if guard is not None:
                    if guard_check is not None:guard_check()
                    db.commit()
                return result
    def recovery_modes(self,task_id,actor,authority):
        """列出已批准且仍有效的当前模式；只说明范围，不授权恢复。"""
        from core.modes import ModeRecoveryApprovals
        candidates=[]
        def collect(db):
            task,plan=self.task_plan(db,task_id)
            if self.registry(db)!=plan['registry']:raise ValueError('原维护登记目录已变化')
            if ModeRecoveryApprovals.schema(db):
                affected={item['id'] for item in plan['impact']['services']};nodes=set(plan['impact']['affected_nodes'])
                modes=db.execute('SELECT r.payload FROM modes m JOIN mode_revisions r ON r.mode_id=m.id AND r.revision=m.latest WHERE m.archived=0 ORDER BY m.id').fetchall()
                for row in modes:
                    mode=json.loads(row['payload'])
                    records=db.execute("SELECT id FROM mode_recovery_approvals WHERE mode_id=? AND revision=? AND status='approved'",(mode['id'],mode['revision'])).fetchall()
                    if not records:continue
                    if mode.get('catalog_revision')!=plan['registry']['revision']:continue
                    approval=ModeRecoveryApprovals.active_db(db,mode['id'],mode['revision'])
                    desired=set(mode['desired'])
                    candidates.append(dict(mode=mode,approval=approval,affected_services_not_specified=sorted(affected-desired),additional_services=sorted(desired-affected),additional_nodes=sorted(set(mode['scope'])-nodes)))
            self.permission(actor,authority)
        context=self.recovery_parent(task_id,actor,authority,verify=collect)
        return dict(schema_version=1,parent_task_id=task_id,original_plan_sha256=context['plan']['plan_sha256'],lock_mode=context['lock_mode'],modes=candidates,execution_available=False,services_restored=False,business_verified=False)

    def create_recovery_draft(self,task_id,actor,choice,preflight,authority,source,*,guard,key):
        """只保存原维护恢复选择和当时证据；不能作为执行授权。"""
        from core.modes import ModeRecoveryApprovals
        text(actor,200);text(key,200)
        if not isinstance(choice,dict) or choice.get('policy') not in ('manual','approved_mode') or not callable(source):raise ValueError('恢复方式或来源无效')
        choice=json.loads(canonical(choice));preflight=json.loads(canonical(preflight))
        fields(choice,('policy',) if choice['policy']=='manual' else ('policy','mode_id','revision','approval_id','mode_sha256'))
        if choice['policy']=='approved_mode' and (not identifier(choice['mode_id']) or type(choice['revision']) is not int or choice['revision']<1 or not isinstance(choice['approval_id'],str) or re.fullmatch(r'[0-9a-f]{32}',choice['approval_id']) is None or not isinstance(choice['mode_sha256'],str) or re.fullmatch(r'[0-9a-f]{64}',choice['mode_sha256']) is None):raise ValueError('恢复模式确认无效')
        fields(preflight,('schema_version','scope','parent_task_id','original_plan_sha256','lock_mode','lock_conflicts','current_impact','execution_available','reason','services_restored','business_verified','power_interlocks'))
        if preflight['schema_version']!=2 or type(preflight['schema_version']) is not int or preflight['scope']!='maintenance_recovery_preflight' or preflight['parent_task_id']!=task_id or preflight['execution_available'] is not False or preflight['reason']!='recovery_protocol_unavailable' or preflight['services_restored'] is not False or preflight['business_verified'] is not False:raise ValueError('原恢复预检查范围无效')
        saved=[]
        def persist(db,guard_check):
            def check_source(plan,checked):
                if guard_check is not None:guard_check()
                source(plan,checked)
                if guard_check is not None:guard_check()
            prior=self._find_recovery_draft_db(db,task_id,key,actor)
            if prior is not None:
                if canonical(prior['choice'])!=canonical(choice):raise ValueError('恢复草案编号已绑定不同选择')
                self.permission(actor,authority);saved.append(prior);return
            task,plan=self.task_plan(db,task_id);impact=preflight['current_impact']
            if not isinstance(impact,dict) or self.registry(db)!=plan['registry'] or preflight['original_plan_sha256']!=plan['plan_sha256'] or any(impact.get(k)!=plan['impact'][k] for k in ('registry_sha256','connection_sha256','power_nodes','affected_nodes','guard_nodes','required_locks')):raise ValueError('原维护登记、来源或影响已变化')
            lock_mode='parent' if task['status']=='needs_attention' else 'reacquire' if task['status']=='cancelled' else None
            required=plan['impact']['required_locks'];conflicts={r:row['task_id'] for r in required if (row:=db.execute('SELECT task_id FROM resource_locks WHERE resource=?',(r,)).fetchone()) is not None and row['task_id']!=task_id}
            if preflight['lock_mode']!=lock_mode or preflight['lock_conflicts']!=conflicts:raise ValueError('原维护状态或锁持有人已变化')
            mode=None;approval=None
            if choice['policy']=='approved_mode':
                approval=ModeRecoveryApprovals.active_db(db,choice['mode_id'],choice['revision'])
                if approval['approval_id']!=choice['approval_id'] or approval['mode_sha256']!=choice['mode_sha256']:raise ValueError('原模式批准已变化')
                mode,mode_sha,catalog=ModeRecoveryApprovals.current(db,choice['mode_id'],choice['revision'])
                if mode_sha!=choice['mode_sha256'] or catalog!=plan['registry']['revision']:raise ValueError('原模式或目录已变化')
            now=time.time();times=[impact.get('checked_at')]
            if preflight['power_interlocks'] is not None:times.append(preflight['power_interlocks'].get('checked_at'))
            observations=impact.get('node_observations')
            if not isinstance(observations,dict):raise ValueError('恢复节点观察无效')
            times.extend(value.get('sampled_at') for value in observations.values() if isinstance(value,dict) and value.get('status')=='fresh')
            if not finite(now) or any(not finite(stamp) or not -5<=now-stamp<=30 for stamp in times):raise ValueError('恢复预检查采样已过期')
            draft=dict(schema_version=1,draft_id=fingerprint(dict(actor=actor,key=key))[:32],parent_task_id=task_id,original_plan_sha256=plan['plan_sha256'],actor=actor,request_key=key,choice=choice,mode=mode,approval=approval,preflight=preflight,created_at=now,expires_at=min(now+30,*(stamp+30 for stamp in times)),complete=False,execution_available=False,services_restored=False,business_verified=False)
            draft['draft_sha256']=fingerprint(draft)
            self.permission(actor,authority);check_source(plan,preflight);self.permission(actor,authority);check_source(plan,preflight);self.permission(actor,authority)
            current=time.time()
            if not finite(current) or not now-5<=current<=draft['expires_at']:raise ValueError('恢复草案采样在保存前过期')
            encoded=canonical(draft);size=len(encoded.encode('utf-8'))
            existing=db.execute("SELECT count(*),COALESCE(sum(length(CAST(payload AS BLOB))),0) FROM task_checkpoints WHERE task_id=? AND substr(name,1,27)='maintenance-recovery-draft:' AND name NOT LIKE 'maintenance-recovery-draft:fence:%'",(task_id,)).fetchone()
            if existing[0]>=MAX_RECOVERY_DRAFT_COUNT or size>MAX_RECOVERY_DRAFT_BYTES or existing[1]+size>MAX_RECOVERY_DRAFT_BYTES:raise ValueError('原任务恢复草案已达保存上限')
            db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(task_id,'maintenance-recovery-draft:'+draft['draft_id'],encoded));saved.append(draft)
        self.recovery_parent(task_id,actor,authority,verify=persist,write=True,guard=guard)
        return saved[0]

    @staticmethod
    def _history_permission(actor,authority):
        value=authority(actor)
        if not isinstance(value,dict) or value.get('role')!='admin' or type(value.get('read_only')) is not bool:raise ValueError('恢复草案需要当前管理员')

    def _find_recovery_draft_db(self,db,task_id,key,actor):
        text(key,200);text(actor,200);draft_id=fingerprint(dict(actor=actor,key=key))[:32]
        if self._recovery_fence_db(db,task_id,key,actor):raise ValueError('原恢复草案请求已封存')
        rows=db.execute('SELECT task_id,payload FROM task_checkpoints WHERE name=?',('maintenance-recovery-draft:'+draft_id,)).fetchall()
        if not rows:return None
        if len(rows)!=1 or rows[0]['task_id']!=task_id:raise ValueError('恢复草案编号已绑定其他原任务')
        draft=json.loads(rows[0]['payload']);task,plan=self.task_plan(db,task_id)
        if draft.get('draft_id')!=draft_id or draft.get('parent_task_id')!=task_id or draft.get('actor')!=actor or draft.get('request_key')!=key or draft.get('original_plan_sha256')!=plan['plan_sha256'] or draft.get('complete') is not False or any(draft.get(k) is not False for k in ('execution_available','services_restored','business_verified')) or draft.get('draft_sha256')!=fingerprint({k:v for k,v in draft.items() if k!='draft_sha256'}):raise ValueError('恢复草案编号或原记录不一致')
        return draft

    def _recovery_fence_db(self,db,task_id,key,actor):
        marker=fingerprint(dict(actor=actor,key=key))[:32]
        rows=db.execute('SELECT task_id,payload FROM task_checkpoints WHERE name=?',('maintenance-recovery-draft:fence:'+marker,)).fetchall()
        if not rows:return False
        expected=dict(schema_version=1,parent_task_id=task_id,actor=actor,request_key=key,withdrawn=True)
        if len(rows)!=1 or rows[0]['task_id']!=task_id or canonical(json.loads(rows[0]['payload']))!=canonical(expected):raise ValueError('恢复草案封存编号不一致')
        return True

    def withdraw_recovery_draft(self,task_id,key,actor,authority,*,guard):
        text(key,200);text(actor,200)
        if not callable(guard):raise ValueError('恢复草案缺少受控来源保护')
        with self.connect(write=True,exclusive=True) as db:
            with guard() as guard_check:
                self.permission(actor,authority);self.task_plan(db,task_id)
                if self._recovery_fence_db(db,task_id,key,actor):result=dict(task_id=task_id,key=key,actor=actor,withdrawn=True,draft=None)
                else:
                    draft=self._find_recovery_draft_db(db,task_id,key,actor)
                    if draft is not None:result=dict(task_id=task_id,key=key,actor=actor,withdrawn=False,draft=draft)
                    else:
                        require_daemon_lock(self.path.parent,getattr(self,'daemon_lock',None));require_recovery_fence_format(db)
                        count=db.execute("SELECT count(*) FROM task_checkpoints WHERE task_id=? AND name LIKE 'maintenance-recovery-draft:fence:%'",(task_id,)).fetchone()[0]
                        if count>=MAX_RECOVERY_FENCE_COUNT:raise ValueError('原任务恢复草案封存记录已达上限')
                        marker=fingerprint(dict(actor=actor,key=key))[:32]
                        payload=dict(schema_version=1,parent_task_id=task_id,actor=actor,request_key=key,withdrawn=True)
                        db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(task_id,'maintenance-recovery-draft:fence:'+marker,canonical(payload)))
                        result=dict(task_id=task_id,key=key,actor=actor,withdrawn=True,draft=None)
                self.permission(actor,authority)
                if guard_check is not None:guard_check()
                db.commit()
                return result

    def find_recovery_draft(self,task_id,key,actor,authority):
        with self.connect() as db:
            self._history_permission(actor,authority);self.task_plan(db,task_id)
            draft=self._find_recovery_draft_db(db,task_id,key,actor)
            self._history_permission(actor,authority);return dict(draft=draft)

    def get_recovery_draft(self,task_id,draft_id,actor,authority):
        if not isinstance(draft_id,str) or re.fullmatch(r'[0-9a-f]{32}',draft_id) is None:raise ValueError('恢复草案编号无效')
        def permission():self._history_permission(actor,authority)
        with self.connect() as db:
            permission();task,plan=self.task_plan(db,task_id)
            row=db.execute('SELECT payload FROM task_checkpoints WHERE task_id=? AND name=?',(task_id,'maintenance-recovery-draft:'+draft_id)).fetchone()
            if row is None:raise ValueError('恢复草案不存在')
            draft=json.loads(row['payload'])
            if draft.get('draft_id')!=draft_id or draft.get('parent_task_id')!=task_id or draft.get('actor')!=actor or draft.get('original_plan_sha256')!=plan['plan_sha256'] or draft.get('complete') is not False or any(draft.get(k) is not False for k in ('execution_available','services_restored','business_verified')) or draft.get('draft_sha256')!=fingerprint({k:v for k,v in draft.items() if k!='draft_sha256'}):raise ValueError('恢复草案记录不一致或身份不符')
            permission();return draft

    def recovery_drafts(self,task_id,actor,authority):
        """按原身份返回有界历史摘要，不返回预检查快照。"""
        with self.connect() as db:
            self._history_permission(actor,authority);_,plan=self.task_plan(db,task_id)
            rows=db.execute("SELECT name,payload FROM task_checkpoints WHERE task_id=? AND substr(name,1,27)='maintenance-recovery-draft:' AND substr(name,28,6)!='fence:' ORDER BY name",(task_id,)).fetchall()
            if len(rows)>MAX_RECOVERY_DRAFT_COUNT:raise ValueError('原任务恢复草案超出历史读取上限')
            result=[]
            for row in rows:
                draft=json.loads(row['payload'])
                if not isinstance(draft,dict):raise ValueError('恢复草案历史记录无效')
                if draft.get('actor')!=actor:continue
                draft_id=row['name'][27:]
                if re.fullmatch(r'[0-9a-f]{32}',draft_id) is None or draft.get('draft_id')!=draft_id or draft.get('parent_task_id')!=task_id or draft.get('original_plan_sha256')!=plan['plan_sha256'] or draft.get('complete') is not False or any(draft.get(k) is not False for k in ('execution_available','services_restored','business_verified')) or draft.get('draft_sha256')!=fingerprint({k:v for k,v in draft.items() if k!='draft_sha256'}):raise ValueError('原恢复草案历史不一致')
                key=draft.get('request_key')
                if key is not None and self._find_recovery_draft_db(db,task_id,key,actor)!=draft:raise ValueError('原恢复草案编号不一致')
                choice=draft.get('choice');mode=draft.get('mode')
                if not isinstance(choice,dict) or choice.get('policy') not in ('manual','approved_mode') or not finite(draft.get('created_at')) or not finite(draft.get('expires_at')):raise ValueError('原恢复草案摘要字段无效')
                if choice['policy']=='manual':
                    if mode is not None:raise ValueError('人工草案不能含模式')
                    mode_name=None
                else:
                    if not isinstance(mode,dict) or not isinstance(mode.get('name'),str) or not 1<=len(mode['name'])<=80:raise ValueError('原恢复模式名称无效')
                    mode_name=mode['name']
                result.append(dict(draft_id=draft_id,request_key=key,policy=choice['policy'],created_at=draft['created_at'],expires_at=draft['expires_at'],mode_name=mode_name))
            self._history_permission(actor,authority)
            return dict(parent_task_id=task_id,original_plan_sha256=plan['plan_sha256'],drafts=sorted(result,key=lambda value:(-value['created_at'],value['draft_id'])))

    def create_completion_preview(self,task_id,node,actor,report,authority,source,*,daemon_lock=None,guard=None):
        """保存只读核对的收尾候选；此记录不允许发命令或释放维护锁。"""
        text(actor,200)
        if not callable(source) or guard is not None and not callable(guard):raise ValueError('收尾候选需要认证来源核对')
        require_daemon_lock(self.path.parent,daemon_lock)
        with self.connect(write=True,exclusive=True) as db, (guard() if guard is not None else nullcontext()) as guard_check:
            if guard_check is not None:
                if not callable(guard_check):raise ValueError('收尾来源保护检查无效')
                guard_check()
            self.permission(actor,authority);task,plan=self.task_plan(db,task_id);self.holds(db,task_id,plan);saved=self.checkpoints_db(db,task_id)
            if task['status']!='needs_attention' or node not in plan['nodes'] or self.registry(db)!=plan['registry']:raise ValueError('原维护状态、节点或登记目录不符')
            intents={name:saved['maintenance-intent:'+name]['request']['params'] for name in plan['nodes'] if 'maintenance-intent:'+name in saved}
            if node not in intents:raise ValueError('原电源意图不存在')
            now=self.clock();validate_observation(plan,task_id,intents,report,now);pair=report['samples'][node];original=intents[node]
            if any(item['receipt'] is None or item['receipt']['phase'] not in ('firing','sent') or item['receipt']['current_boot']==original['expected_boot'] or item['received_at']<item['receipt']['not_before']-5 for item in pair) or pair[0]['receipt']['current_boot']!=pair[1]['receipt']['current_boot']:raise ValueError('原电源发送阶段和稳定新启动未确认')
            observed=json.loads(canonical(source(plan,node)));fields(observed,('control_sha256','transport_pin','current_boot'))
            if not isinstance(observed['control_sha256'],str) or re.fullmatch(r'[0-9a-f]{64}',observed['control_sha256']) is None or observed['transport_pin']!=plan['nodes'][node]['transport_pin'] or observed['current_boot']!=pair[-1]['receipt']['current_boot']:raise ValueError('收尾当前控制来源、连接或启动身份不符')
            value=dict(schema_version=1,preview_id=uuid.uuid4().hex,actor=actor,parent_task_id=task_id,node_id=node,original_action_id=original['action_id'],original_plan_sha256=plan['plan_sha256'],recovery_boot=observed['current_boot'],control_sha256=observed['control_sha256'],transport_pin=observed['transport_pin'],observation=report,created_at=now,expires_at=min(now+120,min(item['received_at']+30 for pair in report['samples'].values() for item in pair)),execution_available=False)
            value['plan_sha256']=fingerprint(value);require_daemon_lock(self.path.parent,daemon_lock);require_maintenance_format(db)
            self.permission(actor,authority)
            if source(plan,node)!=observed:raise ValueError('收尾当前来源在核对期间已变化')
            self.permission(actor,authority)
            current=self.clock();validate_observation(plan,task_id,intents,report,current)
            if current>value['expires_at']:raise ValueError('收尾候选采样已过期')
            require_daemon_lock(self.path.parent,daemon_lock)
            db.execute('INSERT INTO maintenance_completion_previews VALUES (?,?,?,?,?,?)',(value['preview_id'],actor,task_id,canonical(value),value['plan_sha256'],value['expires_at']))
            if guard_check is not None:guard_check()
            require_daemon_lock(self.path.parent,daemon_lock);db.commit()
        return value

    def get_completion_preview(self,actor,preview_id):
        with self.connect() as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='maintenance_completion_previews'").fetchone() is None:raise ValueError('原收尾候选不存在')
            row=db.execute('SELECT * FROM maintenance_completion_previews WHERE id=? AND actor=?',(preview_id,actor)).fetchone()
            if row is None:raise ValueError('原收尾候选不存在或不属于当前身份')
            plan=json.loads(row['plan'])
            if plan.get('preview_id')!=preview_id or plan.get('actor')!=actor or plan.get('parent_task_id')!=row['parent_task_id'] or plan.get('expires_at')!=row['expires_at'] or plan.get('execution_available') is not False or plan.get('plan_sha256')!=row['sha256'] or fingerprint({key:value for key,value in plan.items() if key!='plan_sha256'})!=row['sha256']:raise ValueError('原收尾候选记录不一致')
            return plan

    def find_completion_intent(self,task_id,key,actor,authority):
        """读取原身份的持久收尾摘要，不访问节点或改变任务。"""
        text(actor,200);text(key,200)
        with self.connect() as db:
            self._history_permission(actor,authority);_,plan=self.task_plan(db,task_id)
            table=db.execute("SELECT type FROM sqlite_master WHERE lower(name)='maintenance_completion_intents'").fetchone()
            if table is None:
                self._history_permission(actor,authority);return dict(intent=None)
            if table['type']!='table':raise ValueError('原收尾意图格式无效')
            row=db.execute('SELECT * FROM maintenance_completion_intents WHERE actor=? AND request_key=?',(actor,key)).fetchone()
            archived=False
            if row is None:
                has_archive=has_completion_archive(db)
                saved_archive=has_archive and db.execute('SELECT * FROM maintenance_completion_archives WHERE actor=? AND request_key=?',(actor,key)).fetchone()
                if not saved_archive:
                    self._history_permission(actor,authority);return dict(intent=None)
                row=checked_archive(saved_archive);archived=True
            if row['parent_task_id']!=task_id or row['status'] not in ('accepted','sending') or not isinstance(row['id'],str) or re.fullmatch(r'[0-9a-f]{32}',row['id']) is None or not finite(row['created_at']):raise ValueError('原收尾意图身份或状态无效')
            preview_row=db.execute('SELECT * FROM maintenance_completion_previews WHERE id=? AND actor=?',(row['preview_id'],actor)).fetchone()
            if preview_row is None:raise ValueError('原收尾候选不存在')
            preview=json.loads(preview_row['plan']);payload=json.loads(row['payload']);request=json.loads(row['request']);node=row['node_id']
            if preview_row['parent_task_id']!=task_id or payload!=dict(preview_id=row['preview_id'],plan_sha256=preview_row['sha256']) or preview.get('plan_sha256')!=preview_row['sha256'] or fingerprint({k:v for k,v in preview.items() if k!='plan_sha256'})!=preview_row['sha256'] or preview.get('actor')!=actor or preview.get('preview_id')!=row['preview_id'] or preview.get('parent_task_id')!=task_id or preview.get('node_id')!=node or preview.get('original_plan_sha256')!=plan['plan_sha256'] or preview.get('expires_at')!=preview_row['expires_at'] or preview.get('execution_available') is not False:raise ValueError('原收尾候选或意图已变化')
            saved=self.checkpoints_db(db,task_id);intent=saved.get('maintenance-intent:'+node)
            if node not in plan['nodes'] or not isinstance(intent,dict) or preview.get('transport_pin')!=plan['nodes'][node]['transport_pin']:raise ValueError('原电源意图、节点或连接身份不存在')
            original=intent['request']['params'];params={k:original[k] for k in ('node_id','generation','task_id','action_id')};params.update(recovery_id=row['id'],recovery_boot=preview['recovery_boot'])
            if type(request.get('version')) is not int or request!=dict(version=1,id=row['id'],method='power.complete',params=params) or original['task_id']!=task_id or original['node_id']!=node or original['generation']!=plan['control_generation'] or original['action_id']!=preview['original_action_id'] or not boot(preview['recovery_boot']) or preview['recovery_boot']==original['expected_boot']:raise ValueError('原收尾请求关联不符')
            marker=saved.get('maintenance-completion:'+node);state=row['status']
            if marker is not None:
                if not archived:
                    if state!='sending':raise ValueError('未发送的原收尾存在回执')
                    checked_completion(marker,original,params);state='confirmed'
            if archived:state='replaced'
            result=dict(request_id=row['id'],request_key=key,parent_task_id=task_id,node_id=node,preview_id=row['preview_id'],plan_sha256=preview_row['sha256'],created_at=row['created_at'],state=state,services_restored=False,business_verified=False)
            self._history_permission(actor,authority);return dict(intent=result)

    def pending_completion_intents(self,limit=100):
        """列出未过期且尚未领取的原收尾意图，供单实例后台处理。"""
        if type(limit) is not int or not 1<=limit<=100:raise ValueError('收尾后台批次无效')
        now=self.clock()
        if not finite(now):raise ValueError('收尾后台时钟无效')
        with self.connect() as db:
            table=db.execute("SELECT type FROM sqlite_master WHERE lower(name)='maintenance_completion_intents'").fetchone()
            if table is None:return []
            if table['type']!='table':raise ValueError('原收尾意图格式无效')
            rows=db.execute("SELECT i.id,i.actor,i.request_key,i.parent_task_id FROM maintenance_completion_intents i JOIN maintenance_completion_previews p ON p.id=i.preview_id AND p.actor=i.actor WHERE i.status='accepted' AND p.expires_at>=? AND i.created_at<=? ORDER BY i.created_at,i.id LIMIT ?",(now,now+5,limit)).fetchall()
            return [dict(row) for row in rows]

    def withdraw_completion_intent(self,task_id,key,preview_id,plan_sha256,actor,authority,*,daemon_lock=None,guard=None):
        """未受理时持久封存原编号；已受理时只返回原请求。"""
        text(actor,200);text(key,200)
        if not callable(guard):raise ValueError('原收尾撤回来源保护不可用')
        require_daemon_lock(self.path.parent,daemon_lock)
        payload=dict(task_id=task_id,preview_id=preview_id,plan_sha256=plan_sha256);encoded=canonical(payload);withdrawn=False
        with self.connect(write=True,exclusive=True) as db, guard() as check:
            if check is not None:
                if not callable(check):raise ValueError('原收尾撤回来源保护无效')
                check()
            self.permission(actor,authority);ingress_schema_version(db);_,plan=self.task_plan(db,task_id)
            candidate=db.execute('SELECT * FROM maintenance_completion_previews WHERE id=? AND actor=?',(preview_id,actor)).fetchone()
            if candidate is None:raise ValueError('原收尾候选不存在或身份不符')
            preview=json.loads(candidate['plan'])
            if candidate['parent_task_id']!=task_id or candidate['sha256']!=plan_sha256 or type(preview.get('schema_version')) is not int or preview['schema_version']!=1 or preview.get('preview_id')!=preview_id or preview.get('actor')!=actor or preview.get('parent_task_id')!=task_id or preview.get('node_id') not in plan['nodes'] or preview.get('original_plan_sha256')!=plan['plan_sha256'] or preview.get('execution_available') is not False or preview.get('expires_at')!=candidate['expires_at'] or preview.get('plan_sha256')!=plan_sha256 or fingerprint({k:v for k,v in preview.items() if k!='plan_sha256'})!=plan_sha256:raise ValueError('原收尾撤回范围或摘要不符')
            table=db.execute("SELECT type FROM sqlite_master WHERE lower(name)='maintenance_completion_intents'").fetchone()
            if table is not None and table['type']!='table':raise ValueError('原收尾意图表无效')
            prior=table and db.execute('SELECT * FROM maintenance_completion_intents WHERE actor=? AND request_key=?',(actor,key)).fetchone()
            archived=has_completion_archive(db) and db.execute('SELECT * FROM maintenance_completion_archives WHERE actor=? AND request_key=?',(actor,key)).fetchone()
            if prior is not None or archived:
                existing=dict(prior) if prior is not None else checked_archive(archived)
                if existing['parent_task_id']!=task_id or existing['preview_id']!=preview_id or json.loads(existing['payload'])!=dict(preview_id=preview_id,plan_sha256=plan_sha256):raise ValueError('原收尾编号已绑定不同请求')
            else:
                if db.execute('SELECT 1 FROM tasks WHERE actor=? AND idem_key=?',(actor,key)).fetchone():raise ValueError('收尾编号已被其他任务使用')
                for name in ('runtime_recovery_requests','model_recovery_requests'):
                    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(name,)).fetchone() and db.execute('SELECT 1 FROM '+name+' WHERE actor=? AND request_key=?',(actor,key)).fetchone():raise ValueError('收尾编号已被其他恢复使用')
                previous=db.execute('SELECT action,payload FROM submission_withdrawals WHERE actor=? AND idem_key=?',(actor,key)).fetchone()
                if previous is not None:
                    if previous['action']!='maintenance_completion' or previous['payload']!=encoded:raise ValueError('撤回编号已绑定不同请求')
                else:
                    now=self.clock()
                    if not finite(now):raise ValueError('原收尾撤回时钟无效')
                    db.execute('INSERT INTO submission_withdrawals VALUES (?,?,?,?,?)',(actor,key,'maintenance_completion',encoded,now))
                withdrawn=True
            self.permission(actor,authority)
            if check is not None:check()
            require_daemon_lock(self.path.parent,daemon_lock);db.commit()
        result=dict(withdrawn=withdrawn,task_id=task_id,key=key,preview_id=preview_id,plan_sha256=plan_sha256,actor=actor,intent=None)
        if not withdrawn:result['intent']=self.find_completion_intent(task_id,key,actor,authority)['intent']
        return result

    def record_completion_intent(self,actor,key,preview_id,plan_sha256,authority,source,*,daemon_lock=None,guard=None,replace_id=None):
        """原确认先持久化唯一收尾意图；不发送节点命令或释放锁。"""
        text(actor,200);text(key,200)
        if not isinstance(preview_id,str) or re.fullmatch(r'[0-9a-f]{32}',preview_id) is None or not isinstance(plan_sha256,str) or re.fullmatch(r'[0-9a-f]{64}',plan_sha256) is None or not callable(source) or not callable(guard):raise ValueError('收尾确认身份、来源或受控保护无效')
        require_daemon_lock(self.path.parent,daemon_lock);payload=dict(preview_id=preview_id,plan_sha256=plan_sha256);encoded=canonical(payload)
        with self.connect(write=True,exclusive=True) as db, guard() as guard_check:
            if guard_check is not None:
                if not callable(guard_check):raise ValueError('收尾来源保护检查无效')
                guard_check()
            self.permission(actor,authority)
            has_intents=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='maintenance_completion_intents'").fetchone()
            if has_completion_archive(db) and db.execute('SELECT 1 FROM maintenance_completion_archives WHERE actor=? AND request_key=?',(actor,key)).fetchone():raise ValueError('原收尾请求已封存，不能重用')
            if has_intents:
                prior=db.execute('SELECT * FROM maintenance_completion_intents WHERE actor=? AND request_key=?',(actor,key)).fetchone()
                if prior is not None:
                    if prior['payload']!=encoded:raise ValueError('原收尾编号已绑定不同确认')
                    if replace_id is not None:
                        has_archive=has_completion_archive(db)
                        archive=has_archive and db.execute('SELECT * FROM maintenance_completion_archives WHERE id=? AND actor=? AND replacement_id=?',(replace_id,actor,prior['id'])).fetchone()
                        if not archive:raise ValueError('原收尾替换关联已变化')
                        checked_archive(archive)
                        if archive['parent_task_id']!=prior['parent_task_id'] or archive['node_id']!=prior['node_id']:raise ValueError('原收尾替换范围已变化')
                    self.permission(actor,authority)
                    if guard_check is not None:guard_check()
                    result=dict(prior);result['payload']=json.loads(result['payload']);result['request']=json.loads(result['request']);return result
            if db.execute('SELECT 1 FROM tasks WHERE actor=? AND idem_key=?',(actor,key)).fetchone() or db.execute('SELECT 1 FROM submission_withdrawals WHERE actor=? AND idem_key=?',(actor,key)).fetchone():raise ValueError('收尾编号已被其他请求使用')
            for table in ('runtime_recovery_requests','model_recovery_requests'):
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(table,)).fetchone() and db.execute('SELECT 1 FROM '+table+' WHERE actor=? AND request_key=?',(actor,key)).fetchone():raise ValueError('收尾编号已被其他恢复使用')
            row=db.execute('SELECT * FROM maintenance_completion_previews WHERE id=? AND actor=?',(preview_id,actor)).fetchone()
            if row is None:raise ValueError('原收尾确认不存在或不属于当前身份')
            preview=json.loads(row['plan']);fields(preview,('schema_version','preview_id','actor','parent_task_id','node_id','original_action_id','original_plan_sha256','recovery_boot','control_sha256','transport_pin','observation','created_at','expires_at','execution_available','plan_sha256'))
            if type(preview['schema_version']) is not int or preview['schema_version']!=1 or preview['preview_id']!=preview_id or preview['actor']!=actor or preview['parent_task_id']!=row['parent_task_id'] or preview['expires_at']!=row['expires_at'] or preview['execution_available'] is not False or preview['plan_sha256']!=plan_sha256 or row['sha256']!=plan_sha256 or fingerprint({k:v for k,v in preview.items() if k!='plan_sha256'})!=plan_sha256:raise ValueError('原收尾确认已变化')
            task,plan=self.task_plan(db,preview['parent_task_id']);self.holds(db,task['id'],plan);saved=self.checkpoints_db(db,task['id']);node=preview['node_id']
            if task['status']!='needs_attention' or self.cancelled_db(db,task['id']) or node not in plan['nodes'] or self.registry(db)!=plan['registry'] or preview['original_plan_sha256']!=plan['plan_sha256']:raise ValueError('原维护任务、取消状态、目录或节点已变化')
            intents={name:saved['maintenance-intent:'+name]['request']['params'] for name in plan['nodes'] if 'maintenance-intent:'+name in saved}
            if node not in intents or intents[node]['action_id']!=preview['original_action_id']:raise ValueError('原电源意图已变化')
            previous=has_intents and db.execute('SELECT * FROM maintenance_completion_intents WHERE parent_task_id=? AND node_id=?',(task['id'],node)).fetchone()
            if previous is not None:
                if replace_id!=previous['id'] or previous['actor']!=actor or previous['status']!='accepted' or not isinstance(previous['id'],str) or re.fullmatch(r'[0-9a-f]{32}',previous['id']) is None or not finite(previous['created_at']) or saved.get('maintenance-completion:'+node) is not None:raise ValueError('原电源意图已有不可替换的收尾请求')
                old_preview=db.execute('SELECT * FROM maintenance_completion_previews WHERE id=? AND actor=?',(previous['preview_id'],actor)).fetchone()
                if old_preview is None or not finite(old_preview['expires_at']) or not finite(self.clock()) or self.clock()<=old_preview['expires_at']:raise ValueError('原收尾尚未过期或候选缺失')
                old_plan=json.loads(old_preview['plan']);old_payload=json.loads(previous['payload']);old_request=json.loads(previous['request']);old_original=intents[node]
                expected_params={k:old_original[k] for k in ('node_id','generation','task_id','action_id')};expected_params.update(recovery_id=previous['id'],recovery_boot=old_plan.get('recovery_boot'))
                if old_preview['parent_task_id']!=task['id'] or old_plan.get('actor')!=actor or old_plan.get('preview_id')!=previous['preview_id'] or old_plan.get('parent_task_id')!=task['id'] or old_plan.get('node_id')!=node or old_plan.get('original_plan_sha256')!=plan['plan_sha256'] or old_plan.get('original_action_id')!=old_original['action_id'] or old_plan.get('transport_pin')!=plan['nodes'][node]['transport_pin'] or old_plan.get('execution_available') is not False or not boot(old_plan.get('recovery_boot')) or old_plan['recovery_boot']==old_original['expected_boot'] or old_plan.get('expires_at')!=old_preview['expires_at'] or old_plan.get('plan_sha256')!=old_preview['sha256'] or fingerprint({k:v for k,v in old_plan.items() if k!='plan_sha256'})!=old_preview['sha256'] or old_payload!=dict(preview_id=previous['preview_id'],plan_sha256=old_preview['sha256']) or type(old_request.get('version')) is not int or old_request!=dict(version=1,id=previous['id'],method='power.complete',params=expected_params):raise ValueError('被替换的原收尾记录已变化')
            elif replace_id is not None:raise ValueError('被替换的原收尾请求不存在')
            def admit():
                value=authority(actor)
                if not isinstance(value,dict) or value.get('role')!='admin' or value.get('read_only') is not False or value.get('completion_recovery_enabled') is not True or value.get('execution_ready') is not True or value.get('generation')!=plan['control_generation'] or value.get('control_sha256')!=preview['control_sha256'] or value.get('transport_pin')!=preview['transport_pin']:raise ValueError('收尾独立授权、后台或控制来源未就绪')
            def verify_source():
                actual=source(plan,node);fields(actual,('control_sha256','transport_pin','current_boot'))
                if actual!=dict(control_sha256=preview['control_sha256'],transport_pin=preview['transport_pin'],current_boot=preview['recovery_boot']):raise ValueError('收尾确认的当前来源已变化')
            now=self.clock();validate_observation(plan,task['id'],intents,preview['observation'],now)
            if not finite(now) or not preview['created_at']-5<=now<=preview['expires_at']:raise ValueError('收尾确认已过期')
            require_daemon_lock(self.path.parent,daemon_lock);require_completion_intent_format(db);admit();verify_source();admit();now=self.clock();validate_observation(plan,task['id'],intents,preview['observation'],now)
            if not finite(now) or not preview['created_at']-5<=now<=preview['expires_at']:raise ValueError('收尾确认已过期或时钟回退')
            require_daemon_lock(self.path.parent,daemon_lock);recovery_id=uuid.uuid4().hex;original=intents[node]
            if previous is not None:
                if not finite(self.clock()) or self.clock()<=old_preview['expires_at']:raise ValueError('原收尾过期状态已变化')
                require_completion_archive_format(db);archive=canonical(dict(previous))
                db.execute('INSERT INTO maintenance_completion_archives VALUES (?,?,?,?,?,?,?,?)',(previous['id'],actor,previous['request_key'],task['id'],node,archive,fingerprint(dict(previous)),recovery_id))
                if db.execute("DELETE FROM maintenance_completion_intents WHERE id=? AND status='accepted'",(previous['id'],)).rowcount!=1:raise ValueError('原收尾领取状态已变化')
            params={k:original[k] for k in ('node_id','generation','task_id','action_id')};params.update(recovery_id=recovery_id,recovery_boot=preview['recovery_boot'])
            request=dict(version=1,id=recovery_id,method='power.complete',params=params)
            db.execute('INSERT INTO maintenance_completion_intents VALUES (?,?,?,?,?,?,?,?,?,?)',(recovery_id,actor,key,preview_id,task['id'],node,encoded,canonical(request),now,'accepted'))
            result=dict(id=recovery_id,actor=actor,request_key=key,preview_id=preview_id,parent_task_id=task['id'],node_id=node,payload=payload,request=request,created_at=now,status='accepted')
            if guard_check is not None:guard_check()
            require_daemon_lock(self.path.parent,daemon_lock);db.commit()
        return result

    def claim_completion_intent(self,actor,key,authority,source,*,daemon_lock=None,guard=None,_dispatch=None):
        """原子登记可能发送；重启后不得再次领取同一请求。"""
        text(actor,200);text(key,200)
        if not callable(source) or not callable(guard) or _dispatch is not None and not callable(_dispatch):raise ValueError('收尾来源或受控保护无效')
        require_daemon_lock(self.path.parent,daemon_lock)
        commit_started=False
        try:
            with self.connect(write=True,exclusive=True) as db, guard() as guard_check:
                if guard_check is not None:
                    if not callable(guard_check):raise ValueError('收尾来源保护检查无效')
                    guard_check()
                self.permission(actor,authority)
                row=db.execute('SELECT * FROM maintenance_completion_intents WHERE actor=? AND request_key=?',(actor,key)).fetchone()
                if row is None or row['status']!='accepted':raise ValueError('收尾请求不存在或已进入发送阶段')
                preview_row=db.execute('SELECT * FROM maintenance_completion_previews WHERE id=? AND actor=?',(row['preview_id'],actor)).fetchone()
                if preview_row is None:raise ValueError('原收尾候选不存在')
                preview=json.loads(preview_row['plan']);payload=json.loads(row['payload']);request=json.loads(row['request'])
                if payload!=dict(preview_id=row['preview_id'],plan_sha256=preview_row['sha256']) or preview.get('plan_sha256')!=preview_row['sha256'] or fingerprint({k:v for k,v in preview.items() if k!='plan_sha256'})!=preview_row['sha256'] or preview.get('actor')!=actor or preview.get('preview_id')!=row['preview_id'] or preview.get('parent_task_id')!=row['parent_task_id'] or preview.get('node_id')!=row['node_id'] or preview.get('expires_at')!=preview_row['expires_at'] or preview.get('execution_available') is not False:raise ValueError('原收尾候选或请求已变化')
                task,plan=self.task_plan(db,row['parent_task_id']);self.holds(db,task['id'],plan);node=row['node_id'];saved=self.checkpoints_db(db,task['id'])
                if task['status']!='needs_attention' or self.cancelled_db(db,task['id']) or node not in plan['nodes'] or self.registry(db)!=plan['registry'] or preview['original_plan_sha256']!=plan['plan_sha256']:raise ValueError('原维护任务、取消状态、目录或节点已变化')
                intents={name:saved['maintenance-intent:'+name]['request']['params'] for name in plan['nodes'] if 'maintenance-intent:'+name in saved}
                if node not in intents or intents[node]['action_id']!=preview['original_action_id']:raise ValueError('原电源意图已变化')
                original=intents[node];params={k:original[k] for k in ('node_id','generation','task_id','action_id')};params.update(recovery_id=row['id'],recovery_boot=preview['recovery_boot'])
                if request!=dict(version=1,id=row['id'],method='power.complete',params=params):raise ValueError('原节点收尾请求已变化')
                def admit():
                    value=authority(actor)
                    if not isinstance(value,dict) or value.get('role')!='admin' or value.get('read_only') is not False or value.get('completion_recovery_enabled') is not True or value.get('execution_ready') is not True or value.get('generation')!=plan['control_generation'] or value.get('control_sha256')!=preview['control_sha256'] or value.get('transport_pin')!=preview['transport_pin']:raise ValueError('收尾独立授权、后台或控制来源未就绪')
                def check():
                    now=self.clock();validate_observation(plan,task['id'],intents,preview['observation'],now)
                    if not finite(now) or not preview['created_at']-5<=now<=preview['expires_at']:raise ValueError('收尾确认已过期或时钟回退')
                check();require_completion_sending_format(db);require_completion_parent_fence_format(db);admit()
                actual=source(plan,node);fields(actual,('control_sha256','transport_pin','current_boot'))
                if actual!=dict(control_sha256=preview['control_sha256'],transport_pin=preview['transport_pin'],current_boot=preview['recovery_boot']):raise ValueError('收尾确认的当前来源已变化')
                admit();check();require_daemon_lock(self.path.parent,daemon_lock)
                db.execute("UPDATE maintenance_completion_intents SET status='sending' WHERE id=?",(row['id'],))
                result=dict(row);result['payload']=payload;result['request']=request;result['status']='sending'
                if guard_check is not None:guard_check()
                require_daemon_lock(self.path.parent,daemon_lock);commit_started=True;db.commit()
                if _dispatch is not None:
                    active=[True]
                    def authorize():
                        if not active[0]:raise ValueError('原收尾发送授权已结束')
                        if guard_check is not None:guard_check()
                        require_daemon_lock(self.path.parent,daemon_lock);check();admit()
                        actual=source(plan,node);fields(actual,('control_sha256','transport_pin','current_boot'))
                        if actual!=dict(control_sha256=preview['control_sha256'],transport_pin=preview['transport_pin'],current_boot=preview['recovery_boot']):raise ValueError('收尾发送前当前来源已变化')
                        admit();check()
                        if guard_check is not None:guard_check()
                        require_daemon_lock(self.path.parent,daemon_lock)
                    try:
                        authorize()
                        return _dispatch(json.loads(canonical(result)),json.loads(canonical(plan)),json.loads(canonical(original)),json.loads(canonical(preview)),authorize)
                    finally:active[0]=False
        except Exception as error:
            if commit_started and _dispatch is not None:raise UnconfirmedNodeAction('原收尾可能已领取，仅能查询原回执，不能重发') from error
            raise
        return result

    @staticmethod
    def holds(db,task_id,plan):
        actual={row[0] for row in db.execute('SELECT resource FROM resource_locks WHERE task_id=?',(task_id,))}
        if not set(plan['impact']['required_locks'])<=actual:raise ValueError('维护原影响资源锁未持有')

    @staticmethod
    def checkpoints_db(db,task_id):return {row[0]:json.loads(row[1]) for row in db.execute('SELECT name,payload FROM task_checkpoints WHERE task_id=?',(task_id,))}

    @staticmethod
    def cancelled_db(db,task_id):return db.execute('SELECT 1 FROM cancel_requests WHERE task_id=?',(task_id,)).fetchone() is not None

    def claim_maintenance(self,task_id,authority):
        with self.connect(write=True,exclusive=True) as db:
            task,plan=self.task_plan(db,task_id)
            if task['status']!='queued':raise ValueError('维护任务不在待执行阶段')
            for resource in plan['impact']['required_locks']:
                if db.execute('SELECT 1 FROM resource_locks WHERE resource=?',(resource,)).fetchone():raise ValueError('维护影响资源已有操作')
            self.live(db,plan,task['actor'],authority,fresh=True)
            db.executemany('INSERT INTO resource_locks VALUES (?,?)',[(r,task_id) for r in plan['impact']['required_locks']])
            db.execute("UPDATE tasks SET status='checking' WHERE id=?",(task_id,));self._event(db,task_id,'checking','维护完整影响范围已锁定；尚未发送电源')

    def begin_drain(self,task_id,baseline,authority):
        fields(baseline,('registry_revision','entries'))
        with self.connect(write=True,exclusive=True) as db:
            task,plan=self.task_plan(db,task_id);self.holds(db,task_id,plan)
            if task['status']!='checking' or self.cancelled_db(db,task_id) or baseline['registry_revision']!=plan['registry']['revision'] or not isinstance(baseline['entries'],dict) or set(baseline['entries'])!=set(plan['impact']['affected_nodes'])|set(plan['impact']['guard_nodes']):raise ValueError('维护排空基线或阶段不符')
            for node,value in baseline['entries'].items():
                if not isinstance(value,dict) or not boot(value.get('boot_id')) or (node in plan['nodes'] and value['boot_id']!=plan['nodes'][node]['expected_boot']) or plan['schema_version']==2 and value['boot_id']!=plan['preparation']['boot_ids'][node]:raise ValueError('维护排空原启动身份未确认')
            self.live(db,plan,task['actor'],authority)
            db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(task_id,'maintenance-drain-intent',canonical(baseline)))
            db.execute("UPDATE tasks SET status='waiting_drain' WHERE id=?",(task_id,));self._event(db,task_id,'waiting_drain','排空原基线已保存；结果未知时保留全部锁')

    def record_drain_result(self,task_id,report):
        fields(report,('drain_verified','changes_confirmed','boot_ids','reason'))
        with self.connect(write=True) as db:
            task,plan=self.task_plan(db,task_id);self.holds(db,task_id,plan);saved=self.checkpoints_db(db,task_id);baseline=saved.get('maintenance-drain-intent')
            if task['status']!='waiting_drain' or baseline is None or type(report['drain_verified']) is not bool or type(report['changes_confirmed']) is not bool:raise ValueError('维护排空回执阶段无效')
            expected={n:value['boot_id'] for n,value in baseline['entries'].items()}
            if report['changes_confirmed'] and (report['boot_ids']!=expected or report['reason']=='not_confirmed') or report['drain_verified'] and (not report['changes_confirmed'] or report['reason'] is not None) or not report['drain_verified'] and report['reason'] not in ('cancelled','failed','not_confirmed'):raise ValueError('排空或原变更回执不完整')
            if plan['schema_version']==2 and report['drain_verified']:self.preparation_ready(saved,plan['coordinator_node'],'vector_block')
            db.execute('INSERT INTO task_checkpoints VALUES (?,?,?) ON CONFLICT(task_id,name) DO UPDATE SET payload=excluded.payload',(task_id,'maintenance-drain-result',canonical(report)))
            if report['drain_verified'] and not self.cancelled_db(db,task_id):
                db.execute("UPDATE tasks SET status='running' WHERE id=?",(task_id,));self._event(db,task_id,'running','排空回执已保存；电源仍需逐节点原意图')

    def record_drain_node_intent(self,task_id,action_id,request,authority):
        fields(request,('version','id','method','params'));params=request['params']
        fields(params,('node_id','generation','task_id','action_id','operation','target','expected_boot','require_blocked'))
        if type(request['version']) is not int or request['version']!=1 or not identifier(request['id']) or request['method']!='action' or not isinstance(action_id,str) or re.fullmatch(r'[0-9a-f]{32}',action_id) is None or params['action_id']!=action_id or params['task_id']!=task_id or type(params['require_blocked']) is not bool:raise ValueError('维护排空节点原请求无效')
        with self.connect(write=True,exclusive=True) as db:
            task,plan=self.task_plan(db,task_id);self.holds(db,task_id,plan);saved=self.checkpoints_db(db,task_id);baseline=saved.get('maintenance-drain-intent')
            if task['status']!='waiting_drain' or baseline is None or self.cancelled_db(db,task_id) or params['generation']!=plan['control_generation']:raise ValueError('维护不在原排空阶段或已取消')
            node=params['node_id'];entry=baseline['entries'].get(node)
            if entry is None or params['expected_boot']!=entry['boot_id']:raise ValueError('维护节点动作必须绑定原启动身份')
            allowed={(n,'block','all' if n not in plan['impact']['guard_nodes'] else '') for n in baseline['entries']}
            for key in plan['impact']['dependency_stop_order']:
                spec=plan['registry']['services'][key]
                if 'stop' not in spec['actions']:continue
                if spec['driver']=='legacy_engine':
                    allowed.update((n,'stop','deepseek' if binding=='container.spark-deepseek-v4-flash' else binding) for n,binding in spec['members'].items() if binding in ('qwen','deepseek','embedding','container.spark-deepseek-v4-flash'))
                elif spec['driver']=='legacy_video':allowed.add((spec['node'],'stop','video'))
                elif spec['driver']=='legacy_route':allowed.add((spec['node'],'route','head'))
            step=(node,params['operation'],params['target'])
            if step not in allowed or params['require_blocked']!=(params['operation']!='block'):raise ValueError('维护节点动作超出原排空停止范围')
            for name,value in saved.items():
                if name.startswith('node-intent:') and tuple(value['params'][k] for k in ('node_id','operation','target'))==step:raise ValueError('原维护节点步骤已有意图，不重复发送')
            self.live(db,plan,task['actor'],authority)
            db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(task_id,'node-intent:'+action_id,canonical(request)))

    @staticmethod
    def preparation_ready(saved,node,operation,*,unconfirmed=False):
        value=saved.get('maintenance-preparation-result:'+node+':'+operation)
        if value is None or value.get('phase')!='prepared':
            error=UnconfirmedNodeAction if unconfirmed else ValueError
            raise error('原维护准备步骤尚未确认，保留完整锁')

    def record_preparation_intent(self,task_id,node,operation,request,authority):
        fields(request,('version','id','method','params'));params=request['params'];fields(params,tuple(PREPARATION_PARAMS))
        with self.connect(write=True,exclusive=True) as db:
            task,plan=self.task_plan(db,task_id);self.holds(db,task_id,plan);saved=self.checkpoints_db(db,task_id);baseline=saved.get('maintenance-drain-intent')
            if plan['schema_version']!=2 or self.cancelled_db(db,task_id) or baseline is None or dict(node_id=node,operation=operation) not in plan['preparation']['operations'] or task['status']!=('waiting_drain' if operation=='vector_block' else 'running'):raise ValueError('维护原准备阶段或范围不符')
            expected=plan['preparation'];spec=expected['nodes'][node]
            if type(request['version']) is not int or request['version']!=1 or not identifier(request['id']) or request['method']!='maintenance.prepare' or params['node_id']!=node or params['operation']!=operation or params['generation']!=plan['control_generation'] or params['task_id']!=task_id or params['expected_boot']!=baseline['entries'][node]['boot_id'] or params['expected_boot']!=expected['boot_ids'][node] or params['manifest_sha256']!=spec['description']['manifest_sha256'] or not isinstance(params['action_id'],str) or re.fullmatch(r'[0-9a-f]{32}',params['action_id']) is None:raise ValueError('维护准备原请求身份、清单或boot不符')
            if operation=='auxiliary_stop':
                if saved.get('maintenance-drain-result',{}).get('drain_verified') is not True:raise ValueError('逻辑服务尚未排空停止')
                self.preparation_ready(saved,plan['coordinator_node'],'vector_block')
            name='maintenance-preparation-intent:'+node+':'+operation
            if name in saved:
                if saved[name]['request']!=request:raise ValueError('原维护准备已绑定不同请求')
                return False
            self.live(db,plan,task['actor'],authority);db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(task_id,name,canonical(dict(request=request,recorded_at=self.clock()))));self._event(db,task_id,task['status'],'已保存 '+node+' 原准备步骤 '+operation+'；未知时不得重发')
            return True

    def record_preparation_result(self,task_id,node,operation,value):
        with self.connect(write=True) as db:
            task,plan=self.task_plan(db,task_id);self.holds(db,task_id,plan);saved=self.checkpoints_db(db,task_id);intent=saved.get('maintenance-preparation-intent:'+node+':'+operation)
            if task['status'] in TERMINAL or plan['schema_version']!=2 or intent is None:raise ValueError('维护准备回执没有原活动意图')
            checked_preparation(value,intent['request']['params'],plan['preparation']['nodes'][node]['role']);name='maintenance-preparation-result:'+node+':'+operation
            if saved.get(name,{}).get('phase')=='prepared' and saved[name]!=value:raise ValueError('原维护准备完成回执不能被其他回执覆盖')
            db.execute('INSERT INTO task_checkpoints VALUES (?,?,?) ON CONFLICT(task_id,name) DO UPDATE SET payload=excluded.payload',(task_id,name,canonical(value)))

    def record_power_intent(self,task_id,node,request,authority):
        fields(request,('version','id','method','params'));params=request['params']
        # 先等既有读者退出，再取授权与时间，避免COMMIT等待后放出陈旧发送许可。
        with self.connect(write=True,exclusive=True) as db:
            task,plan=self.task_plan(db,task_id);self.holds(db,task_id,plan);saved=self.checkpoints_db(db,task_id)
            if task['status']!='running' or self.cancelled_db(db,task_id) or saved.get('maintenance-drain-result',{}).get('drain_verified') is not True or node not in plan['nodes']:raise ValueError('维护尚未排空、已取消或电源节点未批准')
            if plan['schema_version']==2:self.preparation_ready(saved,node,'auxiliary_stop')
            if type(request['version']) is not int or request['version']!=1 or not identifier(request['id']) or request['method']!='power.schedule' or not isinstance(params,dict) or set(params)!=SCHEDULE or params['node_id']!=node or params['generation']!=plan['control_generation'] or params['task_id']!=task_id or params['action']!=plan['request']['action'] or params['expected_boot']!=plan['nodes'][node]['expected_boot'] or not isinstance(params['action_id'],str) or re.fullmatch(r'[0-9a-f]{32}',params['action_id']) is None:raise ValueError('维护节点原意图与计划不符')
            name='maintenance-intent:'+node
            if name in saved:
                if saved[name]['request']!=request:raise ValueError('维护节点已绑定不同原意图')
                return False
            for previous in plan['impact']['power_order'][:plan['impact']['power_order'].index(node)]:
                if saved.get('maintenance-node:'+previous,{}).get('phase') not in ('arranged','sent'):raise ValueError('先前节点原安排未确认，不能安排后续节点')
            self.live(db,plan,task['actor'],authority)
            db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(task_id,name,canonical(dict(request=request,recorded_at=self.clock()))))
            self._event(db,task_id,'running','已保存节点 '+node+' 原电源意图；回执未知时不得重发')
            return True

    def record_power_result(self,task_id,node,value):
        with self.connect(write=True) as db:
            task,plan=self.task_plan(db,task_id);self.holds(db,task_id,plan);saved=self.checkpoints_db(db,task_id);intent=saved.get('maintenance-intent:'+node)
            if task['status'] in TERMINAL or intent is None:raise ValueError('维护回执没有活动原意图')
            checked_receipt(value,intent['request']['params']);name='maintenance-node:'+node;prior=saved.get(name)
            if prior is not None and closed(prior) and (not closed(value) or prior['phase']!=value['phase']):raise ValueError('维护已关闭回执不能被旧状态覆盖')
            db.execute('INSERT INTO task_checkpoints VALUES (?,?,?) ON CONFLICT(task_id,name) DO UPDATE SET payload=excluded.payload',(task_id,name,canonical(value)))

    def admit_power(self,task_id,authority):
        with self.connect(write=True,exclusive=True) as db:
            task,plan=self.task_plan(db,task_id);self.holds(db,task_id,plan)
            if plan['schema_version']!=2 or task['status']!='running' or self.cancelled_db(db,task_id):raise ValueError('原维护不在电源安排阶段或已经取消')
            self.live(db,plan,task['actor'],authority);now=self.clock()
            for name,value in self.checkpoints_db(db,task_id).items():
                if name.startswith('maintenance-node:') and (value['phase']!='arranged' or now+10>=value['cancel_before']):raise ValueError('先前节点原安排已不在安全取消窗口，不继续安排')

    def record_arrangements(self,task_id,authority):
        with self.connect(write=True,exclusive=True) as db:
            task,plan=self.task_plan(db,task_id);self.holds(db,task_id,plan);saved=self.checkpoints_db(db,task_id)
            if plan['schema_version']!=2 or task['status']!='running' or self.cancelled_db(db,task_id):raise ValueError('原维护不在电源安排确认阶段')
            self.live(db,plan,task['actor'],authority);nodes={}
            for node in plan['impact']['power_order']:
                value=saved.get('maintenance-node:'+node);intent=saved.get('maintenance-intent:'+node)
                if value is None or intent is None or value['phase']!='arranged':raise UnconfirmedNodeAction('原节点电源安排尚未全部确认')
                checked_receipt(value,intent['request']['params']);nodes[node]=value
            report=dict(schema_version=1,scope='power_arrangements_only',plan_sha256=plan['plan_sha256'],nodes=nodes,service_recovery_required=True,services_restored=False,power_confirmed=False,business_verified=False)
            db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(task_id,'maintenance-arrangements',canonical(report)))
            db.execute("UPDATE tasks SET status='verifying' WHERE id=?",(task_id,));self._event(db,task_id,'verifying','原节点电源已安排；等待启动证据，服务与业务未确认，保留锁')
        return report

    def abort_arrangements(self,task_id):
        # 内部失败收尾只能撤销原意图，不授予新增电源或服务操作权限。
        with self.connect(write=True,exclusive=True) as db:
            task,plan=self.task_plan(db,task_id);self.holds(db,task_id,plan);self.require_completion_settled(db,task_id)
            if plan['schema_version']!=2 or task['status'] in TERMINAL:raise ValueError('原维护不在可收尾阶段')
            if not self.cancelled_db(db,task_id):db.execute('INSERT INTO cancel_requests VALUES (?,?)',(task_id,self.clock()))
            db.execute("UPDATE tasks SET status='needs_attention' WHERE id=?",(task_id,));self._event(db,task_id,'needs_attention','内部维护中止；仅撤销原电源安排，保留服务状态与原锁待核对')

    def request_cancel(self,task_id,actor,authority,*,request_id=None):
        with self.connect(write=True,exclusive=True) as db:
            task,plan=self.task_plan(db,task_id);self.permission(actor,authority);self.require_completion_settled(db,task_id)
            if task['status']=='cancelled':return dict(status='cancelled',checkpoints=self.checkpoints_db(db,task_id))
            if task['status'] in TERMINAL:raise ValueError('已结束的维护不能取消')
            if request_id is not None and self.checkpoints_db(db,task_id).get('maintenance-cancel-request')!=dict(actor=actor,request_id=request_id):raise ValueError('原维护取消请求已变化')
            if task['status']=='queued':
                db.execute("UPDATE tasks SET status='cancelled' WHERE id=?",(task_id,));self._event(db,task_id,'cancelled','管理员 '+actor+' 在执行前取消维护；未发节点意图')
            elif not self.cancelled_db(db,task_id):
                db.execute('INSERT INTO cancel_requests VALUES (?,?)',(task_id,self.clock()));self._event(db,task_id,task['status'],'管理员 '+actor+' 请求原维护取消；等待原变更及逐节点关闭确认')
            if task['status']!='queued' and request_id is None:db.execute('INSERT INTO task_checkpoints VALUES (?,?,?) ON CONFLICT(task_id,name) DO UPDATE SET payload=excluded.payload',(task_id,'maintenance-cancel-request',canonical(dict(actor=actor,request_id=uuid.uuid4().hex))))
            return dict(status='cancelled' if task['status']=='queued' else task['status'],checkpoints=self.checkpoints_db(db,task_id))

    def finish_cancel(self,task_id,actor,authority):
        with self.connect(write=True,exclusive=True) as db:
            task,plan=self.task_plan(db,task_id);self.permission(actor,authority);self.holds(db,task_id,plan);self.require_completion_settled(db,task_id);saved=self.checkpoints_db(db,task_id)
            if task['status'] in TERMINAL or not self.cancelled_db(db,task_id):raise ValueError('原维护没有待完成取消')
            drained='maintenance-drain-intent' in saved
            if drained and saved.get('maintenance-drain-result',{}).get('changes_confirmed') is not True:raise UnconfirmedNodeAction('原排空或停止变更尚未确认，保留锁')
            if plan['schema_version']==2:
                for name,intent in saved.items():
                    if name.startswith('maintenance-preparation-intent:'):
                        p=intent['request']['params'];self.preparation_ready(saved,p['node_id'],p['operation'],unconfirmed=True)
            nodes={}
            for node in plan['nodes']:
                if 'maintenance-intent:'+node not in saved:continue
                value=saved.get('maintenance-node:'+node)
                if value is None or not closed(value):raise UnconfirmedNodeAction('原电源安排尚未安全关闭，保留锁')
                checked_receipt(value,saved['maintenance-intent:'+node]['request']['params']);nodes[node]=value
            report=dict(schema_version=1,scope='power_arrangements_only',plan_sha256=plan['plan_sha256'],nodes=nodes,service_recovery_required=drained,services_restored=False,power_confirmed=False,business_verified=False)
            db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(task_id,'maintenance-result',canonical(report)))
            db.execute("UPDATE tasks SET status='cancelled' WHERE id=?",(task_id,));db.execute('DELETE FROM resource_locks WHERE task_id=?',(task_id,));self._event(db,task_id,'cancelled','原电源安排已安全关闭；服务未自动恢复')
