"""GPU模型验证的不可变计划与持久受理；任务保存本身不执行设备动作。"""
import json
import math
import time
import uuid

from core.database import canonical
from core.model_validation import model_validation_profile
from core.modes import identifier
from .file_checks import expected_source,sha
from .recipe_runtime import RuntimeStore,dependency_check,validate_node_result
from .recipes import RecipeStore,fields,text,positive

SCHEMA='''CREATE TABLE IF NOT EXISTS model_validation_refs(
 task_id TEXT PRIMARY KEY REFERENCES tasks(id),runtime_task_id TEXT NOT NULL REFERENCES recipe_runtime_refs(task_id));'''
PAYLOAD=('recipe_id','revision','runtime_task_id','control_generation','plan_sha256')


def check_payload(payload):
    fields(payload,PAYLOAD)
    text(payload['recipe_id'],128);positive(payload['revision']);text(payload['runtime_task_id'],128)
    if not identifier(payload['control_generation']) or not isinstance(payload['plan_sha256'],str) or len(payload['plan_sha256'])!=64 or any(char not in '0123456789abcdef' for char in payload['plan_sha256']):raise ValueError('模型计划控制权或摘要无效')


class ModelValidationStore(RuntimeStore):
    def __init__(self,path):
        super().__init__(path)
        with self.connect() as db:db.executescript(SCHEMA)

    @staticmethod
    def parent(db,runtime_task_id,fresh=True):
        task=db.execute('SELECT action,status,payload FROM tasks WHERE id=?',(runtime_task_id,)).fetchone()
        if task is None or task['action']!='verify_recipe_runtime' or task['status']!='succeeded':raise ValueError('模型验证需要成功的原运行时任务')
        records={row['name']:json.loads(row['payload']) for row in db.execute('SELECT name,payload FROM task_checkpoints WHERE task_id=?',(runtime_task_id,))}
        plan=records.get('runtime-plan');result=records.get('runtime-result')
        if not isinstance(plan,dict) or not isinstance(result,dict):raise ValueError('原运行时证据缺失')
        assessment=RuntimeStore.validate_plan(db,json.loads(task['payload']),plan,fresh=fresh)
        if plan['version']!=2 or type(result.get('version')) is not int or result['version']!=2 or result.get('outcome')!='required_imports_confirmed' or result.get('reason') is not None or any(result.get(key) is not False for key in ('model_loaded','deployment_verified','deployable')) or any(result.get(key)!=plan[key] for key in ('plan_sha256','recipe_id','revision','assessment_task_id')) or canonical(result.get('requirements'))!=canonical(plan['requirements']) or set(result.get('nodes',{}))!=set(plan['nodes']):
            raise ValueError('原报告未明确确认此配方必需依赖')
        checked=[];checks={}
        for node,requirements in plan['requirements']['nodes'].items():
            intent=records.get('runtime-intent:'+node);record=result['nodes'][node]
            if not isinstance(intent,dict) or not isinstance(record,dict) or record.get('kind')!='result':raise ValueError('原运行时节点证据缺失')
            fields(intent,('request','started_at'));request=intent['request'];fields(request,('version','id','method','params'))
            params=request['params'];fields(params,('node_id','generation','task_id','action_id','expected_boot','source'))
            if type(request['version']) is not int or request['version']!=1 or request['method']!='runtime.probe' or params['task_id']!=runtime_task_id or params['node_id']!=node or params['generation']!=plan['control_generation'] or canonical(params['source'])!=canonical(plan['nodes'][node]['source']) or params['expected_boot']!=plan['nodes'][node]['expected_boot'] or canonical(records.get('runtime-node:'+node))!=canonical(record):raise ValueError('原运行时意图或节点记录与父任务不符')
            value=validate_node_result(record['value'],intent['request']['params'])
            checks[node]=dependency_check(value,requirements);checked.append(intent['started_at'])
        if any(check['status']!='passed' for check in checks.values()) or canonical(checks)!=canonical(result.get('dependency_checks')) or any(type(value) not in (int,float) or not math.isfinite(value) or value>plan['expires_at'] for value in checked) or result.get('checked_at')!=min(checked) or result.get('expires_at')!=min(min(checked)+600,plan['expires_at']):
            raise ValueError('原运行时结论或时间不能从节点证据重建')
        if fresh and not -5<=time.time()-min(checked)<=600:raise ValueError('原依赖证据已过期')
        return plan,result,assessment

    @staticmethod
    def validate_model_plan(db,payload,plan,fresh=True):
        check_payload(payload)
        fields(plan,('version','recipe_id','revision','recipe_sha256','runtime_task_id','runtime_sha256','runtime_plan','source_id','control_generation','node_id','spec','expires_at','plan_sha256'))
        if type(plan['version']) is not int or plan['version']!=1 or plan['plan_sha256']!=sha({key:value for key,value in plan.items() if key!='plan_sha256'}) or any(plan[key]!=payload[key] for key in PAYLOAD):raise ValueError('模型任务与原计划不符')
        parent,result,assessment=ModelValidationStore.parent(db,plan['runtime_task_id'],fresh=fresh)
        recipe=RecipeStore._read(db,plan['recipe_id'],plan['revision'])
        profile=model_validation_profile(recipe);node=profile['node_id']
        if canonical(parent)!=canonical(plan['runtime_plan']) or sha(result)!=plan['runtime_sha256'] or sha(recipe)!=plan['recipe_sha256'] or recipe['source_id']!=plan['source_id'] or parent['recipe_id']!=recipe['id'] or parent['revision']!=recipe['revision'] or parent['control_generation']!=plan['control_generation'] or plan['node_id']!=node or set(parent['nodes'])!={node} or plan['expires_at']!=result['expires_at']:
            raise ValueError('模型计划与原配方或依赖报告不符')
        spec=plan['spec'];fields(spec,('source','manifest_sha256','profile','expected_boot','transport_pin','component_digest'))
        if canonical(spec['source'])!=canonical(expected_source(recipe['source']['members'][node])) or spec['manifest_sha256']!=parent['assessment_plan']['file_plan']['nodes'][node]['manifest']['manifest_sha256'] or canonical(spec['profile'])!=canonical(profile) or spec['expected_boot']!=assessment['runtimes'][node]['host']['boot_id']:
            raise ValueError('模型目标、来源、权重清单或启动身份不符')
        if any(not isinstance(spec[key],str) or len(spec[key])!=64 or any(char not in '0123456789abcdef' for char in spec[key]) for key in ('transport_pin','component_digest')):raise ValueError('模型控制连接或组件摘要无效')
        if fresh and time.time()>plan['expires_at']:raise ValueError('模型验证准入证据已过期')
        return recipe

    def submit_model(self,actor,key,payload,plan):
        text(actor,200);text(key,200);check_payload(payload);encoded=canonical(payload)
        with self.connect(write=True) as db:
            self.reject_recovery_key(db,actor,key)
            prior=db.execute('SELECT * FROM tasks WHERE actor=? AND idem_key=?',(actor,key)).fetchone()
            if prior is not None:
                if prior['action']!='verify_recipe_model' or prior['payload']!=encoded:raise ValueError('幂等键已被不同请求使用')
                task_id=prior['id']
            else:
                if db.execute('SELECT 1 FROM submission_withdrawals WHERE actor=? AND idem_key=?',(actor,key)).fetchone():raise ValueError('原模型验证提交已撤销')
                self.validate_model_plan(db,payload,plan);task_id=uuid.uuid4().hex
                db.execute('INSERT INTO tasks VALUES (?,?,?,?,?,?,?)',(task_id,actor,key,'verify_recipe_model',encoded,'queued',time.time()))
                db.execute('INSERT INTO model_validation_refs VALUES (?,?)',(task_id,plan['runtime_task_id']))
                db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(task_id,'model-plan',canonical(plan)))
                self._event(db,task_id,'queued','GPU模型验证已持久受理；尚未暂停入口、加载或部署模型')
        return self.get(task_id)


