"""GPU模型验证的持久计划、入口排空及仅处理原意图的恢复。"""
import json
import math
import re
import time
import uuid

from core.database import canonical
from core.model_validation import model_validation_profile
from core.model_validation import model_validation_budget
from core.modes import identifier
from agents.model_inference import PREFIX,decode_model_probe_output
from .errors import UnconfirmedNodeAction
from .file_checks import expected_source,sha
from .recipe_runtime import RuntimeStore,dependency_check,validate_node_result
from .recipes import RecipeStore,fields,text,positive

SCHEMA='''CREATE TABLE IF NOT EXISTS model_validation_refs(
 task_id TEXT PRIMARY KEY REFERENCES tasks(id),runtime_task_id TEXT NOT NULL REFERENCES recipe_runtime_refs(task_id));
CREATE TABLE IF NOT EXISTS model_recovery_requests(actor TEXT NOT NULL,request_key TEXT NOT NULL,
 task_id TEXT NOT NULL REFERENCES model_validation_refs(task_id),generation TEXT NOT NULL,status TEXT NOT NULL,at REAL NOT NULL,
 PRIMARY KEY(actor,request_key));'''
PAYLOAD=('recipe_id','revision','runtime_task_id','control_generation','plan_sha256')


def validate_model_result(value,params):
    fields(value,('version','origin','status','reason','action_id','image_id','boot_id','container_id','cleanup_confirmed','profile_sha256','manifest_sha256','probe','model_loaded','inference_confirmed','deployment_verified','deployable','node_id','generation','task_id','source'))
    if type(value['version']) is not int or value['version']!=1 or value['origin']!='isolated_model_validation' or value['status'] not in ('succeeded','failed') or value['cleanup_confirmed'] is not True or any(value[key] is not False for key in ('deployment_verified','deployable')) or any(type(value[key]) is not bool for key in ('model_loaded','inference_confirmed')):raise ValueError('模型节点回执边界或清理未确认')
    if any(canonical(value[key])!=canonical(params[key]) for key in ('node_id','generation','task_id','action_id','source','manifest_sha256')) or value['image_id']!=params['source']['image_id'] or value['boot_id']!=params['expected_boot'] or value['profile_sha256']!=sha(params['profile']):raise ValueError('模型回执与原任务来源目标不符')
    if value['container_id'] is not None and (not isinstance(value['container_id'],str) or not re.fullmatch(r'[0-9a-f]{64}',value['container_id'])):raise ValueError('模型容器身份无效')
    probe=value['probe']
    if probe is not None:
        raw=(PREFIX+canonical(probe)+'\n').encode();probe=decode_model_probe_output(b'\x01\x00\x00\x00'+len(raw).to_bytes(4,'big')+raw)
        if probe['model_config_sha256']!=params['source']['model_config_sha256']:raise ValueError('模型程序配置摘要不符')
    if value['model_loaded'] is not (probe['model_loaded'] if probe else False) or value['inference_confirmed'] is not (probe['inference_confirmed'] if probe else False):raise ValueError('模型加载和推理声明缺少原程序证据')
    if value['status']=='succeeded':
        if probe is None or probe['status']!='succeeded' or value['reason'] is not None or value['container_id'] is None:raise ValueError('模型成功缺少完整GPU证据')
    elif value['reason'] not in {'probe_unconfirmed','source_changed','resource_pressure','memory_unconfirmed','driver_not_started','interrupted'}|({probe['reason']} if probe else set()):raise ValueError('模型失败原因无效')
    return value


def check_payload(payload):
    fields(payload,PAYLOAD)
    text(payload['recipe_id'],128);positive(payload['revision']);text(payload['runtime_task_id'],128)
    if not identifier(payload['control_generation']) or not isinstance(payload['plan_sha256'],str) or len(payload['plan_sha256'])!=64 or any(char not in '0123456789abcdef' for char in payload['plan_sha256']):raise ValueError('模型计划控制权或摘要无效')


