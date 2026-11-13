"""完整原计划的内部电源执行；受理不是重启成功，失败只取消原安排。"""
import uuid

from .errors import UnconfirmedNodeAction
from .maintenance_preparation import MaintenancePreparations
from .maintenance_tasks import closed
from .power_transport import REFERENCES


class MaintenancePower(MaintenancePreparations):
    def schedule(self,task_id,node):
        _,plan=self.plan(task_id);self.power_sources(plan)
        params=dict(node_id=node,generation=plan['control_generation'],task_id=task_id,action_id=uuid.uuid4().hex,action=plan['request']['action'],expected_boot=plan['nodes'][node]['expected_boot'])
        request=dict(version=1,id=uuid.uuid4().hex,method='power.schedule',params=params)
        if not self.store.record_power_intent(task_id,node,request,self.authority):raise UnconfirmedNodeAction('原电源意图已存在，不重复安排')
        def admission():
            self.power_sources(plan);self.store.admit_power(task_id,self.authority)
        value=self.power.exchange(node,request,dict(plan['nodes'][node],request=params),admit=admission)
        if value['ok'] is not True:raise UnconfirmedNodeAction('原电源安排未取得确认')
        self.store.record_power_result(task_id,node,value['result'])
        if value['result']['phase']!='arranged':raise UnconfirmedNodeAction('原电源未确认安排，不继续后续节点')

    def execute(self,task_id):
        task,plan=self.plan(task_id)
        if task['status']!='queued':raise ValueError('原维护任务已开始或中断，不能重新执行')
        try:
            self.prepare_services(task_id)
            for node in plan['impact']['power_order']:self.schedule(task_id,node)
            return self.store.record_arrangements(task_id,self.authority)
        except Exception as error:
            # 取消每个已持久化意图，包括“发送前/回执前中断”的同一原动作。
            if self.store.get(task_id)['status'] not in ('queued','cancelled','failed','succeeded','rolled_back'):
                self.store.abort_arrangements(task_id)
                try:self.cancel(task_id,task['actor'],internal=True)
                except Exception as cancel_error:raise UnconfirmedNodeAction('原维护与原取消均未完成；原意图和完整锁仍保留') from cancel_error
            raise UnconfirmedNodeAction('原维护未完成；仅尝试取消原安排，未补发或恢复服务') from error

    def original_power(self,task_id,node,method):
        _,plan=self.plan(task_id);intent=self.store.checkpoints(task_id).get('maintenance-intent:'+node)
        if intent is None:raise ValueError('原电源意图不存在')
        original=intent['request']['params'];request=dict(version=1,id=uuid.uuid4().hex,method=method,params={key:original[key] for key in REFERENCES})
        value=self.power.exchange(node,request,dict(plan['nodes'][node],request=original))
        if value['ok'] is not True:raise UnconfirmedNodeAction('原电源查询或取消尚未确认')
        self.store.record_power_result(task_id,node,value['result']);return value['result']

    def reconcile(self,task_id):
        _,plan=self.plan(task_id);saved=self.store.checkpoints(task_id);nodes={}
        for node in plan['impact']['power_order']:
            if 'maintenance-intent:'+node in saved:nodes[node]=self.original_power(task_id,node,'power.status')
        return dict(schema_version=1,scope='power_arrangements_only',plan_sha256=plan['plan_sha256'],nodes=nodes,services_restored=False,power_confirmed=False,business_verified=False)

    def cancel(self,task_id,actor,*,internal=False):
        task,plan=self.plan(task_id)
        if not internal:self.store.request_cancel(task_id,actor,self.authority)
        if self.store.get(task_id)['status']=='cancelled':return
        saved=self.store.checkpoints(task_id);errors=[]
        for node in reversed(plan['impact']['power_order']):
            if 'maintenance-intent:'+node not in saved:continue
            if closed(saved.get('maintenance-node:'+node,dict(phase='unconfirmed'))):continue
            try:
                value=self.original_power(task_id,node,'power.cancel')
                if not closed(value):raise UnconfirmedNodeAction('原电源取消或timer停止未确认')
            except Exception as error:errors.append(error)
        if errors:
            self.store.abort_arrangements(task_id);raise UnconfirmedNodeAction('部分原电源取消未确认，已继续核对其他节点；保留完整锁') from errors[0]
        try:self.store.finish_cancel(task_id,actor,self.authority)
        except Exception:
            self.store.abort_arrangements(task_id);raise
