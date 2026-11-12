"""绑定配方、完整基线与固定节点的持久平台证据检查。"""
import json
import math
import time
import uuid

from core.database import canonical
from core.model_sources import digest
from core.recipe_platform import RULES_VERSION, assess_platform, validate_runtime
from .file_checks import FileCheckStore, expected_source, sha, validate_hash, validate_manifest
from .recipes import RecipeStore, fields, positive, text
from .store import TERMINAL

SCHEMA='''
CREATE TABLE IF NOT EXISTS recipe_assessment_refs(task_id TEXT PRIMARY KEY REFERENCES tasks(id),
 recipe_id TEXT NOT NULL,recipe_revision INTEGER NOT NULL,baseline_task_id TEXT NOT NULL REFERENCES weight_baselines(task_id),
 FOREIGN KEY(recipe_id,recipe_revision) REFERENCES recipe_revisions(recipe_id,revision));
'''


def check_payload(payload):
    fields(payload, ('recipe_id','revision','baseline_task_id','plan_sha256'))
    text(payload['recipe_id'],128); positive(payload['revision']); text(payload['baseline_task_id'],128)
    if not digest(payload['plan_sha256']): raise ValueError('配方检查预览指纹无效')


def validate_basis(baseline, file_plan):
    if baseline.get('complete') is not True or baseline.get('trusted_source') is not False or baseline.get('matches_baseline') is False or any(baseline.get(key) != file_plan[key] for key in ('source_id','source_revision','source_fingerprint','total_bytes')) or set(baseline['nodes']) != set(file_plan['nodes']):
        raise ValueError('配方检查没有相同完整来源的权重基线')
    if canonical(baseline['indexes']) != canonical({node:spec['manifest']['index'] for node,spec in file_plan['nodes'].items()}):
        raise ValueError('权重索引已变化，请重新执行完整文件校验')
    for node,spec in file_plan['nodes'].items():
        records=baseline['nodes'][node]
        if len(records) != len(spec['manifest']['files']): raise ValueError('权重基线缺少文件')
        for index,record in enumerate(records): validate_hash(record,spec['manifest'],index)