class ModelValidationStore(RuntimeStore):
    def __init__(self,path):
        super().__init__(path)
        self.pending_model_recovery_completions={}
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

    def save_model(self,task_id,name,value):
        encoded=canonical(value)
        with self.connect(write=True) as db:
            prior=db.execute('SELECT payload FROM task_checkpoints WHERE task_id=? AND name=?',(task_id,name)).fetchone()
            if prior is not None:
                if prior[0]!=encoded:raise ValueError('原模型检查点不能改写')
            else:db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(task_id,name,encoded))

    def record_model_intent(self,task_id,phase,request):
        fields(request,('version','id','method','params'));params=request['params']
        if phase not in ('block','open','probe') or type(request['version']) is not int or request['version']!=1 or not isinstance(params.get('action_id'),str) or not re.fullmatch(r'[0-9a-f]{32}',params['action_id']):raise ValueError('模型节点意图无效')
        with self.connect(write=True) as db:
            task=db.execute('SELECT action,status,payload FROM tasks WHERE id=?',(task_id,)).fetchone()
            if task is None or task['action']!='verify_recipe_model' or task['status'] not in ('checking','waiting_drain','running','verifying','needs_attention') or phase=='probe' and task['status']!='running':raise ValueError('模型任务不在可写入意图阶段')
            if phase=='probe' and db.execute('SELECT 1 FROM cancel_requests WHERE task_id=?',(task_id,)).fetchone():raise ValueError('原GPU意图受理前已取消，未提交模型加载')
            plan=json.loads(db.execute("SELECT payload FROM task_checkpoints WHERE task_id=? AND name='model-plan'",(task_id,)).fetchone()[0]);self.validate_model_plan(db,json.loads(task['payload']),plan,fresh=phase=='probe')
            resources={'entry:managed','node:'+plan['node_id'],'source:'+plan['source_id']}
            actual={row[0] for row in db.execute('SELECT resource FROM resource_locks WHERE task_id=?',(task_id,))}
            if not resources<=actual:raise ValueError('模型任务缺少原设备和入口锁')
            spec=plan['spec'];expected={'node_id':plan['node_id'],'generation':plan['control_generation'],'task_id':task_id,'action_id':params['action_id'],'expected_boot':spec['expected_boot']}
            if phase=='probe':expected.update({key:spec[key] for key in ('source','manifest_sha256','profile')})
            else:expected.update(operation=phase,target='all',require_blocked=phase=='open')
            if request['method']!=('model.probe' if phase=='probe' else 'action') or canonical(params)!=canonical(expected):raise ValueError('模型节点意图与原计划不符')
            if phase=='probe':
                saved={row['name']:json.loads(row['payload']) for row in db.execute('SELECT name,payload FROM task_checkpoints WHERE task_id=?',(task_id,))}
                admission=saved.get('model-admitted');fields(admission,('at','plan_sha256','observed_at','boot_id','blocked','active','running','waiting','memory'))
                before=saved.get('model-entry-before',{})
                if type(before.get('blocked')) is not bool or before['blocked'] is False and saved.get('model-node:block',{}).get('kind')!='accepted' or admission['plan_sha256']!=plan['plan_sha256'] or admission['boot_id']!=spec['expected_boot'] or admission['blocked'] is not True or type(admission['active']) is not bool:raise ValueError('GPU准入缺少已知原入口及暂停证明')
                if any(type(admission[key]) not in (int,float) or not math.isfinite(admission[key]) or not -5<=time.time()-admission[key]<=30 for key in ('at','observed_at')) or admission['at']>plan['expires_at'] or admission['active'] and any(type(admission[key]) not in (int,float) or admission[key]!=0 for key in ('running','waiting')):raise ValueError('GPU准入资源或排空证据过期或未知')
                model_validation_budget(spec['profile'],admission['memory'])
            if phase=='open':
                saved={row['name']:json.loads(row['payload']) for row in db.execute('SELECT name,payload FROM task_checkpoints WHERE task_id=?',(task_id,))}
                if saved.get('model-entry-before',{}).get('blocked') is not False or saved.get('model-node:block',{}).get('kind')!='accepted' or 'model-intent:probe' in saved and 'model-node:probe' not in saved:raise ValueError('原入口或GPU清理未确认，禁止恢复入口')
            db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(task_id,'model-intent:'+phase,canonical({'request':request,'started_at':time.time()})))

    def attention_model(self,task_id):
        with self.connect(write=True) as db:
            if db.execute("UPDATE tasks SET status='needs_attention' WHERE id=? AND action='verify_recipe_model' AND status NOT IN ('succeeded','failed','cancelled','rolled_back')",(task_id,)).rowcount:self._event(db,task_id,'needs_attention','原GPU或入口动作未确认，保留锁与暂停状态；未重新加载模型')

    def request_cancel(self,task_id):
        if self.get(task_id)['action']!='verify_recipe_model':return super().request_cancel(task_id)
        with self.connect(write=True) as db:
            status=db.execute('SELECT status FROM tasks WHERE id=?',(task_id,)).fetchone()[0]
            if status=='queued':db.execute("UPDATE tasks SET status='cancelled' WHERE id=?",(task_id,));self._event(db,task_id,'cancelled','GPU执行前取消')
            elif status in ('checking','waiting_drain','running','verifying','needs_attention'):
                db.execute('INSERT OR IGNORE INTO cancel_requests VALUES (?,?)',(task_id,time.time()));self._event(db,task_id,status,'已请求取消，等待当前GPU调用结束、清理及原入口恢复')
            else:raise ValueError('当前模型任务阶段不能取消')

    def finish_model(self,task_id,reason=None):
        with self.connect(write=True) as db:
            task=db.execute('SELECT action,status,payload FROM tasks WHERE id=?',(task_id,)).fetchone()
            if task is None or task['action']!='verify_recipe_model' or task['status'] not in ('checking','waiting_drain','running','verifying','needs_attention'):raise ValueError('模型任务不在可结束阶段')
            saved={row['name']:json.loads(row['payload']) for row in db.execute('SELECT name,payload FROM task_checkpoints WHERE task_id=?',(task_id,))};plan=saved['model-plan']
            self.validate_model_plan(db,json.loads(task['payload']),plan,fresh=False)
            for phase in ('block','open','probe'):
                if 'model-intent:'+phase in saved and 'model-node:'+phase not in saved:raise UnconfirmedNodeAction('原模型或入口意图没有确认结果')
            before=saved.get('model-entry-before');block=saved.get('model-node:block');restored=saved.get('model-entry-restored')
            if before is not None and (before['blocked'] is True or block is not None and block['kind']=='accepted'):
                if restored!={'blocked':before['blocked'],'boot_id':plan['spec']['expected_boot']} or before['blocked'] is False and saved.get('model-node:open',{}).get('kind')!='accepted':raise UnconfirmedNodeAction('原入口恢复尚未确认')
            record=saved.get('model-node:probe');value=None
            if record is not None:
                if record['kind']=='result':value=validate_model_result(record['value'],saved['model-intent:probe']['request']['params'])
                elif record['kind']!='rejected':raise UnconfirmedNodeAction('模型清理尚未确认')
            cancelled=db.execute('SELECT 1 FROM cancel_requests WHERE task_id=?',(task_id,)).fetchone() is not None
            passed=reason is None and value is not None and value['status']=='succeeded'
            status='cancelled' if cancelled else 'succeeded' if passed else 'failed'
            checked=saved.get('model-intent:probe',{}).get('started_at',time.time())
            report={'version':1,'plan_sha256':plan['plan_sha256'],'recipe_id':plan['recipe_id'],'revision':plan['revision'],'runtime_task_id':plan['runtime_task_id'],
                'outcome':'cancelled' if cancelled else 'model_inference_confirmed' if passed else 'not_confirmed','reason':reason if reason else value['reason'] if value else 'model_not_started',
                'checked_at':checked,'completed_at':time.time(),'expires_at':checked+600,'node':record,'model_loaded':value['model_loaded'] if value else False,
                'inference_confirmed':value['inference_confirmed'] if value else False,'cleanup_confirmed':True,'entry_restored':True,'deployment_verified':False,'deployable':False}
            db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(task_id,'model-result',canonical(report)))
            db.execute('UPDATE tasks SET status=? WHERE id=?',(status,task_id));db.execute('DELETE FROM resource_locks WHERE task_id=?',(task_id,))
            self._event(db,task_id,status,'GPU动作及原入口收尾已确认；此结果不授予部署资格')

    def model(self,task_id):
        result=self.checkpoints(task_id).get('model-result')
        if result is None:raise ValueError('模型任务尚无完成报告')
        return dict(result,task_id=task_id,expired=time.time()>result['expires_at'])

    @staticmethod
    def _model_recovery_lookup(db,task_id,actor,key,generation,payload):
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='maintenance_completion_intents'").fetchone() and db.execute('SELECT 1 FROM maintenance_completion_intents WHERE actor=? AND request_key=?',(actor,key)).fetchone():raise ValueError('恢复编号已被维护收尾使用')
        from .ingress_schema import has_completion_archive
        if has_completion_archive(db) and db.execute('SELECT 1 FROM maintenance_completion_archives WHERE actor=? AND request_key=?',(actor,key)).fetchone():raise ValueError('恢复编号已被封存的维护收尾使用')
        if db.execute('SELECT 1 FROM tasks WHERE actor=? AND idem_key=?',(actor,key)).fetchone() or db.execute('SELECT 1 FROM runtime_recovery_requests WHERE actor=? AND request_key=?',(actor,key)).fetchone():raise ValueError('恢复编号已被其他任务或CPU恢复占用')
        prior=db.execute('SELECT * FROM model_recovery_requests WHERE actor=? AND request_key=?',(actor,key)).fetchone()
        if prior is not None:
            if prior['task_id']!=task_id or prior['generation']!=generation:raise ValueError('模型恢复编号已被不同请求使用')
            return {'recovery':dict(prior),'withdrawn':False}
        withdrawn=db.execute('SELECT action,payload FROM submission_withdrawals WHERE actor=? AND idem_key=?',(actor,key)).fetchone()
        if withdrawn is not None and (withdrawn['action']!='recover_recipe_model' or withdrawn['payload']!=canonical(payload)):raise ValueError('恢复编号已被不同请求使用')
        return {'recovery':None,'withdrawn':withdrawn is not None}

    def find_model_recovery(self,task_id,actor,key,generation):
        payload=self.recovery_payload(task_id,actor,key,generation)
        with self.connect() as db:return self._model_recovery_lookup(db,task_id,actor,key,generation,payload)

    def withdraw_model_recovery(self,task_id,actor,key,generation):
        payload=self.recovery_payload(task_id,actor,key,generation)
        with self.connect(write=True) as db:
            result=self._model_recovery_lookup(db,task_id,actor,key,generation,payload)
            if result['recovery'] is not None or result['withdrawn']:return result
            db.execute('INSERT INTO submission_withdrawals VALUES (?,?,?,?,?)',(actor,key,'recover_recipe_model',canonical(payload),time.time()))
            return {'recovery':None,'withdrawn':True}

    def request_model_recovery(self,task_id,actor,key,generation):
        payload=self.recovery_payload(task_id,actor,key,generation)
        with self.connect(write=True) as db:
            result=self._model_recovery_lookup(db,task_id,actor,key,generation,payload)
            if result['recovery'] is not None:return result['recovery']
            if result['withdrawn']:raise ValueError('原模型恢复提交已撤销')
            task=db.execute('SELECT action,status,payload FROM tasks WHERE id=?',(task_id,)).fetchone()
            if task is None or task['action']!='verify_recipe_model' or task['status']!='needs_attention' or json.loads(task['payload'])['control_generation']!=generation:raise ValueError('原模型任务或控制权不在可恢复阶段')
            if db.execute("SELECT 1 FROM model_recovery_requests WHERE task_id=? AND status IN ('queued','running')",(task_id,)).fetchone():raise ValueError('原模型任务已有恢复请求')
            db.execute('INSERT INTO model_recovery_requests VALUES (?,?,?,?,?,?)',(actor,key,task_id,generation,'queued',time.time()))
            self._event(db,task_id,'needs_attention','管理员已显式请求原模型清理及入口恢复 · '+key)
            return dict(db.execute('SELECT * FROM model_recovery_requests WHERE actor=? AND request_key=?',(actor,key)).fetchone())

    def complete_model_recovery(self,attempt):
        with self.connect(write=True) as db:db.execute("UPDATE model_recovery_requests SET status='completed' WHERE actor=? AND request_key=?",(attempt['actor'],attempt['request_key']))


