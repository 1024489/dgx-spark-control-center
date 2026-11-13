"""原维护计划内的固定排空与服务停止；不安排电源或恢复入口。"""
import copy

from core.database import canonical
from .legacy import LegacyModeAdapter
from .node_client import NodeController
from .power_transport import boot


class _MaintenanceJournal:
    def __init__(self,store,authority):self.store,self.authority=store,authority
    def record_node_intent(self,task_id,action_id,request):self.store.record_drain_node_intent(task_id,action_id,request,self.authority)
    def checkpoint(self,*args):self.store.checkpoint(*args)


class _MaintenanceClient:
    def __init__(self,client):self.client=client
    def call(self,*args,**kwargs):
        if self.client.control.get('power_maintenance') is not True:raise ValueError('维护电源独立开关未启用')
        return NodeController._recorded_call(self.client,*args,**kwargs)


class MaintenanceDrainAdapter(LegacyModeAdapter):
    def __init__(self,store,task_id,reader,client,roles,authority,*,prepare=None,**kwargs):
        self.store,self.task_id,self.authority=store,task_id,authority
        with store.connect() as db:_,plan=store.task_plan(db,task_id)
        self.plan=copy.deepcopy(plan);self.prepare=prepare
        client.tasks=_MaintenanceJournal(store,authority)
        super().__init__(plan['registry'],reader,_MaintenanceClient(client),roles,cancelled=lambda:store.cancel_requested(task_id),report=lambda message:store.progress(task_id,message),**kwargs)

    def _spec(self,step,**kwargs):
        if step.get('action')!='stop' or step.get('service') not in self.plan['impact']['dependency_stop_order']:raise ValueError('维护只接受原影响范围内停止步骤')
        return super()._spec(step,allow_protected=True)

    def _admit(self):
        with self.store.connect() as db:
            task,plan=self.store.task_plan(db,self.task_id);self.store.holds(db,self.task_id,plan)
            if canonical(plan)!=canonical(self.plan) or task['status'] not in ('checking','waiting_drain') or self.store.cancelled_db(db,self.task_id):raise ValueError('原维护计划或排空阶段已变化')
            self.store.live(db,plan,task['actor'],self.authority)

    def _call(self,node,operation,target='',guarded=False):
        # 阻塞采样完成后再核权；每一步仍由原任务日志在发送前再次核权。
        current=self._state()
        if guarded and not self._queues_idle(current):raise ValueError('最后采样的队列未排空，未执行维护停止')
        self._admit()
        value=self.client.call(node,operation,target,expected_boot=self.origin[node]['boot_id'],require_blocked=guarded)
        if not isinstance(value,dict) or value.get('ok') is not True or operation=='route' and (value.get('verified') is not True or value.get('mode')!=target):raise ValueError('维护固定步骤回执未确认')
        return value

    def run(self):
        with self.store.connect() as db:
            task,plan=self.store.task_plan(db,self.task_id);self.store.holds(db,self.task_id,plan)
            if task['status']!='checking' or canonical(plan)!=canonical(self.plan):raise ValueError('维护排空不能重复执行或恢复补发')
        nodes=set(plan['impact']['affected_nodes'])|set(plan['impact']['guard_nodes'])
        if plan['schema_version']==2 and not callable(self.prepare):raise ValueError('完整维护准备执行尚未绑定，不能降级跳过向量入口')
        if nodes!=set(self.roles.values()) or plan['coordinator_node']!=self.roles['head']:raise ValueError('固定排空入口角色与原影响锁范围不完整')
        steps=[dict(service=key,node=self.registry['services'][key]['node'],action='stop') for key in plan['impact']['dependency_stop_order']]
        for step in steps:self._spec(step)
        current=self._state();entries=current['entries']
        if any(not boot(value['boot_id']) for value in entries.values()) or any(entries[node]['boot_id']!=spec['expected_boot'] for node,spec in plan['nodes'].items()):raise ValueError('原维护启动身份变化')
        self._admit();self.origin=copy.deepcopy(entries)
        self.store.begin_drain(self.task_id,dict(registry_revision=plan['registry']['revision'],entries=entries),self.authority)
        try:
            self.drain(dict(steps=steps))
            if plan['schema_version']==2:self.prepare(self.roles['head'],'vector_block')
            for step in steps:
                current=self._state();self._admit()
                state=current['services'][step['service']]['state']
                if state=='stopped':continue
                if state!='running':raise ValueError('维护服务状态未知，不能自动停止')
                self.apply(step)
            current=self._state();self._admit()
            if not self._queues_idle(current) or any(current['services'][step['service']]['state']!='stopped' for step in steps):raise ValueError('维护队列或服务停止未确认')
            report=dict(drain_verified=True,changes_confirmed=True,boot_ids={node:value['boot_id'] for node,value in current['entries'].items()},reason=None)
            self.store.record_drain_result(self.task_id,report);return report
        except Exception:
            self.store.record_drain_result(self.task_id,dict(drain_verified=False,changes_confirmed=False,boot_ids={},reason='not_confirmed'))
            self.store.transition(self.task_id,'needs_attention','原维护排空或停止未确认，保留入口、意图与锁；未继续电源或恢复')
            raise
