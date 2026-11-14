"""隔离镜像导入的持久任务；未知动作只允许显式恢复原容器清理。"""
import json
import math
import re
import time
import uuid

from core.database import canonical
from core.modes import identifier
from core.runtime_requirements import dependency_requirements
from .recipe_assessments import AssessmentStore
from .file_checks import sha
from .recipes import fields, text, positive
from .errors import UnconfirmedNodeAction
from .store import TERMINAL

SCHEMA = '''
CREATE TABLE IF NOT EXISTS recipe_runtime_refs(task_id TEXT PRIMARY KEY REFERENCES tasks(id),
 assessment_task_id TEXT NOT NULL REFERENCES recipe_assessment_refs(task_id));
CREATE TABLE IF NOT EXISTS runtime_recovery_requests(actor TEXT NOT NULL,request_key TEXT NOT NULL,
 task_id TEXT NOT NULL REFERENCES recipe_runtime_refs(task_id),generation TEXT NOT NULL,status TEXT NOT NULL,at REAL NOT NULL,
 PRIMARY KEY(actor,request_key));
'''


def check_payload(payload):
    fields(payload, ('recipe_id','revision','assessment_task_id','control_generation','plan_sha256'))
    text(payload['recipe_id'],128); positive(payload['revision']); text(payload['assessment_task_id'],128)
    if not identifier(payload['control_generation']) or not isinstance(payload['plan_sha256'],str) or not re.fullmatch(r'[0-9a-f]{64}',payload['plan_sha256']):
        raise ValueError('隔离任务控制权或预览摘要无效')


def validate_node_result(value,params):
    required={'version','origin','status','reason','action_id','image_id','boot_id','container_id','cleanup_confirmed','model_loaded','deployment_verified','deployable','node_id','generation','task_id','source'}
    fields(value,required,('python','torch_cuda','packages'))
    if type(value['version']) is not int or value['version']!=1 or value['origin']!='isolated_image_imports' or value['status'] not in ('succeeded','failed') or value['cleanup_confirmed'] is not True or any(value[key] is not False for key in ('model_loaded','deployment_verified','deployable')):
        raise ValueError('隔离回执阶段或验证边界无效')
    for key in ('action_id','node_id','generation','task_id','source'):
        if canonical(value[key])!=canonical(params[key]): raise ValueError('隔离回执与原节点意图不符')
    if value['image_id']!=params['source']['image_id'] or value['boot_id']!=params['expected_boot'] or value['container_id'] is not None and (not isinstance(value['container_id'],str) or not re.fullmatch(r'[0-9a-f]{64}',value['container_id'])):
        raise ValueError('隔离回执镜像、启动或容器身份无效')
    if any(key in value for key in ('python','torch_cuda','packages')):
        fields(value,required|{'python','torch_cuda','packages'})
        if not isinstance(value['python'],str) or not re.fullmatch(r'3\.[0-9]+\.[0-9]+',value['python']) or value['torch_cuda'] is not None and (not isinstance(value['torch_cuda'],str) or not re.fullmatch(r'[0-9]+(?:\.[0-9]+){1,2}',value['torch_cuda'])):
            raise ValueError('隔离包解释器或CUDA声明无效')
        fields(value['packages'],('vllm','torch','transformers','ray'))
        for package in value['packages'].values():
            fields(package,('imported','version','module_file','error'))
            if type(package['imported']) is not bool: raise ValueError('包导入状态无效')
            if package['imported']:
                if package['error'] is not None or package['version'] is not None and (not isinstance(package['version'],str) or not re.fullmatch(r'[0-9][A-Za-z0-9.!+_-]{0,95}',package['version'])):
                    raise ValueError('包版本或失败声明无效')
                path=package['module_file']
                if path is not None and (not isinstance(path,str) or not path.startswith('/') or len(path)>512 or any(ord(c)<32 for c in path)): raise ValueError('包加载位置无效')
            elif package['version'] is not None or package['module_file'] is not None or not isinstance(package['error'],str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,79}',package['error']):
                raise ValueError('包导入失败只接收异常类型')
    complete='packages' in value and all(item['imported'] and item['version'] and item['module_file'] for item in value['packages'].values()) and value['torch_cuda'] is not None
    if value['status']=='succeeded' and (not complete or value['reason'] is not None or value['container_id'] is None): raise ValueError('隔离成功缺少完整导入证据')
    if value['status']=='failed' and value['reason'] not in ('imports_incomplete','probe_unconfirmed','interrupted'): raise ValueError('隔离失败原因无效')
    return value