class ModelValidations:
    def __init__(self,store,runtimes,transport,*,state_reader=None,clock=time.monotonic,pause=time.sleep,drain_timeout=120):
        self.store,self.runtimes,self.transport=store,runtimes,transport
        self.state_reader=state_reader or self._read_state;self.clock,self.pause,self.drain_timeout=clock,pause,drain_timeout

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

    def _read_state(self,plan):
        fleet=self.runtimes.assessments.files.fleet;node=plan['node_id'];pin=plan['runtime_plan']['assessment_plan']['file_plan']['nodes'][node]['transport_pin']
        if fleet.weight_identity(node)!=pin:raise ValueError('原只读状态连接已变化')
        value=fleet.collect([node])[node]
        if fleet.weight_identity(node)!=pin:raise ValueError('状态读取期间原连接变化')
        return value

    def state(self,plan,admit=False):
        value=self.state_reader(plan);video=value.get('guard',{}).get('video');resources=value.get('resources')
        sampled=value.get('observed_at')
        if value.get('node_id')!=plan['node_id'] or value.get('online') is not True or value.get('identity_matches') is not True or type(sampled) not in (int,float) or not math.isfinite(sampled) or not -5<=time.time()-sampled<=30 or not isinstance(resources,dict) or resources.get('boot_id')!=plan['spec']['expected_boot']:raise ValueError('工作节点身份、启动或新鲜状态未知')
        if not isinstance(video,dict) or type(video.get('blocked')) is not bool or video.get('error') or video.get('service_state') not in ('active','inactive') or video.get('active') is not (video['service_state']=='active'):raise ValueError('原视频入口状态未知')
        if video['active'] and (video.get('gate_loaded') is not True or any(type(video.get(key)) not in (int,float) or not math.isfinite(video[key]) or video[key]<0 for key in ('running','waiting'))):raise ValueError('视频队列未知')
        if admit:
            if value.get('services',{}).get('qwen',{}).get('state')!='stopped':raise ValueError('工作节点问答模型仍在运行或未知')
            model_validation_budget(plan['spec']['profile'],value.get('memory'))
        return value,video

    def receipt(self,plan,intent):
        params=intent['request']['params'];query={key:params[key] for key in ('node_id','generation','task_id','action_id')}
        response=self.transport.exchange(plan['node_id'],{'version':1,'id':uuid.uuid4().hex,'method':'receipt','params':query},plan['spec'])
        record=response.get('result')
        if response.get('ok') is not True or not isinstance(record,dict) or record.get('action_id')!=params['action_id'] or record.get('status')!='succeeded' or not isinstance(record.get('response'),dict) or record['response'].get('ok') is not True:raise UnconfirmedNodeAction('原GPU或入口回执未确认')
        return record['response']

    def save_response(self,task_id,phase,intent,response):
        if response.get('ok') is True:
            value=response['result']
            if phase=='probe':value=validate_model_result(value,intent['request']['params'])
            elif value!={'ok':True}:raise ValueError('原入口回执结构无效')
            record={'kind':'result' if phase=='probe' else 'accepted','value':value}
        elif response.get('error',{}).get('code')=='control_rejected':record={'kind':'rejected'}
        else:raise UnconfirmedNodeAction('原模型或入口动作未确认')
        self.store.save_model(task_id,'model-node:'+phase,record)

    def perform(self,task_id,plan,phase):
        saved=self.store.checkpoints(task_id)
        if 'model-node:'+phase in saved:return saved['model-node:'+phase]
        intent=saved.get('model-intent:'+phase)
        if intent is None:
            spec=plan['spec'];params={'node_id':plan['node_id'],'generation':plan['control_generation'],'task_id':task_id,'action_id':uuid.uuid4().hex,'expected_boot':spec['expected_boot']}
            if phase=='probe':params.update({key:spec[key] for key in ('source','manifest_sha256','profile')})
            else:params.update(operation=phase,target='all',require_blocked=phase=='open')
            request={'version':1,'id':uuid.uuid4().hex,'method':'model.probe' if phase=='probe' else 'action','params':params}
            self.store.record_model_intent(task_id,phase,request);intent=self.store.checkpoints(task_id)['model-intent:'+phase]
            try:
                response=(self.transport.exchange if phase=='probe' else self.transport.entry)(plan['node_id'],request,spec)
                self.save_response(task_id,phase,intent,response)
                return self.store.checkpoints(task_id)['model-node:'+phase]
            except Exception:pass
        try:self.save_response(task_id,phase,intent,self.receipt(plan,intent))
        except Exception as error:raise UnconfirmedNodeAction('原动作回执未知，未重发加载或入口请求') from error
        return self.store.checkpoints(task_id)['model-node:'+phase]

    def restore(self,task_id,plan):
        saved=self.store.checkpoints(task_id);before=saved.get('model-entry-before')
        if before is None or saved.get('model-node:block',{}).get('kind')=='rejected':return
        if 'model-intent:probe' in saved and 'model-node:probe' not in saved:raise UnconfirmedNodeAction('GPU清理未知，保持入口暂停')
        if before['blocked'] is False:
            if saved.get('model-node:block',{}).get('kind')!='accepted':raise UnconfirmedNodeAction('原暂停动作未知')
            if self.perform(task_id,plan,'open')['kind']!='accepted':raise UnconfirmedNodeAction('原入口恢复请求被拒绝')
        _,video=self.state(plan)
        if video['blocked'] is not before['blocked']:raise UnconfirmedNodeAction('原入口状态未恢复')
        self.store.save_model(task_id,'model-entry-restored',{'blocked':before['blocked'],'boot_id':plan['spec']['expected_boot']})

    def run(self,task_id):
        task=self.store.get(task_id)
        if task['action']!='verify_recipe_model' or task['status']!='queued':return
        plan=self.store.checkpoints(task_id)['model-plan']
        try:self.store.claim(task_id,['entry:managed','node:'+plan['node_id'],'source:'+plan['source_id']])
        except ValueError:return
        try:
            self.check_current(plan);state,video=self.state(plan,admit=True)
            self.store.save_model(task_id,'model-entry-before',{'blocked':video['blocked'],'boot_id':plan['spec']['expected_boot'],'observed_at':state['observed_at']})
            if not video['blocked'] and self.perform(task_id,plan,'block')['kind']=='rejected':self.store.finish_model(task_id,'entry_pause_rejected');return
            self.store.transition(task_id,'waiting_drain','原入口已暂停，等待视频队列排空');deadline=self.clock()+self.drain_timeout
            while True:
                state,video=self.state(plan,admit=True)
                if not video['blocked']:raise UnconfirmedNodeAction('工作节点入口不再暂停')
                if self.store.cancel_requested(task_id) or not video['active'] or video['running']==video['waiting']==0:break
                if self.clock()>=deadline:raise ValueError('视频队列在期限内未排空')
                self.pause(2)
            if not self.store.cancel_requested(task_id):
                self.check_current(plan);self.store.save_model(task_id,'model-admitted',{'at':time.time(),'plan_sha256':plan['plan_sha256'],
                    'observed_at':state['observed_at'],'boot_id':plan['spec']['expected_boot'],'memory':state['memory'],
                    **{key:video.get(key) for key in ('blocked','active','running','waiting')}})
                self.store.transition(task_id,'running','开始固定来源GPU模型加载与最小生成');self.perform(task_id,plan,'probe')
            self.restore(task_id,plan);self.store.finish_model(task_id)
        except UnconfirmedNodeAction:self.store.attention_model(task_id)
        except Exception:
            try:self.restore(task_id,plan);self.store.finish_model(task_id,'模型准入或原来源检查未完成')
            except Exception:self.store.attention_model(task_id)

    def recover(self,task_id):
        task=self.store.get(task_id)
        if task['action']!='verify_recipe_model' or task['status']!='needs_attention':raise ValueError('原模型任务不在可恢复阶段')
        plan=self.store.checkpoints(task_id)['model-plan']
        try:
            saved=self.store.checkpoints(task_id)
            if 'model-intent:block' in saved and 'model-node:block' not in saved:self.perform(task_id,plan,'block')
            if 'model-intent:probe' in saved and 'model-node:probe' not in saved:
                intent=saved['model-intent:probe']
                try:self.save_response(task_id,'probe',intent,self.receipt(plan,intent))
                except Exception:
                    request=dict(intent['request'],id=uuid.uuid4().hex,method='model.recover')
                    response=self.transport.exchange(plan['node_id'],request,plan['spec'])
                    if response.get('ok') is not True:raise UnconfirmedNodeAction('原模型清理被拒绝，不能推断原容器不存在')
                    self.save_response(task_id,'probe',intent,response)
            self.restore(task_id,plan);self.store.finish_model(task_id)
        except Exception:self.store.attention_model(task_id)

    def reconcile(self):
        # 单协调服务、单执行线程；只补记已经停止或重启前中断的恢复，不重发远端动作。
        for key,attempt in list(self.store.pending_model_recovery_completions.items()):
            self.store.complete_model_recovery(attempt);self.store.pending_model_recovery_completions.pop(key,None)
        with self.store.connect(write=True) as db:
            db.execute("UPDATE model_recovery_requests SET status='completed' WHERE status='running'")
            queued=[dict(row) for row in db.execute("SELECT * FROM model_recovery_requests WHERE status='queued' ORDER BY at LIMIT 100")]
        for attempt in queued:
            with self.store.connect(write=True) as db:
                task=db.execute('SELECT status FROM tasks WHERE id=?',(attempt['task_id'],)).fetchone()
                if task is None or task['status']!='needs_attention':
                    db.execute("UPDATE model_recovery_requests SET status='completed' WHERE actor=? AND request_key=?",(attempt['actor'],attempt['request_key']));continue
                if db.execute("UPDATE model_recovery_requests SET status='running' WHERE actor=? AND request_key=? AND status='queued'",(attempt['actor'],attempt['request_key'])).rowcount!=1:continue
            try:self.recover(attempt['task_id'])
            finally:
                key=(attempt['actor'],attempt['request_key']);self.store.pending_model_recovery_completions[key]=attempt
                self.store.complete_model_recovery(attempt);self.store.pending_model_recovery_completions.pop(key,None)