class AssessmentStore(FileCheckStore):
    def __init__(self,path):
        super().__init__(path)
        with self.connect() as db: db.executescript(SCHEMA)

    @staticmethod
    def _basis(db,task_id):
        row=db.execute("SELECT b.payload FROM weight_baselines b JOIN tasks t ON t.id=b.task_id WHERE b.task_id=? AND t.status='succeeded'",(task_id,)).fetchone()
        if row is None: raise ValueError('配方检查引用的完整基线不存在')
        return json.loads(row['payload'])

    @staticmethod
    def _validate_plan(db,payload,plan):
        fields(plan, ('version','rules_version','recipe_id','revision','recipe_sha256','baseline_task_id','baseline_sha256','file_plan','plan_sha256'))
        if type(plan['version']) is not int or plan['version'] != 1 or type(plan['rules_version']) is not int or plan['rules_version'] != RULES_VERSION or plan['plan_sha256'] != sha({key:value for key,value in plan.items() if key!='plan_sha256'}) or any(payload[key] != plan[key] for key in payload):
            raise ValueError('配方检查与预览计划不符')
        recipe=RecipeStore._read(db,payload['recipe_id'],payload['revision']); file_plan=plan['file_plan']
        if sha(recipe) != plan['recipe_sha256'] or file_plan['plan_sha256'] != sha({key:value for key,value in file_plan.items() if key!='plan_sha256'}) or file_plan['mode'] != 'compare' or file_plan['baseline_task_id'] != plan['baseline_task_id']:
            raise ValueError('配方修订与平台计划不符')
        if file_plan['recipe_id'] != recipe['id'] or file_plan['revision'] != recipe['revision'] or any(file_plan[key] != recipe[key] for key in ('source_id','source_revision','service_id')) or file_plan['source_fingerprint'] != recipe['source']['fingerprint'] or file_plan['catalog_revision'] != recipe['source']['registry_revision']:
            raise ValueError('配方检查与来源修订不符')
        latest=db.execute('SELECT MAX(revision) FROM registry_revisions').fetchone()[0]
        if latest != file_plan['catalog_revision']: raise ValueError('登记目录已变化，请重新预览配方检查')
        if set(file_plan['nodes']) != set(recipe['source']['members']): raise ValueError('检查计划缺少配方参与节点')
        for node,member in recipe['source']['members'].items():
            spec=file_plan['nodes'][node]; fields(spec, ('binding','expected','manifest','transport_pin'))
            if spec['binding'] != member['binding'] or canonical(spec['expected']) != canonical(expected_source(member)) or not digest(spec['transport_pin']): raise ValueError('检查节点与固定来源或连接不符')
            validate_manifest(spec['manifest'],spec['expected'])
        baseline=AssessmentStore._basis(db,payload['baseline_task_id'])
        if sha(baseline) != plan['baseline_sha256']: raise ValueError('平台检查与权重基线不符')
        validate_basis(baseline,file_plan)
        return recipe

    def submit_assessment(self,actor,key,payload,plan):
        text(actor,200); text(key,200); check_payload(payload); encoded=canonical(payload)
        with self.connect(write=True) as db:
            self.reject_recovery_key(db,actor,key)
            prior=db.execute('SELECT * FROM tasks WHERE actor=? AND idem_key=?',(actor,key)).fetchone()
            if prior is not None:
                if prior['action'] != 'assess_recipe' or prior['payload'] != encoded: raise ValueError('幂等键已被不同请求使用')
                task_id=prior['id']
            else:
                withdrawn=db.execute('SELECT action,payload FROM submission_withdrawals WHERE actor=? AND idem_key=?',(actor,key)).fetchone()
                if withdrawn is not None:
                    if withdrawn['action'] != 'assess_recipe' or withdrawn['payload'] != encoded: raise ValueError('幂等键已被不同请求使用')
                    raise ValueError('本次提交已撤销，请创建新请求')
                self._validate_plan(db,payload,plan); task_id=uuid.uuid4().hex
                db.execute('INSERT INTO tasks VALUES (?,?,?,?,?,?,?)',(task_id,actor,key,'assess_recipe',encoded,'queued',time.time()))
                db.execute('INSERT INTO recipe_assessment_refs VALUES (?,?,?,?)',(task_id,payload['recipe_id'],payload['revision'],payload['baseline_task_id']))
                db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(task_id,'assessment-plan',canonical(plan)))
                self._event(db,task_id,'queued','配方平台检查已受理；不启动或部署模型')
        return self.get(task_id)

    def complete_assessment(self,task_id,result):
        with self.connect(write=True) as db:
            task=db.execute('SELECT action,status,payload FROM tasks WHERE id=?',(task_id,)).fetchone()
            if task is None or task['action'] != 'assess_recipe' or task['status'] != 'verifying': raise ValueError('配方检查不在可完成阶段')
            if db.execute('SELECT 1 FROM cancel_requests WHERE task_id=?',(task_id,)).fetchone(): return False
            plan=json.loads(db.execute("SELECT payload FROM task_checkpoints WHERE task_id=? AND name='assessment-plan'",(task_id,)).fetchone()[0])
            recipe=self._validate_plan(db,json.loads(task['payload']),plan)
            if any(result[key] != plan[key] for key in ('plan_sha256','recipe_id','revision','recipe_sha256','baseline_task_id','baseline_sha256')) or result['deployable'] is not False or result['deployment_verified'] is not False or canonical(result['report']) != canonical(assess_platform(recipe,result['runtimes'])):
                raise ValueError('平台结果与原配方、证据或验证边界不符')
            confirmations=[]; now=time.time()
            for node in plan['file_plan']['nodes']:
                row=db.execute('SELECT payload FROM task_checkpoints WHERE task_id=? AND name=?',(task_id,'assessment-confirmed:'+node)).fetchone()
                if row is None: raise ValueError('平台证据缺少节点最终确认')
                confirmation=json.loads(row['payload']); checked=confirmation.get('checked_at')
                if confirmation.get('sha256') != sha(result['runtimes'][node]) or type(checked) not in (int,float) or not math.isfinite(checked) or not 0 <= now-checked <= 600:
                    raise ValueError('节点平台证据已过期或与最终确认不符')
                confirmations.append(checked)
            if any(type(result[key]) not in (int,float) or not math.isfinite(result[key]) for key in ('checked_at','expires_at')) or result['checked_at'] != min(confirmations) or result['expires_at']-result['checked_at'] != 600 or now>result['expires_at']:
                raise ValueError('平台证据有效时间无效')
            db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(task_id,'assessment-result',canonical(result)))
            db.execute("UPDATE tasks SET status='succeeded' WHERE id=?",(task_id,)); db.execute('DELETE FROM resource_locks WHERE task_id=?',(task_id,))
            self._event(db,task_id,'succeeded','平台证据检查完成；请查看阻塞项和待验证项，未授予部署资格')
            return True

    def finish_assessment(self,task_id,status,message):
        if status not in ('failed','cancelled'): raise ValueError('配方检查结束状态无效')
        with self.connect(write=True) as db:
            task=db.execute('SELECT action,status FROM tasks WHERE id=?',(task_id,)).fetchone()
            if task is None or task['action'] != 'assess_recipe' or task['status'] in TERMINAL: raise ValueError('配方检查不在活动阶段')
            if status == 'cancelled' and not db.execute('SELECT 1 FROM cancel_requests WHERE task_id=?',(task_id,)).fetchone(): raise ValueError('配方检查没有取消请求')
            db.execute('UPDATE tasks SET status=? WHERE id=?',(status,task_id)); db.execute('DELETE FROM resource_locks WHERE task_id=?',(task_id,))
            self._event(db,task_id,status,message)

    def assessment(self,task_id):
        text(task_id,128)
        with self.connect() as db:
            row=db.execute("SELECT c.payload FROM recipe_assessment_refs r JOIN tasks t ON t.id=r.task_id JOIN task_checkpoints c ON c.task_id=r.task_id AND c.name='assessment-result' WHERE r.task_id=? AND t.status='succeeded'",(task_id,)).fetchone()
            if row is None: raise ValueError('已完成的配方平台检查不存在')
            result=json.loads(row['payload'])
            return dict(result,task_id=task_id,expired=time.time()>result['expires_at'])

    def assessments(self,recipe_id,revision):
        with self.connect() as db:
            RecipeStore._read(db,text(recipe_id,128),positive(revision))
            rows=db.execute("SELECT t.id,t.status,t.created_at,r.baseline_task_id,c.payload FROM recipe_assessment_refs r JOIN tasks t ON t.id=r.task_id LEFT JOIN task_checkpoints c ON c.task_id=r.task_id AND c.name='assessment-result' WHERE r.recipe_id=? AND r.recipe_revision=? ORDER BY t.created_at DESC,t.id DESC LIMIT 50",(recipe_id,revision)).fetchall()
            result=[]; now=time.time()
            for row in rows:
                payload=json.loads(row['payload']) if row['payload'] is not None else None
                result.append({'task_id':row['id'],'recipe_id':recipe_id,'revision':revision,'baseline_task_id':row['baseline_task_id'],
                               'status':row['status'],'created_at':row['created_at'],'outcome':payload['report']['outcome'] if payload else None,
                               'checked_at':payload['checked_at'] if payload else None,'expires_at':payload['expires_at'] if payload else None,
                               'expired':now>payload['expires_at'] if payload else None})
            return result