def dependency_check(value,requirements):
    result={'status':'not_confirmed','probe_status':value['status'] if value else None,'required_unavailable':None,'optional_unavailable':None}
    if value is None or 'packages' not in value: return result
    unavailable={name for name,item in value['packages'].items() if not (item['imported'] and item['version'] and item['module_file'])}
    required=[name for name in requirements['required_packages'] if name in unavailable]
    optional=[name for name in requirements['optional_packages'] if name in unavailable]
    result.update(required_unavailable=required,optional_unavailable=optional)
    confirmed=value['container_id'] is not None and value['torch_cuda'] is not None and (value['status']=='succeeded' or value['reason']=='imports_incomplete' and bool(unavailable))
    if confirmed: result['status']='failed' if required else 'passed'
    return result


class RuntimeStore(AssessmentStore):
    def __init__(self,path):
        super().__init__(path)
        self.pending_recovery_completions={}
        with self.connect() as db: db.executescript(SCHEMA)

    @staticmethod
    def validate_plan(db,payload,plan,fresh=True):
        check_payload(payload)
        fields(plan,('version','recipe_id','revision','recipe_sha256','assessment_task_id','assessment_sha256','assessment_plan','source_id','control_generation','nodes','expires_at','plan_sha256'),('requirements',))
        if type(plan['version']) is not int or plan['version'] not in (1,2) or plan['plan_sha256']!=sha({key:value for key,value in plan.items() if key!='plan_sha256'}) or any(plan[key]!=value for key,value in payload.items()): raise ValueError('隔离计划与原提交不符')
        task=db.execute("SELECT action,status,payload FROM tasks WHERE id=?",(plan['assessment_task_id'],)).fetchone()
        if task is None or task['action']!='assess_recipe' or task['status']!='succeeded': raise ValueError('缺少成功完成的平台检查')
        saved={row['name']:json.loads(row['payload']) for row in db.execute('SELECT name,payload FROM task_checkpoints WHERE task_id=?',(plan['assessment_task_id'],))}
        assessment=saved['assessment-result']; original=saved['assessment-plan']
        if canonical(original)!=canonical(plan['assessment_plan']) or sha(assessment)!=plan['assessment_sha256'] or plan['expires_at']!=assessment['expires_at'] or assessment['report']['rules_version']!=2 or assessment['report']['outcome']!='requires_validation': raise ValueError('平台报告已变化、存在阻塞或使用旧规则')
        if fresh and (not math.isfinite(assessment['expires_at']) or time.time()>assessment['expires_at']): raise ValueError('平台证据已过期，请重新检查')
        recipe=AssessmentStore._validate_plan(db,json.loads(task['payload']),original)
        requirements=dependency_requirements(recipe['parameters'])
        if plan['version']!=(2 if requirements is not None else 1) or (plan['version']==1 and 'requirements' in plan) or (plan['version']==2 and canonical(plan.get('requirements'))!=canonical(requirements)):
            raise ValueError('隔离依赖规则与配方明确执行后端不符')
        if recipe['id']!=plan['recipe_id'] or recipe['revision']!=plan['revision'] or sha(recipe)!=plan['recipe_sha256'] or recipe['source_id']!=plan['source_id'] or set(plan['nodes'])!=set(original['file_plan']['nodes']): raise ValueError('隔离计划与原配方或参与节点不符')
        for node,spec in plan['nodes'].items():
            fields(spec,('source','expected_boot','transport_pin','component_digest'))
            expected={key:recipe['source']['members'][node][key] for key in ('container_id','image_id','container_config_sha256')}
            if canonical(spec['source'])!=canonical(expected) or spec['expected_boot']!=assessment['runtimes'][node]['host']['boot_id'] or any(not isinstance(spec[key],str) or not re.fullmatch(r'[0-9a-f]{64}',spec[key]) for key in ('transport_pin','component_digest')): raise ValueError('隔离节点来源、连接或启动身份不符')
        return assessment

    def submit_runtime(self,actor,key,payload,plan):
        text(actor,200); text(key,200); check_payload(payload); encoded=canonical(payload)
        with self.connect(write=True) as db:
            self.reject_recovery_key(db,actor,key)
            prior=db.execute('SELECT * FROM tasks WHERE actor=? AND idem_key=?',(actor,key)).fetchone()
            if prior is not None:
                if prior['action']!='verify_recipe_runtime' or prior['payload']!=encoded: raise ValueError('幂等键已被不同请求使用')
                task_id=prior['id']
            else:
                if db.execute('SELECT 1 FROM submission_withdrawals WHERE actor=? AND idem_key=?',(actor,key)).fetchone(): raise ValueError('原隔离提交已撤销')
                self.validate_plan(db,payload,plan); task_id=uuid.uuid4().hex
                db.execute('INSERT INTO tasks VALUES (?,?,?,?,?,?,?)',(task_id,actor,key,'verify_recipe_runtime',encoded,'queued',time.time()))
                db.execute('INSERT INTO recipe_runtime_refs VALUES (?,?)',(task_id,plan['assessment_task_id']))
                db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(task_id,'runtime-plan',canonical(plan)))
                self._event(db,task_id,'queued','隔离运行时导入已受理；不加载或部署模型')
        return self.get(task_id)

    def record_runtime_intent(self,task_id,node,request):
        with self.connect(write=True) as db:
            task=db.execute('SELECT action,status FROM tasks WHERE id=?',(task_id,)).fetchone()
            if task is None or task['action']!='verify_recipe_runtime' or task['status']!='running': raise ValueError('隔离节点意图必须属于活动任务')
            plan=json.loads(db.execute("SELECT payload FROM task_checkpoints WHERE task_id=? AND name='runtime-plan'",(task_id,)).fetchone()[0])
            spec=plan['nodes'][node]; params=request['params']
            required={'node:'+item for item in plan['nodes']}|{'source:'+plan['source_id']}
            actual={row[0] for row in db.execute('SELECT resource FROM resource_locks WHERE task_id=?',(task_id,))}
            if not required<=actual or request['method']!='runtime.probe' or params['task_id']!=task_id or params['node_id']!=node or params['generation']!=plan['control_generation'] or params['expected_boot']!=spec['expected_boot'] or canonical(params['source'])!=canonical(spec['source']) or not re.fullmatch(r'[0-9a-f]{32}',params['action_id']): raise ValueError('隔离节点意图与原计划或资源锁不符')
            db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(task_id,'runtime-intent:'+node,canonical({'request':request,'started_at':time.time()})))

    def attention(self,task_id):
        with self.connect(write=True) as db:
            task=db.execute('SELECT action,status FROM tasks WHERE id=?',(task_id,)).fetchone()
            if task is not None and task['action']=='verify_recipe_runtime' and task['status'] not in TERMINAL:
                db.execute("UPDATE tasks SET status='needs_attention' WHERE id=?",(task_id,))
                self._event(db,task_id,'needs_attention','隔离节点动作或回执未确认，保留资源锁；未重新创建或启动')

    def request_cancel(self,task_id):
        if self.get(task_id)['action']!='verify_recipe_runtime': return super().request_cancel(task_id)
        with self.connect(write=True) as db:
            status=db.execute('SELECT status FROM tasks WHERE id=?',(task_id,)).fetchone()[0]
            if status=='queued':
                db.execute("UPDATE tasks SET status='cancelled' WHERE id=?",(task_id,)); self._event(db,task_id,'cancelled','隔离执行前取消')
            elif status in ('checking','running','verifying','needs_attention'):
                db.execute('INSERT OR IGNORE INTO cancel_requests VALUES (?,?)',(task_id,time.time()))
                self._event(db,task_id,status,'已请求取消，等待原隔离容器清理确认')
            else: raise ValueError('当前隔离任务阶段不能取消')

    def finish(self,task_id,reason=None):
        with self.connect(write=True) as db:
            task=db.execute('SELECT status FROM tasks WHERE id=?',(task_id,)).fetchone()
            if task is None or task['status'] not in ('checking','running','verifying','needs_attention'): raise ValueError('隔离任务不在可结束阶段')
            checkpoints={row['name']:json.loads(row['payload']) for row in db.execute('SELECT name,payload FROM task_checkpoints WHERE task_id=?',(task_id,))}
            plan=checkpoints['runtime-plan']; results={}
            for node in plan['nodes']:
                if 'runtime-intent:'+node in checkpoints:
                    record=checkpoints.get('runtime-node:'+node)
                    if record is None: raise UnconfirmedNodeAction('原隔离节点意图尚无确认结果')
                    if record['kind']=='result': validate_node_result(record['value'],checkpoints['runtime-intent:'+node]['request']['params'])
                    elif record['kind']!='rejected': raise UnconfirmedNodeAction('原隔离节点未确认清理')
                    results[node]=record
            cancelled=db.execute('SELECT 1 FROM cancel_requests WHERE task_id=?',(task_id,)).fetchone() is not None
            checks=None
            if plan['version']==2:
                checks={node:dependency_check(results[node]['value'] if node in results and results[node]['kind']=='result' else None,spec) for node,spec in plan['requirements']['nodes'].items()}
            passed=reason is None and len(results)==len(plan['nodes']) and (all(value['status']=='passed' for value in checks.values()) if checks is not None else all(record['kind']=='result' and record['value']['status']=='succeeded' for record in results.values()))
            if passed:
                try: self.validate_plan(db,{key:plan[key] for key in ('recipe_id','revision','assessment_task_id','control_generation','plan_sha256')},plan)
                except ValueError: passed=False; reason='原平台或来源证据已过期或变化'
            status='cancelled' if cancelled else 'succeeded' if passed else 'failed'
            started=[checkpoints['runtime-intent:'+node]['started_at'] for node in results]
            checked=min(started) if started else time.time()
            report={'version':plan['version'],'plan_sha256':plan['plan_sha256'],'recipe_id':plan['recipe_id'],'revision':plan['revision'],
                    'assessment_task_id':plan['assessment_task_id'],'outcome':('required_imports_confirmed' if checks is not None else 'imports_confirmed') if passed and not cancelled else 'cancelled' if cancelled else 'not_confirmed',
                    'reason':reason,'checked_at':checked,'expires_at':min(checked+600,plan['expires_at']),'nodes':results,'model_loaded':False,'deployment_verified':False,'deployable':False}
            if checks is not None: report.update(requirements=plan['requirements'],dependency_checks=checks)
            db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(task_id,'runtime-result',canonical(report)))
            db.execute('UPDATE tasks SET status=? WHERE id=?',(status,task_id)); db.execute('DELETE FROM resource_locks WHERE task_id=?',(task_id,))
            self._event(db,task_id,status,'隔离导入及原容器清理已确认；模型加载、推理及部署仍未验证')

    def runtime(self,task_id):
        result=self.checkpoints(task_id).get('runtime-result')
        if result is None: raise ValueError('隔离任务尚无完成报告')
        return dict(result,task_id=task_id,expired=time.time()>result['expires_at'])

    def request_recovery(self,task_id,actor,key,generation):
        self.recovery_payload(task_id,actor,key,generation)
        with self.connect(write=True) as db:
            self._reject_task_key(db,actor,key)
            prior=db.execute('SELECT * FROM runtime_recovery_requests WHERE actor=? AND request_key=?',(actor,key)).fetchone()
            if prior is not None:
                if prior['task_id']!=task_id or prior['generation']!=generation: raise ValueError('恢复编号已被不同请求使用')
                return dict(prior)
            if db.execute('SELECT 1 FROM submission_withdrawals WHERE actor=? AND idem_key=?',(actor,key)).fetchone():
                raise ValueError('原恢复请求已撤销或编号已被其他请求占用')
            task=db.execute('SELECT action,status,payload FROM tasks WHERE id=?',(task_id,)).fetchone()
            if task is None or task['action']!='verify_recipe_runtime' or task['status']!='needs_attention' or json.loads(task['payload'])['control_generation']!=generation: raise ValueError('原隔离任务或控制权不在可恢复阶段')
            if db.execute("SELECT 1 FROM runtime_recovery_requests WHERE task_id=? AND status IN ('queued','running')",(task_id,)).fetchone(): raise ValueError('原隔离任务已有恢复请求')
            db.execute('INSERT INTO runtime_recovery_requests VALUES (?,?,?,?,?,?)',(actor,key,task_id,generation,'queued',time.time()))
            self._event(db,task_id,'needs_attention','管理员 '+actor+' 已请求恢复原隔离清理 · '+key)
            return dict(db.execute('SELECT * FROM runtime_recovery_requests WHERE actor=? AND request_key=?',(actor,key)).fetchone())

    @staticmethod
    def recovery_payload(task_id,actor,key,generation):
        text(actor,200); text(key,200)
        if not identifier(task_id) or not identifier(generation): raise ValueError('恢复原任务或控制权版本无效')
        return {'task_id':task_id,'control_generation':generation}

    @staticmethod
    def _reject_task_key(db,actor,key):
        if db.execute('SELECT 1 FROM tasks WHERE actor=? AND idem_key=?',(actor,key)).fetchone(): raise ValueError('恢复编号已被普通任务使用')
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='maintenance_completion_intents'").fetchone() and db.execute('SELECT 1 FROM maintenance_completion_intents WHERE actor=? AND request_key=?',(actor,key)).fetchone():raise ValueError('恢复编号已被维护收尾使用')
        from .ingress_schema import has_completion_archive
        if has_completion_archive(db) and db.execute('SELECT 1 FROM maintenance_completion_archives WHERE actor=? AND request_key=?',(actor,key)).fetchone():raise ValueError('恢复编号已被封存的维护收尾使用')
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='model_recovery_requests'").fetchone() and db.execute('SELECT 1 FROM model_recovery_requests WHERE actor=? AND request_key=?',(actor,key)).fetchone():raise ValueError('恢复编号已被模型恢复请求使用')

    @staticmethod
    def _recovery_lookup(db,task_id,actor,key,generation,payload):
        RuntimeStore._reject_task_key(db,actor,key)
        prior=db.execute('SELECT * FROM runtime_recovery_requests WHERE actor=? AND request_key=?',(actor,key)).fetchone()
        if prior is not None:
            if prior['task_id']!=task_id or prior['generation']!=generation: raise ValueError('恢复编号已被不同请求使用')
            return {'recovery':dict(prior),'withdrawn':False}
        withdrawn=db.execute('SELECT action,payload FROM submission_withdrawals WHERE actor=? AND idem_key=?',(actor,key)).fetchone()
        if withdrawn is not None and (withdrawn['action']!='recover_recipe_runtime' or withdrawn['payload']!=canonical(payload)):
            raise ValueError('恢复编号已被不同请求使用')
        return {'recovery':None,'withdrawn':withdrawn is not None}

    def find_recovery(self,task_id,actor,key,generation):
        payload=self.recovery_payload(task_id,actor,key,generation)
        with self.connect() as db: return self._recovery_lookup(db,task_id,actor,key,generation,payload)

    def withdraw_recovery(self,task_id,actor,key,generation):
        payload=self.recovery_payload(task_id,actor,key,generation)
        with self.connect(write=True) as db:
            result=self._recovery_lookup(db,task_id,actor,key,generation,payload)
            if result['recovery'] is not None or result['withdrawn']: return result
            # 与迟到的request_recovery使用同一写事务；已受理的请求不被取消。
            db.execute('INSERT INTO submission_withdrawals VALUES (?,?,?,?,?)',(actor,key,'recover_recipe_runtime',canonical(payload),time.time()))
            return {'recovery':None,'withdrawn':True}

    def complete_recovery(self,attempt):
        with self.connect(write=True) as db:
            task=db.execute('SELECT status FROM tasks WHERE id=?',(attempt['task_id'],)).fetchone()
            if task is not None and task['status']=='verifying':
                db.execute("UPDATE tasks SET status='needs_attention' WHERE id=?",(attempt['task_id'],))
                self._event(db,attempt['task_id'],'needs_attention','原隔离恢复未确认，保留资源锁；仅补记状态，不重发远端清理')
            db.execute("UPDATE runtime_recovery_requests SET status='completed' WHERE actor=? AND request_key=?",(attempt['actor'],attempt['request_key']))


