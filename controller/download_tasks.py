"""下载计划与原节点请求原子受理；远端文件始终留在登记节点。"""
import hashlib
import json
import math
import re
import time
import uuid

from core.database import canonical
from core.downloads import MAX_MANIFEST_BYTES, validate_download_manifest, validate_download_policy
from core.registry import RegistryStore
from .recipes import fields, text
from .store import TaskStore

ACTION='download_model'
CONFIRM_SECONDS=120
SCHEMA='''CREATE TABLE IF NOT EXISTS download_tasks(
task_id TEXT PRIMARY KEY REFERENCES tasks(id),plan TEXT NOT NULL,spec TEXT NOT NULL,
command TEXT,dispatched INTEGER NOT NULL DEFAULT 0,report TEXT);'''
PAYLOAD=('node_id','root_id','manifest','checked_at','plan_sha256')
SPEC=('node_id','generation','expected_boot','policy_sha256','component_digest','transport_pin','root_id','root','allowed_hosts','reserve_bytes')
PLAN=('version','actor','node_id','root_id','manifest','manifest_sha256','total_bytes','file_count','reserve_bytes',
      'available_bytes','deployable','registry_revision','registry_sha256','spec','checked_at','expires_at','plan_sha256')


def sha(value):return hashlib.sha256(canonical(value).encode()).hexdigest()


def digest(value):return isinstance(value,str) and re.fullmatch(r'[0-9a-f]{64}',value) is not None


def check_payload(payload):
    fields(payload,PAYLOAD);text(payload['node_id'],128);text(payload['root_id'],128)
    if type(payload['checked_at']) not in (int,float) or not math.isfinite(payload['checked_at']) or not digest(payload['plan_sha256']):raise ValueError('下载确认时间或计划摘要无效')
    if len(canonical(payload).encode())>MAX_MANIFEST_BYTES+4096:raise ValueError('下载提交超过完整清单预算')


def authorized(authority,actor,generation=None):
    state=authority(actor)
    if not isinstance(state,dict) or state.get('role')!='admin' or state.get('read_only') is not False or state.get('downloads') is not True or (generation is not None and state.get('generation')!=generation):raise ValueError('下载管理员权限、独立开关或控制代际变化')
    return state


class DownloadStore(TaskStore):
    def __init__(self,path):
        super().__init__(path);RegistryStore(path)
        with self.connect() as db:db.executescript(SCHEMA)

    @staticmethod
    def registry(db):
        row=db.execute('SELECT payload FROM registry_revisions ORDER BY revision DESC LIMIT 1').fetchone()
        if row is None:raise ValueError('下载前须登记节点')
        return json.loads(row['payload'])

    @staticmethod
    def validate_plan(db,actor,payload,plan,*,fresh=True):
        check_payload(payload);fields(plan,PLAN);fields(plan['spec'],SPEC);spec=plan['spec']
        if type(plan['version']) is not int or plan['version']!=1 or plan['actor']!=actor or plan['plan_sha256']!=sha({k:v for k,v in plan.items() if k!='plan_sha256'}) or canonical({k:plan[k] for k in PAYLOAD})!=canonical(payload):raise ValueError('下载原计划、身份或确认摘要不符')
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
        return dict(row,plan=json.loads(row['plan']),spec=json.loads(row['spec']),dispatched=bool(row['dispatched']),report=json.loads(row['report']) if row['report'] is not None else None)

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
                db.execute('INSERT INTO download_tasks(task_id,plan,spec) VALUES (?,?,?)',(task_id,canonical(plan),canonical(spec)))
                db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(task_id,'download-plan',canonical(dict(plan_sha256=plan['plan_sha256'],node_id=plan['node_id'],root_id=plan['root_id'],manifest_sha256=plan['manifest_sha256'],total_bytes=plan['total_bytes'],request_sha256=spec['request_sha256']))))
                self._event(db,task_id,'queued','下载任务已持久受理；尚未创建节点目录或下载文件')
        return self.get(task_id)

    def claim_download(self,task_id,authority):
        with self.connect(write=True) as db:
            task=db.execute('SELECT * FROM tasks WHERE id=?',(task_id,)).fetchone();record=self._record(db,task_id)
            if task is None or task['action']!=ACTION or task['status']!='queued' or record['command'] is not None or record['dispatched']:raise ValueError('下载任务不在原排队阶段')
            authorized(authority,task['actor'],record['spec']['generation']);self.validate_plan(db,task['actor'],json.loads(task['payload']),record['plan'])
            resources=self.resources(record['spec'])
            if db.execute('SELECT 1 FROM resource_locks WHERE task_id=?',(task_id,)).fetchone():raise ValueError('排队下载存在未知原锁')
            for resource in sorted(resources):
                if db.execute('SELECT 1 FROM resource_locks WHERE resource=?',(resource,)).fetchone():raise ValueError('下载资源操作冲突：'+resource)
            db.executemany('INSERT INTO resource_locks VALUES (?,?)',[(resource,task_id) for resource in sorted(resources)])
            db.execute("UPDATE tasks SET status='checking' WHERE id=?",(task_id,));self._event(db,task_id,'checking','已取得原节点和独立下载根锁')

    def begin_download(self,task_id,authority):
        with self.connect(write=True) as db:
            task=db.execute('SELECT * FROM tasks WHERE id=?',(task_id,)).fetchone();record=self._record(db,task_id)
            if task is None or task['action']!=ACTION or task['status']!='checking' or record['command'] is not None or record['dispatched']:raise ValueError('下载不在首次发送前检查阶段')
            self.require_locks(db,task_id,record['spec']);authorized(authority,task['actor'],record['spec']['generation']);self.validate_plan(db,task['actor'],json.loads(task['payload']),record['plan'])
            db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(task_id,'download-intent',canonical(dict(action_id=record['spec']['request']['action_id'],request_sha256=record['spec']['request_sha256'],method='download.run',started_at=time.time()))))
            db.execute('UPDATE download_tasks SET dispatched=1 WHERE task_id=?',(task_id,));db.execute("UPDATE tasks SET status='running' WHERE id=?",(task_id,));self._event(db,task_id,'running','原节点下载意图已持久，等待节点受理和进度')
        authorized(authority,task['actor'],record['spec']['generation'])
        return self.download(task_id)


class Downloads:
    def __init__(self,store,transport,authority):self.store=store;self.transport=transport;self.authority=authority

    def preview(self,actor,node_id,root_id,manifest,*,checked_at=None):
        text(actor,200);text(node_id,128);text(root_id,128);started=time.time() if checked_at is None else checked_at
        if type(started) not in (int,float) or not math.isfinite(started) or not 0<=time.time()-started<=CONFIRM_SECONDS:raise ValueError('下载预览确认时间无效或过期')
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
