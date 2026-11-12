"""已登记配方的完整文件摘要任务；本地基线不等于官方来源认证。"""
import hashlib
import json
import re
import sqlite3
import time
import uuid

from core.database import canonical
from core.model_sources import digest
from .recipes import RecipeStore, SCHEMA as RECIPE_SCHEMA, fields, positive, text
from .store import TaskStore, TERMINAL

SCHEMA = '''
CREATE TABLE IF NOT EXISTS weight_check_refs(task_id TEXT PRIMARY KEY REFERENCES tasks(id),
 recipe_id TEXT NOT NULL,recipe_revision INTEGER NOT NULL,source_id TEXT NOT NULL,source_revision INTEGER NOT NULL,
 FOREIGN KEY(recipe_id,recipe_revision) REFERENCES recipe_revisions(recipe_id,revision),
 FOREIGN KEY(source_id,source_revision) REFERENCES model_source_revisions(source_id,revision));
CREATE TABLE IF NOT EXISTS weight_baselines(task_id TEXT PRIMARY KEY REFERENCES weight_check_refs(task_id),
 payload TEXT NOT NULL,created_at REAL NOT NULL);
'''


def sha(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def check_payload(payload):
    fields(payload, ('recipe_id', 'revision', 'plan_sha256'), ('baseline_task_id',))
    text(payload['recipe_id'], 128); positive(payload['revision'])
    if not digest(payload['plan_sha256']): raise ValueError('权重预览指纹无效')
    if 'baseline_task_id' in payload: text(payload['baseline_task_id'], 128)


def expected_source(member):
    return {**{key: member[key] for key in ('container_id', 'image_id', 'container_config_sha256')},
            'model_config_sha256': member['model']['config_sha256'],
            'model_config_file_identity': member['model']['file_identity']}


def validate_manifest(value, expected):
    fields(value, ('version', 'format', 'source', 'index', 'files', 'total_bytes', 'weights_verified', 'trusted_source', 'manifest_sha256'))
    if type(value['version']) is not int or value['version'] != 1 or value['weights_verified'] is not False or value['trusted_source'] is not False or canonical(value['source']) != canonical(expected):
        raise ValueError('权重清单来源或验证声明不符')
    if value['manifest_sha256'] != sha({key: item for key, item in value.items() if key != 'manifest_sha256'}):
        raise ValueError('权重清单摘要不符')
    files = value['files']
    if not isinstance(files, list) or not 1 <= len(files) <= 4096: raise ValueError('权重文件数量无效')
    names = set()
    for item in files:
        fields(item, ('name', 'size', 'identity'))
        if not isinstance(item['name'], str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,190}\.safetensors', item['name']) or item['name'] in names:
            raise ValueError('权重文件名或重复成员无效')
        names.add(item['name'])
        identity = item['identity']; fields(identity, ('device', 'inode', 'size', 'mtime_ns', 'ctime_ns'))
        if any(type(v) is not int or v < 0 for v in identity.values()) or type(item['size']) is not int or not 0 < item['size'] <= 2**63-1 or identity['size'] != item['size']:
            raise ValueError('权重文件身份或大小无效')
    if type(value['total_bytes']) is not int or value['total_bytes'] != sum(item['size'] for item in files): raise ValueError('权重总字节数不符')
    index = value['index']
    if index is None:
        if value['format'] != 'safetensors_single' or len(files) != 1: raise ValueError('单文件权重格式不符')
    else:
        fields(index, ('name', 'sha256', 'identity', 'tensor_count'))
        if value['format'] != 'safetensors_sharded' or index['name'] != 'model.safetensors.index.json' or not digest(index['sha256']) or type(index['tensor_count']) is not int or not 1 <= index['tensor_count'] <= 1000000:
            raise ValueError('权重索引格式无效')
        fields(index['identity'], ('device', 'inode', 'size', 'mtime_ns', 'ctime_ns'))
        if any(type(v) is not int or v < 0 for v in index['identity'].values()) or not 0 < index['identity']['size'] <= 16*1024*1024:
            raise ValueError('权重索引身份无效')
    return value


def validate_hash(value, manifest, index):
    fields(value, ('manifest_sha256', 'file_index', 'file', 'sha256', 'bytes_hashed', 'trusted_source', 'cache_advice_used'))
    if value['manifest_sha256'] != manifest['manifest_sha256'] or type(value['file_index']) is not int or value['file_index'] != index or canonical(value['file']) != canonical(manifest['files'][index]) or not digest(value['sha256']) or type(value['bytes_hashed']) is not int or value['bytes_hashed'] != manifest['files'][index]['size'] or value['trusted_source'] is not False or type(value['cache_advice_used']) is not bool:
        raise ValueError('文件摘要回执与完整读取计划不符')


class FileCheckStore(TaskStore):
    def __init__(self, path):
        super().__init__(path)
        with self.connect() as db: db.executescript(RECIPE_SCHEMA + SCHEMA)

    def submit_check(self, actor, key, payload, plan):
        text(actor, 200); text(key, 200); check_payload(payload); encoded = canonical(payload)
        with self.connect(write=True) as db:
            self.reject_recovery_key(db, actor, key)
            prior = db.execute('SELECT * FROM tasks WHERE actor=? AND idem_key=?', (actor, key)).fetchone()
            if prior is not None:
                if prior['action'] != 'verify_model_files' or prior['payload'] != encoded: raise ValueError('幂等键已被不同请求使用')
                task_id = prior['id']
            else:
                withdrawn = db.execute('SELECT action,payload FROM submission_withdrawals WHERE actor=? AND idem_key=?', (actor, key)).fetchone()
                if withdrawn is not None:
                    if withdrawn['action'] != 'verify_model_files' or withdrawn['payload'] != encoded: raise ValueError('幂等键已被不同请求使用')
                    raise ValueError('本次提交已撤销，请创建新请求')
                if plan['plan_sha256'] != sha({k:v for k,v in plan.items() if k != 'plan_sha256'}) or payload['plan_sha256'] != plan['plan_sha256'] or payload['recipe_id'] != plan['recipe_id'] or payload['revision'] != plan['revision'] or payload.get('baseline_task_id') != plan['baseline_task_id']:
                    raise ValueError('权重任务与预览计划不符')
                recipe = RecipeStore._read(db, payload['recipe_id'], payload['revision'])
                row = db.execute('SELECT MAX(revision) FROM registry_revisions').fetchone()
                if row[0] != plan['catalog_revision'] or recipe['source']['registry_revision'] != plan['catalog_revision']:
                    raise ValueError('登记目录已变化，请重新预览文件校验')
                if any(recipe[k] != plan[k] for k in ('source_id', 'source_revision', 'service_id')) or recipe['source']['fingerprint'] != plan['source_fingerprint']:
                    raise ValueError('配方来源与文件计划不符')
                task_id = uuid.uuid4().hex
                db.execute('INSERT INTO tasks VALUES (?,?,?,?,?,?,?)', (task_id,actor,key,'verify_model_files',encoded,'queued',time.time()))
                db.execute('INSERT INTO weight_check_refs VALUES (?,?,?,?,?)', (task_id,recipe['id'],recipe['revision'],recipe['source_id'],recipe['source_revision']))
                db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)', (task_id,'weight-plan',canonical(plan)))
                self._event(db, task_id, 'queued', '完整文件校验已受理；不加载模型或改变部署')
        return self.get(task_id)

    def baseline(self, task_id):
        text(task_id, 128)
        with self.connect() as db:
            row = db.execute("SELECT b.payload FROM weight_baselines b JOIN tasks t ON t.id=b.task_id WHERE b.task_id=? AND t.status='succeeded'", (task_id,)).fetchone()
            if row is None: raise ValueError('完整校验基线不存在')
            return json.loads(row['payload'])

    def baselines(self, recipe_id, revision):
        with self.connect() as db:
            recipe = RecipeStore._read(db, text(recipe_id, 128), positive(revision))
            rows = db.execute("SELECT b.task_id,b.payload FROM weight_baselines b JOIN weight_check_refs r ON r.task_id=b.task_id JOIN tasks t ON t.id=b.task_id WHERE r.source_id=? AND r.source_revision=? AND t.status='succeeded' ORDER BY b.created_at DESC,b.task_id DESC LIMIT 50",
                              (recipe['source_id'], recipe['source_revision'])).fetchall()
            keys = ('source_id', 'source_revision', 'source_fingerprint', 'mode', 'total_bytes', 'completed_at', 'complete', 'trusted_source', 'matches_baseline')
            result = []
            for row in rows:
                payload = json.loads(row['payload'])
                result.append(dict({key: payload[key] for key in keys}, task_id=row['task_id']))
            return result

    def complete_check(self, task_id, result):
        with self.connect(write=True) as db:
            task = db.execute('SELECT action,status FROM tasks WHERE id=?', (task_id,)).fetchone()
            if task is None or task['action'] != 'verify_model_files' or task['status'] != 'verifying': raise ValueError('文件校验不在可完成阶段')
            if db.execute('SELECT 1 FROM cancel_requests WHERE task_id=?', (task_id,)).fetchone(): return False
            plan = json.loads(db.execute("SELECT payload FROM task_checkpoints WHERE task_id=? AND name='weight-plan'", (task_id,)).fetchone()[0])
            if result['complete'] is not True or result['trusted_source'] is not False or result['matches_baseline'] is False or result['plan_sha256'] != plan['plan_sha256'] or set(result['nodes']) != set(plan['nodes']):
                raise ValueError('文件校验结果不完整')
            for node, spec in plan['nodes'].items():
                records = result['nodes'][node]
                if len(records) != len(spec['manifest']['files']): raise ValueError('文件校验缺少分片')
                for index, record in enumerate(records): validate_hash(record, spec['manifest'], index)
            if canonical(result['indexes']) != canonical({node:spec['manifest']['index'] for node,spec in plan['nodes'].items()}):
                raise ValueError('文件索引回执与完整读取计划不符')
            db.execute('INSERT INTO weight_baselines VALUES (?,?,?)', (task_id,canonical(result),time.time()))
            db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)', (task_id,'weight-result',canonical(result)))
            db.execute("UPDATE tasks SET status='succeeded' WHERE id=?", (task_id,))
            db.execute('DELETE FROM resource_locks WHERE task_id=?', (task_id,))
            self._event(db, task_id, 'succeeded', '完整文件摘要已持久保存；仅代表本地基线，不是官方真实性或部署兼容认证')
            return True

    def finish_check(self, task_id, status, message, result=None):
        if status not in ('failed', 'cancelled', 'needs_attention'): raise ValueError('文件校验结束状态无效')
        with self.connect(write=True) as db:
            task = db.execute('SELECT action,status FROM tasks WHERE id=?', (task_id,)).fetchone()
            if task is None or task['action'] != 'verify_model_files' or task['status'] in TERMINAL: raise ValueError('文件校验不在活动阶段')
            if status == 'cancelled' and not db.execute('SELECT 1 FROM cancel_requests WHERE task_id=?', (task_id,)).fetchone(): raise ValueError('文件校验没有取消请求')
            if result is not None: db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)', (task_id,'weight-result',canonical(result)))
            db.execute('UPDATE tasks SET status=? WHERE id=?', (status,task_id))
            if status in TERMINAL: db.execute('DELETE FROM resource_locks WHERE task_id=?', (task_id,))
            self._event(db, task_id, status, message)