class RecipeRuntimes:
    def __init__(self,store,assessments,transport): self.store,self.assessments,self.transport=store,assessments,transport

    def preview(self,recipe_id,revision,assessment_task_id):
        if self.transport is None: raise ValueError('隔离控制连接尚未配置')
        saved=self.store.checkpoints(assessment_task_id); original=saved.get('assessment-plan'); result=saved.get('assessment-result')
        if not original or not result: raise ValueError('缺少完整平台检查报告')
        recipe=self.assessments.files.recipes.get_recipe(recipe_id,revision)
        context=self.transport.context(original['file_plan']['nodes'])
        nodes={node:dict(context['nodes'][node],source={key:member[key] for key in ('container_id','image_id','container_config_sha256')},expected_boot=result['runtimes'][node]['host']['boot_id']) for node,member in recipe['source']['members'].items()}
        plan={'version':1,'recipe_id':recipe_id,'revision':revision,'recipe_sha256':sha(recipe),'assessment_task_id':assessment_task_id,
              'assessment_sha256':sha(result),'assessment_plan':original,'source_id':recipe['source_id'],'control_generation':context['generation'],'nodes':nodes,'expires_at':result['expires_at']}
        requirements=dependency_requirements(recipe['parameters'])
        if requirements is not None: plan.update(version=2,requirements=requirements)
        plan['plan_sha256']=sha(plan)
        with self.store.connect() as db: self.store.validate_plan(db,{key:plan[key] for key in ('recipe_id','revision','assessment_task_id','control_generation','plan_sha256')},plan)
        return plan

    def check_current(self,plan):
        self.assessments.check_current(plan['assessment_plan'])
        if canonical(self.preview(plan['recipe_id'],plan['revision'],plan['assessment_task_id']))!=canonical(plan): raise ValueError('隔离控制连接或来源已变化')
        context=self.transport.context(plan['nodes'],write=True)
        if context['generation']!=plan['control_generation'] or any(any(context['nodes'][node][key]!=spec[key] for key in ('transport_pin','component_digest')) for node,spec in plan['nodes'].items()): raise ValueError('隔离执行能力与原计划不符')

    def node_result(self,task_id,node,intent,response):
        value=validate_node_result(response,intent['request']['params'])
        self.store.checkpoint(task_id,'runtime-node:'+node,{'kind':'result','value':value})

    def query_receipt(self,node,intent,spec):
        params=intent['request']['params']; query={key:params[key] for key in ('node_id','generation','task_id','action_id')}
        response=self.transport.exchange(node,{'version':1,'id':uuid.uuid4().hex,'method':'receipt','params':query},spec)
        receipt=response.get('result')
        if response.get('ok') is not True or not isinstance(receipt,dict) or receipt.get('action_id')!=params['action_id'] or receipt.get('status')!='succeeded' or not isinstance(receipt.get('response'),dict) or receipt['response'].get('ok') is not True: raise UnconfirmedNodeAction('原隔离回执尚未确认')
        return receipt['response']['result']

    def probe(self,task_id,node,spec,plan):
        params={'node_id':node,'generation':plan['control_generation'],'task_id':task_id,'action_id':uuid.uuid4().hex,'expected_boot':spec['expected_boot'],'source':spec['source']}
        request={'version':1,'id':uuid.uuid4().hex,'method':'runtime.probe','params':params}
        self.store.record_runtime_intent(task_id,node,request); intent=self.store.checkpoints(task_id)['runtime-intent:'+node]
        try:
            response=self.transport.exchange(node,request,spec)
            if response.get('ok') is True: self.node_result(task_id,node,intent,response['result']); return
            if response.get('error',{}).get('code')=='control_rejected':
                self.store.checkpoint(task_id,'runtime-node:'+node,{'kind':'rejected'}); return
            raise UnconfirmedNodeAction('原隔离动作未确认')
        except Exception:
            try: self.node_result(task_id,node,intent,self.query_receipt(node,intent,spec))
            except Exception as error: raise UnconfirmedNodeAction('隔离回执未知，未重新发送原创建请求') from error

    def run(self,task_id):
        task=self.store.get(task_id)
        if task['action']!='verify_recipe_runtime' or task['status']!='queued': return
        plan=self.store.checkpoints(task_id)['runtime-plan']
        try: self.store.claim(task_id,['node:'+node for node in plan['nodes']]+['source:'+plan['source_id']])
        except ValueError: return
        try:
            self.check_current(plan)
            self.store.transition(task_id,'running','开始固定镜像隔离包导入；不挂载模型或请求GPU')
            for node,spec in plan['nodes'].items():
                if self.store.cancel_requested(task_id): break
                self.check_current(plan); self.probe(task_id,node,spec,plan)
                record=self.store.checkpoints(task_id)['runtime-node:'+node]
                if record['kind']=='rejected' or record['value']['status']=='failed': break
            self.store.finish(task_id)
        except UnconfirmedNodeAction: self.store.attention(task_id)
        except Exception:
            try: self.store.finish(task_id,'隔离预检查或来源核对未完成')
            except Exception: self.store.attention(task_id)

    def reconcile(self):
        for key,attempt in list(self.store.pending_recovery_completions.items()):
            self.store.complete_recovery(attempt)
            self.store.pending_recovery_completions.pop(key,None)
        with self.store.connect(write=True) as db:
            db.execute("UPDATE runtime_recovery_requests SET status='completed' WHERE status='running' AND task_id IN (SELECT id FROM tasks WHERE status!='verifying')")
            queued=[dict(row) for row in db.execute("SELECT * FROM runtime_recovery_requests WHERE status='queued' ORDER BY at LIMIT 100")]
        for attempt in queued:
            task_id=attempt['task_id']
            with self.store.connect(write=True) as db:
                task=db.execute('SELECT status FROM tasks WHERE id=?',(task_id,)).fetchone()
                if task is None or task['status']!='needs_attention': continue
                if db.execute("UPDATE runtime_recovery_requests SET status='running' WHERE actor=? AND request_key=? AND status='queued'",(attempt['actor'],attempt['request_key'])).rowcount!=1: continue
                db.execute("UPDATE tasks SET status='verifying' WHERE id=?",(task_id,)); self.store._event(db,task_id,'verifying','显式恢复原隔离清理，不启动新容器')
            try:
                checkpoints=self.store.checkpoints(task_id); plan=checkpoints['runtime-plan']
                for node,spec in plan['nodes'].items():
                    if 'runtime-intent:'+node not in checkpoints or 'runtime-node:'+node in checkpoints: continue
                    intent=checkpoints['runtime-intent:'+node]
                    try: value=self.query_receipt(node,intent,spec)
                    except Exception:
                        request=dict(intent['request'],id=uuid.uuid4().hex,method='runtime.recover')
                        response=self.transport.exchange(node,request,spec)
                        if response.get('ok') is not True: raise UnconfirmedNodeAction('原隔离清理未确认')
                        value=response['result']
                    self.node_result(task_id,node,intent,value)
                self.store.finish(task_id,'原隔离任务中断后清理已确认')
            except Exception: pass
            finally:
                key=(attempt['actor'],attempt['request_key'])
                self.store.pending_recovery_completions[key]=attempt
                self.store.complete_recovery(attempt)
                self.store.pending_recovery_completions.pop(key,None)
