"""下载计划与原节点请求原子受理；远端文件始终留在登记节点。"""
import hashlib
import json
import math
import re
import sqlite3
import time
import threading
import uuid

from core.database import canonical
from core.downloads import MAX_MANIFEST_BYTES, validate_download_manifest, validate_download_policy, validate_download_report
from core.registry import RegistryStore
from .recipes import fields, text
from .store import TaskStore, TERMINAL

ACTION='download_model'
CONTROL_ACTIONS={'pause_download','resume_download'}
CONFIRM_SECONDS=120
SCHEMA='''CREATE TABLE IF NOT EXISTS download_tasks(
task_id TEXT PRIMARY KEY REFERENCES tasks(id),plan TEXT NOT NULL,spec TEXT NOT NULL,
command TEXT,dispatched INTEGER NOT NULL DEFAULT 0,report TEXT,command_id TEXT,command_ack INTEGER NOT NULL DEFAULT 0,node_id TEXT,call_id TEXT,call_active INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS download_resume_refs(task_id TEXT PRIMARY KEY REFERENCES download_tasks(task_id),
control_task_id TEXT NOT NULL UNIQUE REFERENCES tasks(id),plan TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS download_assets(seq INTEGER PRIMARY KEY AUTOINCREMENT,
task_id TEXT NOT NULL UNIQUE REFERENCES download_tasks(task_id),verification TEXT NOT NULL,registered_at REAL NOT NULL,summary TEXT NOT NULL);'''
PAYLOAD=('node_id','root_id','manifest','checked_at','plan_sha256')
SPEC=('node_id','generation','expected_boot','policy_sha256','component_digest','transport_pin','root_id','root','allowed_hosts','reserve_bytes')
PLAN=('version','actor','node_id','root_id','manifest','manifest_sha256','total_bytes','file_count','reserve_bytes',
      'available_bytes','deployable','registry_revision','registry_sha256','spec','checked_at','expires_at','plan_sha256')
RESUME_PAYLOAD=('task_id','checked_at','plan_sha256')
RESUME_PLAN=('version','actor','task_id','original_plan_sha256','request_sha256','node_id','root_id','generation',
             'expected_boot','report_revision','command_id','method','dispatched','total_bytes','committed_bytes','node_state','checked_at','expires_at','plan_sha256')


def sha(value):return hashlib.sha256(canonical(value).encode()).hexdigest()


def digest(value):return isinstance(value,str) and re.fullmatch(r'[0-9a-f]{64}',value) is not None


def check_payload(payload):
    fields(payload,PAYLOAD);text(payload['node_id'],128);text(payload['root_id'],128)
    if type(payload['checked_at']) not in (int,float) or not math.isfinite(payload['checked_at']) or not digest(payload['plan_sha256']):raise ValueError('下载确认时间或计划摘要无效')
    if len(canonical(payload).encode())>MAX_MANIFEST_BYTES+4096:raise ValueError('下载提交超过完整清单预算')


def check_control_payload(payload):fields(payload,('task_id',));text(payload['task_id'],128)


def check_resume_payload(payload):
    fields(payload,RESUME_PAYLOAD);text(payload['task_id'],128)
    if type(payload['checked_at']) not in (int,float) or not math.isfinite(payload['checked_at']) or not digest(payload['plan_sha256']):raise ValueError('续传确认时间或计划摘要无效')


def authorized(authority,actor,generation=None,*,write=True):
    state=authority(actor)
    if not isinstance(state,dict) or state.get('role')!='admin' or state.get('read_only') is not False or type(state.get('downloads')) is not bool or (write and state['downloads'] is not True) or (generation is not None and state.get('generation')!=generation):raise ValueError('下载管理员权限、独立开关或控制代际变化')
    return state