class ModelFileChecks:
    def __init__(self, store, recipes, registry, fleet, source_loader):
        self.store, self.recipes, self.registry, self.fleet, self.source_loader = store, recipes, registry, fleet, source_loader

    def preview(self, recipe_id, revision, baseline_task_id=None):
        recipe = self.recipes.get_recipe(recipe_id, revision); source = recipe['source']
        if self.source_loader(recipe['service_id'], source['registry_revision'])['fingerprint'] != source['fingerprint']:
            raise ValueError('部署来源已变化，请先更新配方来源')
        if baseline_task_id is not None:
            baseline = self.store.baseline(baseline_task_id)
            if any(baseline[key] != recipe[key] for key in ('source_id', 'source_revision')) or baseline['source_fingerprint'] != source['fingerprint']:
                raise ValueError('对比基线不属于相同部署来源')
        nodes = {}
        for node, member in sorted(source['members'].items()):
            expected = expected_source(member)
            transport_pin = self.fleet.weight_identity(node)
            manifest = validate_manifest(self.fleet.weight_manifest(node,member['binding'],expected,transport_pin=transport_pin),expected)
            nodes[node] = {'binding':member['binding'],'expected':expected,'manifest':manifest,'transport_pin':transport_pin}
        if self.registry.get()['revision'] != source['registry_revision']: raise ValueError('采集期间登记目录已变化')
        plan = {'version':1,'recipe_id':recipe_id,'revision':revision,'source_id':recipe['source_id'],
                'source_revision':recipe['source_revision'],'service_id':recipe['service_id'],
                'source_fingerprint':source['fingerprint'],'catalog_revision':source['registry_revision'],
                'mode':'compare' if baseline_task_id is not None else 'capture','baseline_task_id':baseline_task_id,
                'nodes':nodes,'total_bytes':sum(value['manifest']['total_bytes'] for value in nodes.values()),'trusted_source':False}
        return dict(plan,plan_sha256=sha(plan))

    @staticmethod
    def request_id(task_id, node, index):
        return sha({'task_id':task_id,'node_id':node,'file_index':index})

    def idle(self, task_id, plan):
        # 固定原连接并关闭全部预定请求；全局空闲不能阻止尚未到达的调用。
        try:
            return all(self.fleet.weight_settle(node,self.request_id(task_id,node,index),transport_pin=spec['transport_pin']) is False
                       for node,spec in plan['nodes'].items() for index in range(len(spec['manifest']['files'])))
        except ValueError: return False

    def stop(self, task_id, plan, message):
        if not self.idle(task_id, plan):
            self.store.finish_check(task_id,'needs_attention','远端文件读取尚未确认结束，保留资源锁；'+message)
        elif self.store.cancel_requested(task_id):
            self.store.finish_check(task_id,'cancelled','当前文件读取已结束，校验已取消，没有发布完整基线')
        else: self.store.finish_check(task_id,'failed',message)

    def reconcile(self):
        # 中断任务只核对读取状态，不自动重读，也不将部分摘要升级为完整基线。
        cursor = None
        while True:
            tasks = self.store.list(200,status='needs_attention',after=cursor)
            if not tasks: break
            for task in tasks:
                if task['action'] == 'verify_model_files':
                    plan = self.store.checkpoints(task['id'])['weight-plan']
                    if self.idle(task['id'],plan): self.stop(task['id'],plan,'文件校验中断，未发布完整基线，请重新预览后提交')
            cursor = (tasks[-1]['created_at'],tasks[-1]['id'])

    @staticmethod
    def content_record(result):
        return {node:{'index_sha256':result['indexes'][node]['sha256'] if result['indexes'][node] is not None else None,
                      'files':[{'name':item['file']['name'],'size':item['bytes_hashed'],'sha256':item['sha256']} for item in records]}
                for node,records in result['nodes'].items()}

    def run(self, task_id):
        task = self.store.get(task_id)
        if task['action'] != 'verify_model_files' or task['status'] != 'queued': return
        plan = self.store.checkpoints(task_id)['weight-plan']
        try: self.store.claim(task_id,['node:'+node for node in plan['nodes']]+['source:'+plan['source_id']])
        except ValueError: return
        try:
            if self.store.cancel_requested(task_id): self.stop(task_id,plan,'执行前取消'); return
            fresh = self.preview(plan['recipe_id'],plan['revision'],plan['baseline_task_id'])
            if fresh['plan_sha256'] != plan['plan_sha256']: raise ValueError('执行前文件清单变化，请重新预览')
            self.store.transition(task_id,'running','顺序读取完整权重；取消在当前文件结束后生效')
            records = {}; completed = 0
            for node,spec in plan['nodes'].items():
                records[node] = []
                for index,file in enumerate(spec['manifest']['files']):
                    if self.store.cancel_requested(task_id): self.stop(task_id,plan,'文件边界取消'); return
                    self.store.progress(task_id,'读取 '+node+' / '+file['name']+'；已完成 '+str(completed)+' / '+str(plan['total_bytes'])+' 字节')
                    value = self.fleet.weight_hash(node,spec['binding'],spec['expected'],spec['manifest']['manifest_sha256'],index,
                                                   self.request_id(task_id,node,index),transport_pin=spec['transport_pin'])
                    validate_hash(value,spec['manifest'],index); records[node].append(value); completed += value['bytes_hashed']
                    self.store.checkpoint(task_id,'weight-file:'+node+':'+str(index),value)
                    if self.store.cancel_requested(task_id): self.stop(task_id,plan,'当前文件已完成'); return
            self.store.transition(task_id,'verifying','完整读取结束，重新核对来源和目录成员')
            if self.preview(plan['recipe_id'],plan['revision'],plan['baseline_task_id'])['plan_sha256'] != plan['plan_sha256']:
                raise ValueError('读取期间完整文件清单或来源发生变化')
            result = {key:plan[key] for key in ('plan_sha256','recipe_id','revision','source_id','source_revision','source_fingerprint','mode','baseline_task_id','total_bytes')}
            result.update(version=1,complete=True,trusted_source=False,matches_baseline=None,nodes=records,completed_at=time.time())
            result['indexes'] = {node:spec['manifest']['index'] for node,spec in plan['nodes'].items()}
            if plan['baseline_task_id'] is not None:
                baseline = self.store.baseline(plan['baseline_task_id'])
                result['matches_baseline'] = self.content_record(result) == self.content_record(baseline)
                if not result['matches_baseline']:
                    self.store.finish_check(task_id,'failed','文件内容与指定本地基线不一致，原基线保持不变',result); return
            if not self.store.complete_check(task_id,result): self.stop(task_id,plan,'完成前取消')
        except (ValueError, OSError, sqlite3.Error):
            self.stop(task_id,plan,'文件摘要、来源核对或持久回执未完成，没有发布完整基线')