class ModelValidations:
    def __init__(self,store,runtimes,transport):self.store,self.runtimes,self.transport=store,runtimes,transport

    def preview(self,recipe_id,revision,runtime_task_id):
        if self.transport is None:raise ValueError('GPU模型控制连接尚未配置')
        with self.store.connect() as db:parent,result,_=self.store.parent(db,runtime_task_id)
        recipe=self.runtimes.assessments.files.recipes.get_recipe(recipe_id,revision);profile=model_validation_profile(recipe);node=profile['node_id']
        if set(parent['nodes'])!={node}:raise ValueError('此模型验证协议只支持原单节点来源')
        context=self.transport.context([node]);member=recipe['source']['members'][node]
        spec=dict(context['nodes'][node],source=expected_source(member),manifest_sha256=parent['assessment_plan']['file_plan']['nodes'][node]['manifest']['manifest_sha256'],
            profile=profile,expected_boot=result['nodes'][node]['value']['boot_id'])
        plan={'version':1,'recipe_id':recipe_id,'revision':revision,'recipe_sha256':sha(recipe),'runtime_task_id':runtime_task_id,'runtime_sha256':sha(result),
            'runtime_plan':parent,'source_id':recipe['source_id'],'control_generation':context['generation'],'node_id':node,'spec':spec,'expires_at':result['expires_at']}
        plan['plan_sha256']=sha(plan)
        with self.store.connect() as db:self.store.validate_model_plan(db,{key:plan[key] for key in PAYLOAD},plan)
        return plan

    def check_current(self,plan):
        self.runtimes.assessments.check_current(plan['runtime_plan']['assessment_plan'])
        if canonical(self.preview(plan['recipe_id'],plan['revision'],plan['runtime_task_id']))!=canonical(plan):raise ValueError('模型验证来源或控制连接已变化')
        context=self.transport.context([plan['node_id']],write=True)
        if context['generation']!=plan['control_generation'] or canonical(context['nodes'][plan['node_id']])!=canonical({key:plan['spec'][key] for key in ('transport_pin','component_digest')}):raise ValueError('模型执行授权与原计划不符')