class DownloadStore(TaskStore):
    def __init__(self,path):
        self.pending_call_finishes=set();self.call_finish_lock=threading.Lock()
        super().__init__(path);RegistryStore(path)
        with self.connect() as db:db.executescript(SCHEMA)
        with self.connect(write=True) as db:
            columns={row['name'] for row in db.execute('PRAGMA table_info(download_tasks)')}
            for name,definition in (('command_id','TEXT'),('command_ack','INTEGER NOT NULL DEFAULT 0'),('node_id','TEXT'),('call_id','TEXT'),('call_active','INTEGER NOT NULL DEFAULT 0')):
                if name not in columns:db.execute('ALTER TABLE download_tasks ADD COLUMN '+name+' '+definition)
            for row in db.execute('SELECT task_id FROM download_tasks WHERE command IS NOT NULL AND command_id IS NULL').fetchall():db.execute('UPDATE download_tasks SET command_id=? WHERE task_id=?',(uuid.uuid4().hex,row['task_id']))
            while True:
                row=db.execute('SELECT task_id,spec FROM download_tasks WHERE node_id IS NULL LIMIT 1').fetchone()
                if row is None:break
                db.execute('UPDATE download_tasks SET node_id=? WHERE task_id=?',(json.loads(row['spec'])['node_id'],row['task_id']))
            if 'summary' not in {row['name'] for row in db.execute('PRAGMA table_info(download_assets)')}:db.execute('ALTER TABLE download_assets ADD COLUMN summary TEXT')
            while True:
                row=db.execute('SELECT a.*,d.plan FROM download_assets a JOIN download_tasks d ON d.task_id=a.task_id WHERE a.summary IS NULL ORDER BY a.seq LIMIT 1').fetchone()
                if row is None:break
                summary=self._asset_summary(row['task_id'],json.loads(row['plan']),json.loads(row['verification']),row['registered_at'])
                db.execute('UPDATE download_assets SET summary=? WHERE seq=?',(canonical(summary),row['seq']))

    @staticmethod
    def registry(db):
        row=db.execute('SELECT payload FROM registry_revisions ORDER BY revision DESC LIMIT 1').fetchone()
        if row is None:raise ValueError('下载前须登记节点')
        return json.loads(row['payload'])

    @staticmethod
    def validate_plan(db,actor,payload,plan,*,fresh=True):
        check_payload(payload);fields(plan,PLAN);fields(plan['spec'],SPEC);spec=plan['spec']
        if type(plan['version']) is not int or plan['version']!=1 or plan['actor']!=actor or plan['plan_sha256']!=sha({k:v for k,v in plan.items() if k!='plan_sha256'}) or plan['checked_at']!=payload['checked_at'] or canonical({k:plan[k] for k in PAYLOAD if k!='checked_at'})!=canonical({k:v for k,v in payload.items() if k!='checked_at'}):raise ValueError('下载原计划、身份或确认摘要不符')
        if spec['node_id']!=plan['node_id'] or spec['root_id']!=plan['root_id'] or any(not digest(spec[k]) for k in ('policy_sha256','component_digest','transport_pin')) or not isinstance(spec['generation'],str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}',spec['generation']) or not isinstance(spec['expected_boot'],str) or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}',spec['expected_boot']):raise ValueError('下载计划的节点、根或控制身份无效')
        validate_download_policy(dict(enabled=True,roots={spec['root_id']:spec['root']},**{k:spec[k] for k in ('allowed_hosts','reserve_bytes','component_digest')}))
        manifest=validate_download_manifest(plan['manifest'],allowed_hosts=spec['allowed_hosts'])
        if plan['manifest_sha256']!=manifest['manifest_sha256'] or type(plan['total_bytes']) is not int or plan['total_bytes']!=manifest['total_bytes'] or type(plan['file_count']) is not int or plan['file_count']!=manifest['file_count'] or type(plan['reserve_bytes']) is not int or plan['reserve_bytes']!=spec['reserve_bytes'] or plan['available_bytes'] is not None or plan['deployable'] is not False:raise ValueError('下载大小、来源指纹或空间声明不能从原清单重建')
        registry=DownloadStore.registry(db)
        if type(plan['registry_revision']) is not int or registry['revision']!=plan['registry_revision'] or sha(registry)!=plan['registry_sha256'] or registry['nodes'].get(plan['node_id'],{}).get('role')!='spark':raise ValueError('下载登记节点或修订已变化')
        if type(plan['expires_at']) not in (int,float) or not math.isfinite(plan['expires_at']) or plan['expires_at']!=plan['checked_at']+CONFIRM_SECONDS or (fresh and not 0<=time.time()-plan['checked_at']<=CONFIRM_SECONDS):raise ValueError('下载确认已过期，请重新预览')

    @staticmethod
    def resources(spec):
        root=spec['root']['identity'];return {'node:'+spec['node_id'],'download-root:'+spec['node_id']+':'+str(root['device'])+':'+str(root['inode'])}

    @staticmethod
    def require_locks(db,task_id,spec):
        locks={row['resource'] for row in db.execute('SELECT resource FROM resource_locks WHERE task_id=?',(task_id,))}
        if locks!=DownloadStore.resources(spec):raise ValueError('下载原节点或根锁不完整')

    @staticmethod
    def _record(db,task_id):
        row=db.execute('SELECT * FROM download_tasks WHERE task_id=?',(task_id,)).fetchone()
        if row is None:raise ValueError('原下载任务不存在')
        record=dict(row,plan=json.loads(row['plan']),spec=json.loads(row['spec']),dispatched=bool(row['dispatched']),report=json.loads(row['report']) if row['report'] is not None else None)
        resume=db.execute('SELECT control_task_id,plan FROM download_resume_refs WHERE task_id=?',(task_id,)).fetchone()
        record['resume']=None if resume is None else dict(control_task_id=resume['control_task_id'],plan=json.loads(resume['plan']))
        if resume is not None:
            plan=record['resume']['plan'];record['spec']['expected_boot']=plan['expected_boot']
            if plan['method']=='download.resume':record['spec']['resume_report_revision']=plan['report_revision']
        return record

    @staticmethod
    def resume_ready(db,task_id,authority):
        record=DownloadStore._record(db,task_id);task=db.execute('SELECT * FROM tasks WHERE id=?',(task_id,)).fetchone()
        if task['status'] not in ('paused','needs_attention') or record['call_active'] or record['command']=='cancel' or (record['dispatched'] and record['command']=='pause' and not record['command_ack']):raise ValueError('原下载尚有调用、未确认暂停、取消或不在可续传阶段')
        authorized(authority,task['actor'],record['spec']['generation'])
        DownloadStore.validate_plan(db,task['actor'],json.loads(task['payload']),record['plan'],fresh=False)
        if record['dispatched'] or db.execute('SELECT 1 FROM resource_locks WHERE task_id=?',(task_id,)).fetchone():DownloadStore.require_locks(db,task_id,record['spec'])
        return record

    @staticmethod
    def validate_resume_plan(db,actor,payload,plan,record,authority,*,admission=False):
        check_resume_payload(payload);fields(plan,RESUME_PLAN)
        if type(plan['version']) is not int or plan['version']!=1 or plan['actor']!=actor or plan['plan_sha256']!=sha({k:v for k,v in plan.items() if k!='plan_sha256'}) or plan['checked_at']!=payload['checked_at'] or canonical({k:plan[k] for k in RESUME_PAYLOAD if k!='checked_at'})!=canonical({k:v for k,v in payload.items() if k!='checked_at'}):raise ValueError('续传计划、申请身份或确认摘要不符')
        authorized(authority,actor,record['spec']['generation'])
        if any(plan[k]!=v for k,v in dict(task_id=record['task_id'],original_plan_sha256=record['plan']['plan_sha256'],request_sha256=record['spec']['request_sha256'],node_id=record['spec']['node_id'],root_id=record['spec']['root_id'],generation=record['spec']['generation'],total_bytes=record['plan']['total_bytes']).items()):raise ValueError('续传不能替换原下载身份、清单或控制代际')
        if not isinstance(plan['expected_boot'],str) or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}',plan['expected_boot']) or type(plan['dispatched']) is not bool or plan['method']!=('download.resume' if plan['dispatched'] else 'download.run'):raise ValueError('续传启动身份或节点方法无效')
        if plan['dispatched']:
            if type(plan['report_revision']) is not int or not 1<=plan['report_revision']<=2**63-1 or plan['node_state'] not in ('creating','running','paused','needs_attention','succeeded'):raise ValueError('续传原节点报告修订或状态无效')
        elif plan['report_revision'] is not None or plan['node_state']!='not_started' or plan['committed_bytes']!=0:raise ValueError('未发送原请求不能伪造节点进度')
        if type(plan['committed_bytes']) is not int or not 0<=plan['committed_bytes']<=plan['total_bytes']:raise ValueError('续传已提交字节无效')
        if admission and (plan['dispatched']!=record['dispatched'] or plan['command_id']!=record['command_id'] or (record['report'] is not None and record['report']['report_revision']>plan['report_revision'])):raise ValueError('预览后原下载意图或报告已变化')
        if type(plan['expires_at']) not in (int,float) or not math.isfinite(plan['expires_at']) or plan['expires_at']!=plan['checked_at']+CONFIRM_SECONDS or not 0<=time.time()-plan['checked_at']<=CONFIRM_SECONDS:raise ValueError('续传确认已过期，请重新预览')

    @staticmethod
    def authorize_attempt(task,record,authority):
        authorized(authority,task['actor'],record['spec']['generation'])
        if record['resume'] is not None:authorized(authority,record['resume']['plan']['actor'],record['spec']['generation'])

    @staticmethod
    def validate_attempt(db,task,record,authority):
        DownloadStore.authorize_attempt(task,record,authority)
        payload=json.loads(task['payload']) if isinstance(task['payload'],str) else task['payload']
        DownloadStore.validate_plan(db,task['actor'],payload,record['plan'],fresh=record['resume'] is None)
        if record['resume'] is not None:
            plan=record['resume']['plan'];DownloadStore.validate_resume_plan(db,plan['actor'],{k:plan[k] for k in RESUME_PAYLOAD},plan,record,authority)

    def download(self,task_id):
        with self.connect() as db:return self._record(db,task_id)

    def submit_download(self,actor,key,payload,plan,authority):
        text(actor,200);text(key,200);check_payload(payload);encoded=canonical(payload)
        with self.connect(write=True) as db:
            self.reject_recovery_key(db,actor,key)
            prior=db.execute('SELECT * FROM tasks WHERE actor=? AND idem_key=?',(actor,key)).fetchone()
            if prior is not None:
                if prior['action']!=ACTION or prior['payload']!=encoded:raise ValueError('幂等键已被不同请求使用')
                task_id=prior['id'];self._record(db,task_id)
            else:
                if db.execute('SELECT 1 FROM submission_withdrawals WHERE actor=? AND idem_key=?',(actor,key)).fetchone():raise ValueError('本次下载提交已撤销')
                authorized(authority,actor,plan['spec']['generation']);self.validate_plan(db,actor,payload,plan)
                task_id=uuid.uuid4().hex;action_id=uuid.uuid4().hex;spec=json.loads(canonical(plan['spec']))
                params=dict(node_id=plan['node_id'],generation=spec['generation'],task_id=task_id,action_id=action_id,expected_boot=spec['expected_boot'],root_id=plan['root_id'],manifest=plan['manifest'],manifest_sha256=plan['manifest_sha256'],registry_sha256=plan['registry_sha256'],actor_key_sha256=hashlib.sha256(actor.encode()).hexdigest())
                frozen={k:v for k,v in params.items() if k!='expected_boot'};frozen.update(kind='download',policy_sha256=spec['policy_sha256'],root=spec['root']);spec.update(request=params,request_sha256=sha(frozen))
                db.execute('INSERT INTO tasks VALUES (?,?,?,?,?,?,?)',(task_id,actor,key,ACTION,encoded,'queued',time.time()))
                db.execute('INSERT INTO download_tasks(task_id,plan,spec,node_id) VALUES (?,?,?,?)',(task_id,canonical(plan),canonical(spec),plan['node_id']))
                db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(task_id,'download-plan',canonical(dict(plan_sha256=plan['plan_sha256'],node_id=plan['node_id'],root_id=plan['root_id'],manifest_sha256=plan['manifest_sha256'],total_bytes=plan['total_bytes'],request_sha256=spec['request_sha256']))))
                self._event(db,task_id,'queued','下载任务已持久受理；尚未创建节点目录或下载文件')
        return self.get(task_id)

    def claim_download(self,task_id,authority):
        with self.connect(write=True) as db:
            task=db.execute('SELECT * FROM tasks WHERE id=?',(task_id,)).fetchone();record=self._record(db,task_id)
            if task is None or task['action']!=ACTION or task['status']!='queued' or record['command'] is not None or record['call_active'] or (record['dispatched'] and record['resume'] is None):raise ValueError('下载任务不在原排队阶段')
            self.validate_attempt(db,task,record,authority)
            resources=self.resources(record['spec'])
            if record['dispatched'] or (record['resume'] is not None and db.execute('SELECT 1 FROM resource_locks WHERE task_id=?',(task_id,)).fetchone()):self.require_locks(db,task_id,record['spec'])
            else:
                if db.execute('SELECT 1 FROM resource_locks WHERE task_id=?',(task_id,)).fetchone():raise ValueError('排队下载存在未知原锁')
                for resource in sorted(resources):
                    if db.execute('SELECT 1 FROM resource_locks WHERE resource=?',(resource,)).fetchone():raise ValueError('下载资源操作冲突：'+resource)
                db.executemany('INSERT INTO resource_locks VALUES (?,?)',[(resource,task_id) for resource in sorted(resources)])
            db.execute("UPDATE tasks SET status='checking' WHERE id=?",(task_id,));self._event(db,task_id,'checking','已取得原节点和独立下载根锁')

    def begin_download(self,task_id,authority):
        with self.connect(write=True) as db:
            task=db.execute('SELECT * FROM tasks WHERE id=?',(task_id,)).fetchone();record=self._record(db,task_id)
            if task is None or task['action']!=ACTION or task['status']!='checking' or record['command'] is not None or record['call_active'] or (record['dispatched'] and record['resume'] is None):raise ValueError('下载不在发送前检查阶段')
            self.require_locks(db,task_id,record['spec']);self.validate_attempt(db,task,record,authority)
            call_id=uuid.uuid4().hex
            method='download.run' if record['resume'] is None else record['resume']['plan']['method']
            intent=dict(action_id=record['spec']['request']['action_id'],request_sha256=record['spec']['request_sha256'],call_id=call_id,method=method,started_at=time.time())
            if record['resume'] is None:db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(task_id,'download-intent',canonical(intent)))
            else:
                resume=record['resume'];intent.update(expected_boot=resume['plan']['expected_boot'],expected_report_revision=resume['plan']['report_revision'])
                db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(resume['control_task_id'],'download-node-intent',canonical(intent)))
                db.execute('INSERT OR REPLACE INTO task_checkpoints VALUES (?,?,?)',(task_id,'download-current-intent',canonical(dict(control_task_id=resume['control_task_id'],**intent))))
            db.execute('UPDATE download_tasks SET dispatched=1,call_id=?,call_active=1 WHERE task_id=?',(call_id,task_id));db.execute("UPDATE tasks SET status='running' WHERE id=?",(task_id,));self._event(db,task_id,'running','原节点下载意图已持久，等待节点受理和进度')
        record=self.download(task_id)
        with self.connect() as db:self.validate_attempt(db,task,record,authority)
        return record

    def finish_download_call(self,task_id,call_id):
        # 退出事实先留在本进程；SQL故障只延迟补记，不重发节点动作或释放资源锁。
        pending=(task_id,call_id)
        with self.call_finish_lock:self.pending_call_finishes.add(pending)
        try:
            with self.connect(write=True) as db:db.execute('UPDATE download_tasks SET call_active=0 WHERE task_id=? AND call_id=?',pending)
        except (sqlite3.Error,OSError):return False
        with self.call_finish_lock:self.pending_call_finishes.discard(pending)
        return True

    def retry_finished_calls(self):
        with self.call_finish_lock:pending=tuple(self.pending_call_finishes)
        for task_id,call_id in pending:self.finish_download_call(task_id,call_id)
        return self.pending_finished_count()

    def pending_finished_count(self):
        with self.call_finish_lock:return len(self.pending_call_finishes)

    def claim_reconcile_call(self,task_id):
        with self.connect(write=True) as db:
            record=self._record(db,task_id);task=db.execute('SELECT status FROM tasks WHERE id=?',(task_id,)).fetchone()
            if record['call_active'] or not record['dispatched'] or task['status'] not in ('needs_attention','paused','verifying'):return None
            self.require_locks(db,task_id,record['spec']);call_id=uuid.uuid4().hex;db.execute('UPDATE download_tasks SET call_id=?,call_active=1 WHERE task_id=?',(call_id,task_id));return call_id

    def reconcile_download_calls(self):
        # 只在协调服务取得单实例锁后调用，证明旧协调进程已退出，不推断远端已停止。
        with self.connect(write=True) as db:
            for row in db.execute('SELECT d.task_id,t.status FROM download_tasks d JOIN tasks t ON t.id=d.task_id WHERE d.call_active=1').fetchall():
                db.execute('UPDATE download_tasks SET call_active=0 WHERE task_id=?',(row['task_id'],))
                if row['status'] not in TERMINAL:
                    db.execute("UPDATE tasks SET status='needs_attention' WHERE id=?",(row['task_id'],));self._event(db,row['task_id'],'needs_attention','原协调调用已退出，远端状态尚未确认；未重发下载且保留资源锁')

    @staticmethod
    def summary(report,asset_id=None):
        return {**{k:report[k] for k in ('node_id','task_id','action_id','request_sha256','manifest_sha256','report_revision','committed_bytes','total_bytes','initialized','reason','updated_at')},'node_state':report['state'],'asset_id':asset_id,'deployable':False}

    @staticmethod
    def result(db,task_id,report,asset_id=None):
        db.execute('INSERT OR REPLACE INTO task_checkpoints VALUES (?,?,?)',(task_id,'download-result',canonical(DownloadStore.summary(report,asset_id))))

    def save_download_report(self,task_id,report,*,observed_only=False,owned_call=None):
        with self.connect(write=True) as db:
            record=self._record(db,task_id)
            if owned_call is not None and (not record['call_active'] or record['call_id']!=owned_call):return
            value=validate_download_report(report,record['spec']);task=db.execute('SELECT * FROM tasks WHERE id=?',(task_id,)).fetchone()
            if task['status'] in TERMINAL or (record['resume'] is not None and task['status'] in ('queued','checking')):return
            if not record['dispatched']:raise ValueError('尚未持久发送意图，不能接受节点进度')
            self.require_locks(db,task_id,record['spec'])
            if record['report'] is not None and record['report']!=value:
                previous=record['report']
                if value['report_revision']<previous['report_revision']:return
                if value['report_revision']==previous['report_revision']:raise ValueError('相同节点报告修订出现不同内容')
                if value['committed_bytes']<previous['committed_bytes']:raise ValueError('节点下载已提交字节数不能回退')
            status={'creating':'running','running':'running','paused':'paused','needs_attention':'needs_attention','succeeded':'verifying','cancelled':'needs_attention'}[value['state']]
            if value['state']=='succeeded' and record['command'] is not None:status='needs_attention'
            if observed_only and value['state'] in ('creating','running','paused'):status='needs_attention'
            if record['report']==value and task['status']==status:return
            db.execute('UPDATE download_tasks SET report=? WHERE task_id=?',(canonical(value),task_id));db.execute('UPDATE tasks SET status=? WHERE id=?',(status,task_id));self.result(db,task_id,value)
            self._event(db,task_id,status,'节点下载进度 '+str(value['committed_bytes'])+'/'+str(value['total_bytes'])+' 字节；状态 '+value['state'])

    def attention_download(self,task_id,*,pause=False,owned_call=None):
        with self.connect(write=True) as db:
            record=self._record(db,task_id);task=db.execute('SELECT status FROM tasks WHERE id=?',(task_id,)).fetchone()
            if owned_call is not None and (not record['call_active'] or record['call_id']!=owned_call):return
            if task['status'] in TERMINAL:return
            if pause and record['command'] is None:db.execute("UPDATE download_tasks SET command='pause',command_id=?,command_ack=0 WHERE task_id=?",(uuid.uuid4().hex,task_id))
            if task['status']!='needs_attention':
                db.execute("UPDATE tasks SET status='needs_attention' WHERE id=?",(task_id,));self._event(db,task_id,'needs_attention','下载控制或节点执行尚未确认，保留原请求和资源锁；未重发下载')

    def signal_download(self,task_id,command,authority):
        if command not in ('pause','cancel'):raise ValueError('下载只接受暂停或取消')
        with self.connect(write=True) as db:self._signal_download(db,task_id,command,authority)

    def _signal_download(self,db,task_id,command,authority):
        record=self._record(db,task_id);task=db.execute('SELECT * FROM tasks WHERE id=?',(task_id,)).fetchone();authorized(authority,task['actor'],record['spec']['generation'],write=False)
        if task['status'] in TERMINAL or record['command']=='cancel':return
        db.execute('UPDATE download_tasks SET command=?,command_id=?,command_ack=0 WHERE task_id=?',(command,uuid.uuid4().hex,task_id))
        if not record['dispatched']:
            status='cancelled' if command=='cancel' else 'paused';db.execute('UPDATE tasks SET status=? WHERE id=?',(status,task_id))
            if status=='cancelled':db.execute('DELETE FROM resource_locks WHERE task_id=?',(task_id,))
            self._event(db,task_id,status,'节点请求尚未发送，已取消' if command=='cancel' else '节点请求尚未发送，已暂停')
        else:
            status=task['status'] if record['call_active'] else 'needs_attention'
            db.execute('UPDATE tasks SET status=? WHERE id=?',(status,task_id));self._event(db,task_id,status,'已持久请求取消，等待节点关闭证据' if command=='cancel' else '已持久请求暂停，等待节点确认')

    def perform_pause(self,actor,key,payload,authority):
        text(actor,200);text(key,200);check_control_payload(payload);encoded=canonical(payload)
        with self.connect(write=True) as db:
            self.reject_recovery_key(db,actor,key);prior=db.execute('SELECT * FROM tasks WHERE actor=? AND idem_key=?',(actor,key)).fetchone()
            if prior is not None:
                if prior['action']!='pause_download' or prior['payload']!=encoded:raise ValueError('幂等键已被不同请求使用')
                control_id=prior['id']
            else:
                if db.execute('SELECT 1 FROM submission_withdrawals WHERE actor=? AND idem_key=?',(actor,key)).fetchone():raise ValueError('本次暂停申请已撤销')
                record=self._record(db,payload['task_id']);authorized(authority,actor,record['spec']['generation'],write=False)
                if db.execute('SELECT status FROM tasks WHERE id=?',(payload['task_id'],)).fetchone()['status'] in TERMINAL or record['command']=='cancel':raise ValueError('原下载已经结束或正在取消')
                self._signal_download(db,payload['task_id'],'pause',lambda unused:authority(actor));control_id=uuid.uuid4().hex
                db.execute('INSERT INTO tasks VALUES (?,?,?,?,?,?,?)',(control_id,actor,key,'pause_download',encoded,'succeeded',time.time()))
                db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(control_id,'download-control',canonical(dict(operation='pause_download',download_task_id=payload['task_id'],accepted=True,download_complete=False))))
                for status in ('queued','checking','running','verifying','succeeded'):self._event(db,control_id,status,'暂停申请已持久记录；节点暂停结果请查询原下载任务')
        return self.get(control_id)

    def perform_resume(self,actor,key,payload,plan,authority):
        text(actor,200);text(key,200);check_resume_payload(payload);encoded=canonical(payload)
        with self.connect(write=True) as db:
            self.reject_recovery_key(db,actor,key);prior=db.execute('SELECT * FROM tasks WHERE actor=? AND idem_key=?',(actor,key)).fetchone()
            if prior is not None:
                if prior['action']!='resume_download' or prior['payload']!=encoded:raise ValueError('幂等键已被不同请求使用')
                control_id=prior['id']
            else:
                if db.execute('SELECT 1 FROM submission_withdrawals WHERE actor=? AND idem_key=?',(actor,key)).fetchone():raise ValueError('本次续传申请已撤销')
                record=self.resume_ready(db,payload['task_id'],authority);self.validate_resume_plan(db,actor,payload,plan,record,authority,admission=True);control_id=uuid.uuid4().hex
                db.execute('INSERT INTO tasks VALUES (?,?,?,?,?,?,?)',(control_id,actor,key,'resume_download',encoded,'succeeded',time.time()))
                db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(control_id,'download-resume-plan',canonical(plan)))
                result=dict(operation='resume_download',download_task_id=payload['task_id'],accepted=True,download_complete=False)
                db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(control_id,'download-control',canonical(result)))
                db.execute('INSERT OR REPLACE INTO download_resume_refs VALUES (?,?,?)',(payload['task_id'],control_id,canonical(plan)))
                db.execute('UPDATE download_tasks SET command=NULL,command_id=NULL,command_ack=0 WHERE task_id=?',(payload['task_id'],))
                db.execute("UPDATE tasks SET status='queued' WHERE id=?",(payload['task_id'],));self._event(db,payload['task_id'],'queued','原下载续传申请已确认，保留原节点动作、文件清单和资源锁')
                for status in ('queued','checking','running','verifying','succeeded'):self._event(db,control_id,status,'续传申请已持久记录；下载结果请查询原下载任务')
        return self.get(control_id)

    def queued_downloads(self,limit=100,after=None,*,node=None):
        with self.connect() as db:
            rows=db.execute("SELECT t.id,t.created_at FROM tasks t JOIN download_tasks d ON d.task_id=t.id WHERE t.action=? AND t.status='queued' AND (? IS NULL OR d.node_id=?) AND (? IS NULL OR (t.created_at,t.id)>(?,?)) ORDER BY t.created_at,t.id LIMIT ?",(ACTION,node,node,None if after is None else after[0],None if after is None else after[0],None if after is None else after[1],limit)).fetchall()
            return [dict(row) for row in rows]

    def pending_downloads(self,limit=100,*,node=None):
        with self.connect() as db:return [row['id'] for row in db.execute("SELECT t.id FROM tasks t JOIN download_tasks d ON d.task_id=t.id WHERE (t.status='needs_attention' OR (t.status='paused' AND (d.command='cancel' OR (d.command='pause' AND d.command_ack=0)))) AND d.dispatched=1 AND (? IS NULL OR d.node_id=?) ORDER BY t.created_at,t.id LIMIT ?",(node,node,limit))]

    def ack_download_signal(self,task_id,command_id):
        with self.connect(write=True) as db:db.execute('UPDATE download_tasks SET command_ack=1 WHERE task_id=? AND command_id=?',(task_id,command_id))

    def record_download_close(self,task_id):
        with self.connect(write=True) as db:
            record=self._record(db,task_id);task=db.execute('SELECT status FROM tasks WHERE id=?',(task_id,)).fetchone()
            if not record['dispatched'] or record['command']!='cancel' or task['status'] in TERMINAL:raise ValueError('原下载不在等待节点关闭阶段')
            self.require_locks(db,task_id,record['spec']);params=dict(record['spec']['request'],expected_boot=record['spec']['expected_boot'],request_sha256=record['spec']['request_sha256'])
            request=dict(version=1,id=uuid.uuid4().hex,method='download.close',params=params)
            db.execute('INSERT OR REPLACE INTO task_checkpoints VALUES (?,?,?)',(task_id,'download-close-intent',canonical(dict(method='download.close',request_sha256=record['spec']['request_sha256'],started_at=time.time()))))
        return request

    def confirm_download_close(self,task_id,report):
        with self.connect(write=True) as db:
            record=self._record(db,task_id);value=validate_download_report(report,record['spec']);task=db.execute('SELECT status FROM tasks WHERE id=?',(task_id,)).fetchone()
            if task['status']=='cancelled' and record['report']==value:return
            intent=db.execute("SELECT payload FROM task_checkpoints WHERE task_id=? AND name='download-close-intent'",(task_id,)).fetchone()
            if task['status'] in TERMINAL or not record['dispatched'] or record['command']!='cancel' or value['state'] not in ('cancelled','succeeded') or intent is None or json.loads(intent['payload'])['request_sha256']!=record['spec']['request_sha256']:raise ValueError('原节点关闭回执或意图尚未确认')
            self.require_locks(db,task_id,record['spec']);db.execute('UPDATE download_tasks SET report=? WHERE task_id=?',(canonical(value),task_id));db.execute("UPDATE tasks SET status='cancelled' WHERE id=?",(task_id,));self.result(db,task_id,value)
            self._event(db,task_id,'cancelled','节点已完成下载，按取消请求保留文件且未登记资产' if value['state']=='succeeded' else '原节点下载已关闭，保留已有文件；未登记资产')
            db.execute('DELETE FROM resource_locks WHERE task_id=?',(task_id,))

    def record_download_verify(self,task_id,authority):
        with self.connect(write=True) as db:
            record=self._record(db,task_id);task=db.execute('SELECT * FROM tasks WHERE id=?',(task_id,)).fetchone();self.authorize_attempt(task,record,authority)
            if task['status']!='verifying' or record['command'] is not None or record['report'] is None or record['report']['state']!='succeeded':raise ValueError('原下载尚不具备新鲜核验条件')
            self.require_locks(db,task_id,record['spec']);params={k:record['spec']['request'][k] for k in ('node_id','generation','task_id','action_id')};params.update(request_sha256=record['spec']['request_sha256'],expected_boot=record['spec']['expected_boot'])
            request=dict(version=1,id=uuid.uuid4().hex,method='download.verify',params=params)
            db.execute('INSERT OR REPLACE INTO task_checkpoints VALUES (?,?,?)',(task_id,'download-verify-intent',canonical(dict(request=request,started_at=time.time()))))
        self.authorize_attempt(task,record,authority)
        return request

    def register_download(self,task_id,verification,received_at,authority):
        # 先等待读者退出再核权，避免COMMIT等待跨过最后授权/观察窗口。
        with self.connect(write=True,exclusive=True) as db:
            record=self._record(db,task_id);value=validate_download_report(verification,record['spec'],verification=True);task=db.execute('SELECT * FROM tasks WHERE id=?',(task_id,)).fetchone()
            existing=db.execute('SELECT verification FROM download_assets WHERE task_id=?',(task_id,)).fetchone()
            if existing is not None:
                if existing['verification']!=canonical(value):raise ValueError('原下载资产已绑定不同核验')
            else:
                self.authorize_attempt(task,record,authority);self.validate_plan(db,task['actor'],json.loads(task['payload']),record['plan'],fresh=False);self.require_locks(db,task_id,record['spec'])
                intent=db.execute("SELECT payload FROM task_checkpoints WHERE task_id=? AND name='download-verify-intent'",(task_id,)).fetchone()
                if task['status']!='verifying' or record['command'] is not None or record['report'] is None or record['report']['state']!='succeeded' or record['report']['report_revision']!=value['report_revision'] or canonical(record['report']['receipt'])!=canonical(value['receipt']) or intent is None or type(received_at) not in (int,float) or not math.isfinite(received_at) or not 0<=time.time()-received_at<=CONFIRM_SECONDS:raise ValueError('新鲜完整核验、取消意图或原下载状态已变化')
                request=json.loads(intent['payload'])['request']
                if request['method']!='download.verify' or request['params']['request_sha256']!=record['spec']['request_sha256'] or request['params']['expected_boot']!=value['boot_id']:raise ValueError('资产核验不是原固定请求')
                registered=time.time();summary=self._asset_summary(task_id,record['plan'],value,registered)
                db.execute('INSERT INTO download_assets(task_id,verification,registered_at,summary) VALUES (?,?,?,?)',(task_id,canonical(value),registered,canonical(summary)));db.execute("UPDATE tasks SET status='succeeded' WHERE id=?",(task_id,));self.result(db,task_id,record['report'],task_id)
                self._event(db,task_id,'succeeded','原节点完整下载已重新核验并登记；未加载、部署或上线模型');db.execute('DELETE FROM resource_locks WHERE task_id=?',(task_id,))
        return self.asset(task_id)

    @staticmethod
    def _asset_summary(task_id,plan,value,registered_at):
        return dict(asset_id=task_id,node_id=plan['node_id'],root_id=plan['root_id'],source_revision=plan['manifest']['source_revision'],manifest_sha256=plan['manifest_sha256'],total_bytes=plan['total_bytes'],file_count=plan['file_count'],download_verified=True,deployable=False,verified_at=value['verified_at'],registered_at=registered_at)

    @staticmethod
    def _asset(row,*,detail):
        result=dict(seq=row['seq'],**json.loads(row['summary']))
        if detail:result.update(manifest=json.loads(row['plan'])['manifest'],receipt=json.loads(row['verification'])['receipt'])
        return result

    def asset(self,task_id):
        with self.connect() as db:
            row=db.execute('SELECT a.*,d.plan FROM download_assets a JOIN download_tasks d ON d.task_id=a.task_id WHERE a.task_id=?',(task_id,)).fetchone()
            if row is None:raise ValueError('已登记下载资产不存在')
            return self._asset(row,detail=True)

    def assets(self,limit=100,before=None):
        if type(limit) is not int or not 1<=limit<=200 or (before is not None and (type(before) is not int or before<1)):raise ValueError('下载资产分页范围无效')
        with self.connect() as db:
            rows=db.execute('SELECT seq,summary FROM download_assets WHERE (? IS NULL OR seq<?) ORDER BY seq DESC LIMIT ?',(before,before,limit)).fetchall()
            return [self._asset(row,detail=False) for row in rows]


