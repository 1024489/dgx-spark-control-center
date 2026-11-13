"""完整原计划内的服务准备；不安排电源、补发中断步骤或自动恢复入口。"""
import uuid

from .errors import UnconfirmedNodeAction
from .maintenance_drain import MaintenanceDrainAdapter


class _FrozenReader:
    def __init__(self,reader,transport,context):self.reader,self.transport,self.context=reader,transport,context
    def collect(self,nodes):
        self.transport._source(self.context,True)
        value=self.reader.collect(nodes,config=self.transport.topology['fleet'])
        self.transport._source(self.context,True);return value


class MaintenancePreparations:
    def __init__(self,service,authority):
        self.service,self.authority=service,authority;self.store=service.maintenance_store
        self.transport,self.power=service.preparation_transport,service.power_transport
        if self.transport is None or self.power is None:raise ValueError('完整维护准备通道尚未配置')

    def plan(self,task_id):
        with self.store.connect() as db:task,plan=self.store.task_plan(db,task_id)
        if plan['schema_version']!=2:raise ValueError('旧维护计划没有完整准备来源，须重新预检查')
        return task,plan

    def admit(self,task_id):
        with self.store.connect(write=True,exclusive=True) as db:
            task,plan=self.store.task_plan(db,task_id);self.store.holds(db,task_id,plan)
            if plan['schema_version']!=2 or task['status'] not in ('checking','waiting_drain','running') or self.store.cancelled_db(db,task_id):raise ValueError('原维护准备已取消或不在可执行阶段')
            self.store.live(db,plan,task['actor'],self.authority)

    def power_sources(self,plan,*,deadline=None):
        for node,spec in plan['nodes'].items():
            current=self.power.catalog(node,write=True,**({} if deadline is None else dict(deadline=deadline)))
            if plan['request']['action'] not in current['actions'] or any(current[key]!=spec[key] for key in ('node_id','generation','component_version','component_digest','transport_pin','control_sha256','helper_sha256','allowed_uid','expected_boot','expires_at')):raise ValueError('原维护电源动作、授权来源或窗口发生变化')

    def run(self,task_id,node,operation):
        _,plan=self.plan(task_id);self.power_sources(plan)
        context=plan['preparation'];params=dict(node_id=node,generation=plan['control_generation'],task_id=task_id,action_id=uuid.uuid4().hex,expected_boot=context['boot_ids'][node],manifest_sha256=context['nodes'][node]['description']['manifest_sha256'],operation=operation)
        request=dict(version=1,id=uuid.uuid4().hex,method='maintenance.prepare',params=params)
        if not self.store.record_preparation_intent(task_id,node,operation,request,self.authority):raise UnconfirmedNodeAction('原准备意图已经存在，未重发')
        def admission():
            self.power_sources(plan);self.admit(task_id)
        try:
            value=self.transport.exchange(node,request,context,admit=admission)
            if 'result' in value:self.store.record_preparation_result(task_id,node,operation,value['result'])
            if value['ok'] is not True or value.get('result',{}).get('phase')!='prepared':raise UnconfirmedNodeAction('原维护准备或回执尚未确认')
            return value['result']
        except UnconfirmedNodeAction:raise
        except Exception as error:raise UnconfirmedNodeAction('原维护准备发送或回执未确认，保留原意图且未重发') from error

    def reconcile(self,task_id,node,operation):
        _,plan=self.plan(task_id);saved=self.store.checkpoints(task_id);intent=saved.get('maintenance-preparation-intent:'+node+':'+operation)
        if intent is None:raise ValueError('没有原维护准备意图可核对')
        original=intent['request']['params'];request=dict(version=1,id=uuid.uuid4().hex,method='maintenance.status',params={k:original[k] for k in ('node_id','generation','task_id','action_id')})
        value=self.transport.exchange(node,request,plan['preparation'],original=original)
        if value['ok'] is not True or value['result']['status']!='succeeded' or value['result']['response'] is None or value['result']['response'].get('ok') is not True:raise UnconfirmedNodeAction('原维护准备仍未确认，未重发')
        result=value['result']['response']['result'];self.store.record_preparation_result(task_id,node,operation,result);return result

    def prepare_services(self,task_id):
        task,plan=self.plan(task_id)
        if task['status']!='queued':raise ValueError('原维护服务准备不能重复执行或中断补发')
        self.power_sources(plan);self.transport.check_context(plan['preparation']);self.store.claim_maintenance(task_id,self.authority)
        def admission():
            self.power_sources(plan);self.admit(task_id)
        try:
            client=self.transport.action_client(self.store,task_id,plan['preparation'],admission);reader=_FrozenReader(self.service.fleet,self.transport,plan['preparation'])
            adapter=MaintenanceDrainAdapter(self.store,task_id,reader,client,plan['preparation']['roles'],self.authority,prepare=lambda node,operation:self.run(task_id,node,operation))
            drain=adapter.run();results={}
            for node in plan['impact']['power_order']:results[node]=self.run(task_id,node,'auxiliary_stop')
            self.admit(task_id);result=dict(schema_version=1,scope='maintenance_services_prepared',drain=drain,preparation=results,services_restored=False,power_confirmed=False,business_verified=False)
            self.store.checkpoint(task_id,'maintenance-services-prepared',result);return result
        except Exception:
            status=self.store.get(task_id)['status']
            if status in ('checking','waiting_drain','running'):self.store.transition(task_id,'needs_attention','原服务准备未完成，保留入口、步骤和锁；没有安排电源或自动恢复')
            raise