class RecipeAssessments:
    def __init__(self,store,file_checks):
        self.store,self.files=store,file_checks

    def preview(self,recipe_id,revision,baseline_task_id):
        recipe=self.files.recipes.get_recipe(recipe_id,revision)
        baseline=self.files.store.baseline(baseline_task_id)
        file_plan=self.files.store.checkpoints(baseline_task_id)['weight-plan']
        file_plan.update(recipe_id=recipe_id,revision=revision,mode='compare',baseline_task_id=baseline_task_id)
        for node,spec in file_plan['nodes'].items(): spec['transport_pin']=self.files.fleet.weight_identity(node)
        file_plan['plan_sha256']=sha({key:value for key,value in file_plan.items() if key!='plan_sha256'})
        validate_basis(baseline,file_plan)
        if self.files.registry.get()['revision'] != recipe['source']['registry_revision'] or any(file_plan[key] != recipe[key] for key in ('source_id','source_revision','service_id')) or file_plan['source_fingerprint'] != recipe['source']['fingerprint']:
            raise ValueError('配方与完整基线的来源或登记目录修订不符')
        plan={'version':1,'rules_version':RULES_VERSION,'recipe_id':recipe_id,'revision':revision,'recipe_sha256':sha(recipe),
              'baseline_task_id':baseline_task_id,'baseline_sha256':sha(baseline),'file_plan':file_plan}
        return dict(plan,plan_sha256=sha(plan))

    def check_current(self,plan):
        recipe=self.files.recipes.get_recipe(plan['recipe_id'],plan['revision'])
        fresh=self.files.preview(plan['recipe_id'],plan['revision'],plan['baseline_task_id'])
        if sha(recipe) != plan['recipe_sha256'] or fresh['plan_sha256'] != plan['file_plan']['plan_sha256']:
            raise ValueError('配方检查期间来源、完整文件身份或连接发生变化')

    def stop(self,task_id,message):
        cancelled=self.store.cancel_requested(task_id)
        self.store.finish_assessment(task_id,'cancelled' if cancelled else 'failed','当前只读查询已结束，检查已取消' if cancelled else message)

    def run(self,task_id):
        task=self.store.get(task_id)
        if task['action'] != 'assess_recipe' or task['status'] != 'queued': return
        plan=self.store.checkpoints(task_id)['assessment-plan']; file_plan=plan['file_plan']
        try: self.store.claim(task_id,['node:'+node for node in file_plan['nodes']]+['source:'+file_plan['source_id']])
        except ValueError: return
        try:
            if self.store.cancel_requested(task_id): self.stop(task_id,'执行前取消'); return
            self.check_current(plan)
            recipe=self.files.recipes.get_recipe(plan['recipe_id'],plan['revision']); runtimes={}
            self.store.transition(task_id,'running','读取各参与节点固定镜像、包文件及主机平台声明')
            for node,spec in file_plan['nodes'].items():
                if self.store.cancel_requested(task_id): self.stop(task_id,'节点边界取消'); return
                self.store.progress(task_id,'读取 '+node+' 的固定平台证据')
                value=self.files.fleet.model_runtime(node,spec['binding'],spec['expected'],transport_pin=spec['transport_pin'])
                validate_runtime(value,recipe['source']['members'][node]); runtimes[node]=value
                self.store.checkpoint(task_id,'assessment-runtime:'+node,value)
            if self.store.cancel_requested(task_id): self.stop(task_id,'读取后取消'); return
            self.store.transition(task_id,'verifying','重新核对文件基线及每个节点的平台证据')
            self.check_current(plan)
            confirmed=[]
            for node,spec in file_plan['nodes'].items():
                if self.store.cancel_requested(task_id): self.stop(task_id,'核对阶段取消'); return
                started=time.time()
                fresh=self.files.fleet.model_runtime(node,spec['binding'],spec['expected'],transport_pin=spec['transport_pin'])
                if canonical(fresh) != canonical(runtimes[node]): raise ValueError('读取期间节点启动身份、镜像或包文件证据发生变化')
                confirmed.append(started)
                self.store.checkpoint(task_id,'assessment-confirmed:'+node,{'sha256':sha(fresh),'checked_at':started})
            self.check_current(plan)
            oldest=min(confirmed); result={key:plan[key] for key in ('plan_sha256','recipe_id','revision','recipe_sha256','baseline_task_id','baseline_sha256')}
            result.update(version=1,checked_at=oldest,expires_at=oldest+600,runtimes=runtimes,report=assess_platform(recipe,runtimes),deployable=False,deployment_verified=False)
            if not self.store.complete_assessment(task_id,result): self.stop(task_id,'完成前取消')
        except (ValueError,OSError,KeyError,TypeError) as error:
            self.stop(task_id,str(error) if isinstance(error,ValueError) else '平台检查未完成，没有发布验证结论')