class Downloads:
    def __init__(self,store,transport,authority):self.store=store;self.transport=transport;self.authority=authority

    def preview(self,actor,node_id,root_id,manifest,*,checked_at=None):
        text(actor,200);text(node_id,128);text(root_id,128);started=time.time() if checked_at is None else checked_at
        if type(started) not in (int,float) or not math.isfinite(started) or not 0<=time.time()-started<=CONFIRM_SECONDS:raise ValueError('下载预览确认时间无效或过期')
        started=float(started)
        authorized(self.authority,actor)
        with self.store.connect() as db:registry=self.store.registry(db)
        if registry['nodes'].get(node_id,{}).get('role')!='spark':raise ValueError('只能下载至已登记Spark节点')
        catalog=self.transport.catalog(node_id,write=True)
        if catalog['node_id']!=node_id or catalog['enabled'] is not True or root_id not in catalog['roots']:raise ValueError('下载根尚未登记或开启')
        validated=validate_download_manifest(manifest,allowed_hosts=catalog['allowed_hosts']);spec={k:catalog[k] for k in ('node_id','generation','expected_boot','policy_sha256','component_digest','transport_pin','allowed_hosts','reserve_bytes')};spec.update(root_id=root_id,root=catalog['roots'][root_id])
        plan=dict(version=1,actor=actor,node_id=node_id,root_id=root_id,manifest=validated['document'],manifest_sha256=validated['manifest_sha256'],total_bytes=validated['total_bytes'],file_count=validated['file_count'],reserve_bytes=spec['reserve_bytes'],available_bytes=None,deployable=False,registry_revision=registry['revision'],registry_sha256=sha(registry),spec=spec,checked_at=started,expires_at=started+CONFIRM_SECONDS)
        plan['plan_sha256']=sha(plan)
        with self.store.connect() as db:self.store.validate_plan(db,actor,{k:plan[k] for k in PAYLOAD},plan)
        authorized(self.authority,actor,spec['generation'])
        return json.loads(canonical(plan))

    def resume_preview(self,actor,task_id,*,checked_at=None):
        text(actor,200);text(task_id,128);started=time.time() if checked_at is None else checked_at
        if type(started) not in (int,float) or not math.isfinite(started) or not 0<=time.time()-started<=CONFIRM_SECONDS:raise ValueError('续传预览确认时间无效或过期')
        started=float(started)
        authorized(self.authority,actor)
        self.store.retry_finished_calls()
        with self.store.connect() as db:record=self.store.resume_ready(db,task_id,self.authority)
        spec=record['spec'];catalog=self.transport.catalog(spec['node_id'],write=True)
        if catalog['enabled'] is not True or any(catalog[k]!=spec[k] for k in ('node_id','generation','policy_sha256','component_digest','transport_pin','allowed_hosts','reserve_bytes')) or catalog['roots'].get(spec['root_id'])!=spec['root']:raise ValueError('原下载节点、根、来源策略或控制连接变化')
        report=None
        if record['dispatched']:
            response=self._reference(record,'download.status')
            if response['ok'] is not True:raise ValueError('原节点下载记录尚未确认')
            report=validate_download_report(response['result'],spec)
            if report['state']=='cancelled':raise ValueError('原节点下载已取消，不能续传')
        plan=dict(version=1,actor=actor,task_id=task_id,original_plan_sha256=record['plan']['plan_sha256'],request_sha256=spec['request_sha256'],node_id=spec['node_id'],root_id=spec['root_id'],generation=spec['generation'],expected_boot=catalog['expected_boot'],report_revision=None if report is None else report['report_revision'],command_id=record['command_id'],method='download.resume' if record['dispatched'] else 'download.run',dispatched=record['dispatched'],total_bytes=record['plan']['total_bytes'],committed_bytes=0 if report is None else report['committed_bytes'],node_state='not_started' if report is None else report['state'],checked_at=started,expires_at=started+CONFIRM_SECONDS)
        plan['plan_sha256']=sha(plan)
        with self.store.connect() as db:
            current=self.store.resume_ready(db,task_id,self.authority);self.store.validate_resume_plan(db,actor,{k:plan[k] for k in RESUME_PAYLOAD},plan,current,self.authority,admission=True)
        return json.loads(canonical(plan))

    def _exchange(self,request,spec,**kwargs):return self.transport.exchange(spec['node_id'],request,spec,**kwargs)

    def _reference(self,record,method,**extra):
        spec=record['spec'];params={k:spec['request'][k] for k in ('node_id','generation','task_id','action_id')};params.update(request_sha256=spec['request_sha256'],**extra)
        return self._exchange(dict(version=1,id=uuid.uuid4().hex,method=method,params=params),spec)

    def _close(self,task_id):
        record=self.store.download(task_id);request=self.store.record_download_close(task_id);response=self._exchange(request,record['spec'])
        if response['ok'] is not True:return False
        self.store.confirm_download_close(task_id,response['result']);return True

    def _verify(self,task_id,*,stopping=None,poll_interval=1.):
        record=self.store.download(task_id);request=self.store.record_download_verify(task_id,self.authority);task=self.store.get(task_id);done=threading.Event();stop=threading.Event();outcome=[]
        def invoke():
            try:
                response=self._exchange(request,record['spec'],cancel_event=stop);outcome.append((response,time.time()))
            except Exception:outcome.append(None)
            finally:done.set()
        thread=threading.Thread(target=invoke,name='download-verify');thread.start()
        try:
            while not done.wait(poll_interval):
                if self.store.get(task_id)['status'] in TERMINAL:stop.set();continue
                interrupted=stopping is not None and stopping.is_set()
                try:self.store.authorize_attempt(task,record,self.authority)
                except Exception:interrupted=True
                if interrupted:self.store.attention_download(task_id,pause=True)
                if self.store.download(task_id)['command'] is not None:
                    try:self._signal(task_id)
                    except Exception:self.store.attention_download(task_id)
                    stop.set()
            if self.store.get(task_id)['status'] in TERMINAL:return
            if (stopping is not None and stopping.is_set()) or self.store.download(task_id)['command'] is not None or outcome[0] is None or outcome[0][0]['ok'] is not True:raise ValueError('原节点新鲜核验尚未确认')
            self.store.register_download(task_id,outcome[0][0]['result'],outcome[0][1],self.authority)
        finally:
            stop.set();thread.join()

    def _attention_or_close(self,task_id):
        self.store.attention_download(task_id)
        if self.store.get(task_id)['status'] not in TERMINAL and self.store.download(task_id)['command']=='cancel':
            try:self._close(task_id)
            except Exception:pass

    def _signal(self,task_id,*,owned_call=None):
        record=self.store.download(task_id)
        if owned_call is not None and (not record['call_active'] or record['call_id']!=owned_call):return False
        if record['command'] is None:return False
        if record['command']=='pause' and record['command_ack']:
            response=self._reference(record,'download.status')
            if response['ok'] is True:self.store.save_download_report(task_id,response['result'],observed_only=True,owned_call=owned_call)
            return False
        if record['command']=='cancel':
            try:
                if self._close(task_id):return True
            except Exception:pass
        response=self._reference(record,'download.signal',command=record['command'])
        if response['ok'] is True:
            self.store.save_download_report(task_id,response['result'],observed_only=True,owned_call=owned_call);self.store.ack_download_signal(task_id,record['command_id'])
        return False

    def reconcile(self,task_id,*,stopping=None,poll_interval=1.,owned_call=None):
        self.store.retry_finished_calls()
        record=self.store.download(task_id)
        if self.store.get(task_id)['status'] in TERMINAL:return
        if record['call_active'] and owned_call!=record['call_id']:
            if record['command'] is not None:
                try:self._signal(task_id,owned_call=record['call_id'])
                except Exception:self.store.attention_download(task_id,owned_call=record['call_id'])
            return
        acquired=None if owned_call==record['call_id'] and record['call_active'] else self.store.claim_reconcile_call(task_id)
        if acquired is None and not record['call_active']:return
        try:self._reconcile(task_id,stopping=stopping,poll_interval=poll_interval)
        finally:
            if acquired is not None:self.store.finish_download_call(task_id,acquired)

    def _reconcile(self,task_id,*,stopping=None,poll_interval=1.):
        if self.store.get(task_id)['status'] in TERMINAL:return
        record=self.store.download(task_id)
        if not record['dispatched']:return
        try:
            task=self.store.get(task_id)
            try:self.store.authorize_attempt(task,record,self.authority)
            except Exception:
                self.store.attention_download(task_id,pause=True);record=self.store.download(task_id)
            if record['command'] is not None:
                if not self._signal(task_id):self.store.attention_download(task_id)
                return
            response=self._reference(record,'download.status')
            if response['ok'] is not True:raise ValueError('原节点下载状态未知')
            self.store.save_download_report(task_id,response['result'],observed_only=True)
            if response['result']['state']=='succeeded':self._verify(task_id,stopping=stopping,poll_interval=poll_interval)
        except Exception:self._attention_or_close(task_id)

    def run(self,task_id,*,poll_interval=1.,stopping=None):
        if self.store.get(task_id)['status']!='queued':return
        task=self.store.get(task_id);record=self.store.download(task_id)
        try:
            with self.store.connect() as db:self.store.validate_attempt(db,task,record,self.authority)
        except Exception:
            if record['resume'] is not None:self.store.attention_download(task_id)
            else:self.store.fail_if_queued(task_id,'下载受理检查已失效，未发送节点请求')
            return
        try:self.store.claim_download(task_id,self.authority)
        except ValueError:return
        try:record=self.store.begin_download(task_id,self.authority)
        except Exception:
            current=self.store.download(task_id);self.store.finish_download_call(task_id,current['call_id']);self.store.attention_download(task_id);return
        method='download.run' if record['resume'] is None else record['resume']['plan']['method'];params=dict(record['spec']['request'],expected_boot=record['spec']['expected_boot'])
        if method=='download.resume':params['expected_report_revision']=record['spec']['resume_report_revision']
        done=threading.Event();stop=threading.Event();outcome=[];request=dict(version=1,id=record['call_id'],method=method,params=params)
        def invoke():
            try:outcome.append(self._exchange(request,record['spec'],cancel_event=stop))
            except Exception:outcome.append(None)
            finally:done.set()
        thread=threading.Thread(target=invoke,name='download-call')
        try:
            thread.start()
            while not done.wait(poll_interval):
                if self.store.get(task_id)['status'] in TERMINAL:
                    stop.set();continue
                shutting_down=stopping is not None and stopping.is_set()
                revoked=False
                try:self.store.authorize_attempt(task,record,self.authority)
                except Exception:
                    revoked=True;self.store.attention_download(task_id,pause=True)
                if shutting_down:self.store.attention_download(task_id,pause=True)
                try:
                    if self.store.download(task_id)['command'] is not None:
                        if self._signal(task_id):stop.set()
                    else:
                        response=self._reference(record,'download.status')
                        if response['ok'] is True:self.store.save_download_report(task_id,response['result'])
                except Exception:self.store.attention_download(task_id)
                if shutting_down or revoked:stop.set()
            if stopping is not None and stopping.is_set():self.store.attention_download(task_id);return
            if self.store.get(task_id)['status'] in TERMINAL:return
            if outcome[0] is None or outcome[0]['ok'] is not True:self.reconcile(task_id,stopping=stopping,poll_interval=poll_interval,owned_call=record['call_id']);return
            self.store.save_download_report(task_id,outcome[0]['result'])
            command=self.store.download(task_id)['command']
            if command=='cancel' or (command=='pause' and outcome[0]['result']['state']!='paused'):self.reconcile(task_id,stopping=stopping,poll_interval=poll_interval,owned_call=record['call_id'])
            elif outcome[0]['result']['state']=='succeeded':self._verify(task_id,stopping=stopping,poll_interval=poll_interval)
        except Exception:self._attention_or_close(task_id)
        finally:
            stop.set()
            if thread.ident is not None:thread.join()
            self.store.finish_download_call(task_id,record['call_id'])
