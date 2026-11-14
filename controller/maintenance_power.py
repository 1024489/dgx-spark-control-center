"""完整原计划的内部电源执行；受理不是重启成功，失败只取消原安排。"""
import json
import re
import sqlite3
import subprocess
import time
import uuid

from .errors import UnconfirmedNodeAction
from .maintenance_preparation import MaintenancePreparations
from .maintenance_tasks import closed
from .ingress_schema import require_daemon_lock
from .power_transport import REFERENCES, SCHEDULE, boot, checked_completion, checked_receipt, fingerprint
from .maintenance_transport import PARAMS as PREPARATION_PARAMS
from core.database import canonical
from core.modes import identifier
from core.system_versions import finite
from .recipes import fields, text
from .maintenance_evidence import power_observation, recovery_runtime_observation


def recovery_original_intents(plan,task_id,saved):
    """从同一父任务快照提取固定原意图；不读取节点，也不授权恢复。"""
    if not isinstance(plan,dict) or plan.get('schema_version')!=2 or not isinstance(task_id,str) or re.fullmatch(r'[0-9a-f]{32}',task_id) is None or not isinstance(saved,dict):raise ValueError('原维护计划或检查点无效')
    context=plan['preparation'];roles=context['roles'];nodes=set(roles.values());baseline=saved.get('maintenance-drain-intent',{}).get('entries')
    if not isinstance(baseline,dict) or set(baseline)!=nodes:raise ValueError('原维护排空基线不完整')
    result={node:[] for node in nodes};seen=set();steps=set();generation=plan['control_generation']
    allowed={(node,'block','' if node in plan['impact']['guard_nodes'] else 'all') for node in nodes}
    for key in plan['impact']['dependency_stop_order']:
        spec=plan['registry']['services'][key]
        if 'stop' not in spec['actions']:continue
        if spec['driver']=='legacy_engine':allowed.update((node,'stop','deepseek' if binding=='container.spark-deepseek-v4-flash' else binding) for node,binding in spec['members'].items() if binding in ('qwen','deepseek','embedding','container.spark-deepseek-v4-flash'))
        elif spec['driver']=='legacy_video':allowed.add((spec['node'],'stop','video'))
        elif spec['driver']=='legacy_route':allowed.add((spec['node'],'route','head'))
    action_fields=REFERENCES|{'operation','target','expected_boot','require_blocked'}
    for name,value in saved.items():
        if name.startswith('node-intent:'):
            kind='action';request=value
        elif name.startswith('maintenance-preparation-intent:'):
            kind='maintenance.prepare';fields(value,('request','recorded_at'))
            if not finite(value['recorded_at']):raise ValueError('维护原准备记录时间无效')
            request=value['request']
        elif name.startswith('maintenance-intent:'):
            kind='power.schedule';fields(value,('request','recorded_at'))
            if not finite(value['recorded_at']):raise ValueError('维护原电源记录时间无效')
            request=value['request']
        else:continue
        fields(request,('version','id','method','params'));params=request['params'];keys=action_fields if kind=='action' else PREPARATION_PARAMS if kind=='maintenance.prepare' else SCHEDULE
        fields(params,keys);node=params['node_id'];action=params['action_id']
        if type(request['version']) is not int or request['version']!=1 or request['method']!=kind or not identifier(request['id']) or node not in nodes or params['generation']!=generation or params['task_id']!=task_id or not isinstance(action,str) or re.fullmatch(r'[0-9a-f]{32}',action) is None or action in seen or params['expected_boot']!=baseline[node].get('boot_id') or params['expected_boot']!=context['boot_ids'][node]:raise ValueError('维护原意图身份、范围或启动来源不符')
        if kind=='action':
            step=(node,params['operation'],params['target'])
            if name!='node-intent:'+action or type(params['require_blocked']) is not bool or not all(isinstance(v,str) for v in step) or step not in allowed or step in steps or params['require_blocked']!=(params['operation']!='block'):raise ValueError('维护原排空动作无效')
            steps.add(step)
        elif kind=='maintenance.prepare':
            operation=params['operation']
            if name!='maintenance-preparation-intent:'+node+':'+str(operation) or dict(node_id=node,operation=operation) not in context['operations'] or params['manifest_sha256']!=context['nodes'][node]['description']['manifest_sha256']:raise ValueError('维护原准备步骤不符')
        elif name!='maintenance-intent:'+node or node not in plan['nodes'] or params['action']!=plan['request']['action'] or params['expected_boot']!=plan['nodes'][node]['expected_boot']:raise ValueError('维护原电源步骤不符')
        seen.add(action);result[node].append(dict(kind=kind,params=params))
        if len(result[node])>64:raise ValueError('维护原意图超出节点范围')
    for values in result.values():values.sort(key=lambda value:value['params']['action_id'])
    return json.loads(canonical(result))


class MaintenancePower(MaintenancePreparations):
    def original_interlocks_snapshot(self,task_id,actor):
        """在父任务同一读取事务中冻结计划、全部原检查点和节点意图。"""
        collected={}
        def capture(db):
            _,plan=self.store.task_plan(db,task_id);saved=self.store.checkpoints_db(db,task_id)
            if self.store.registry(db)!=plan['registry']:raise ValueError('原维护登记目录已变化')
            collected.update(checkpoints=saved,intents=recovery_original_intents(plan,task_id,saved))
            self.store.permission(actor,self.authority)
        context=self.store.recovery_parent(task_id,actor,self.authority,verify=capture)
        return json.loads(canonical(dict(context=context,**collected,execution_available=False)))

    def inspect_original_node_interlocks(self,task_id,actor):
        """汇总原父任务与当前三节点联锁，仅生成不可执行证据。"""
        started=time.monotonic();first=self.original_interlocks_snapshot(task_id,actor);plan=first['context']['plan'];roles=plan['preparation']['roles'];nodes=sorted(roles.values());transport=self.transport
        client=transport.client();control=fingerprint(client.control);pins={node:transport.pin(client,node) for node in nodes}
        def sample():
            before=self.store.clock();value=self.service.fleet.collect(nodes,config=transport.topology['fleet']);after=self.store.clock()
            if not finite(before) or not finite(after) or after<before or after-before>30 or not isinstance(value,dict) or set(value)!=set(nodes):raise ValueError('恢复节点采样时间或范围无效')
            result={}
            for role,node in roles.items():
                item=value[node]
                if not isinstance(item,dict) or item.get('online') is not True or not finite(item.get('observed_at')) or not before-30<=item['observed_at']<=after+30:raise ValueError('恢复节点采样不可用或已过期')
                group=item.get('guard') if role=='business' else item.get('resources')
                if not isinstance(group,dict) or not boot(group.get('boot_id')):raise ValueError('恢复节点启动身份未确认')
                result[node]=group['boot_id']
            return result,value
        boots,_=sample();records={}
        for node in nodes:
            if time.monotonic()-started>60:raise ValueError('恢复节点采样已超时')
            records[node]=transport.recovery_interlocks(node,task_id,boots[node],first['intents'][node])
            source=records[node]['source']
            if source['node_id']!=node or source['generation']!=plan['control_generation'] or source['control_sha256']!=control or source['transport_pin']!=pins[node]:raise ValueError('恢复节点证据来源不一致')
        runtime_started=time.monotonic();final_boots,observed=sample()
        if final_boots!=boots:raise ValueError('恢复节点启动身份在采样期间变化')
        runtime=recovery_runtime_observation(plan,observed,boots,self.store.clock())
        for node in nodes:
            current=transport.client();caps=current.capabilities(node);source=records[node]['source']
            if caps.get('component_version')!=source['component_version'] or caps.get('component_digest')!=source['component_digest'] or caps.get('enabled') is not True or caps.get('writer')!=dict(prepared=True,owner='manager',generation=plan['control_generation']) or type(caps.get('maintenance_recovery_interlock_protocol')) is not int or caps['maintenance_recovery_interlock_protocol']!=1 or caps.get('maintenance_recovery_interlocks') is not True:raise ValueError('恢复节点末次组件或控制权已变化')
            latest=transport.client()
            if fingerprint(latest.control)!=control or transport.pin(latest,node)!=pins[node]:raise ValueError('恢复节点末次连接来源已变化')
        def relevant(snapshot):
            copy=json.loads(canonical(snapshot));mode=copy['context']['lock_mode'];saved=copy['checkpoints']
            copy['checkpoints']={key:value for key,value in saved.items() if key not in ('maintenance-observation','maintenance-reboot-evidence') and not (mode=='parent' and key.startswith('maintenance-node:'))}
            return copy
        if relevant(self.original_interlocks_snapshot(task_id,actor))!=relevant(first):raise ValueError('恢复节点核对期间原任务或锁已变化')
        latest=transport.client()
        if fingerprint(latest.control)!=control or any(transport.pin(latest,node)!=pins[node] for node in nodes) or time.monotonic()-started>60:raise ValueError('恢复节点汇总来源或采样期限已变化')
        self.store.permission(actor,self.authority)
        latest=transport.client()
        if fingerprint(latest.control)!=control or any(transport.pin(latest,node)!=pins[node] for node in nodes):raise ValueError('恢复节点最终授权后来源已变化')
        now=self.store.clock();finished=time.monotonic()
        if not finite(now) or finished<runtime_started or finished-started>60 or finished-runtime_started>30 or any(not -5<=now-stamp<=30 for stamp in runtime['sampled_at'].values()):raise ValueError('恢复节点最终采样期限已变化')
        return dict(scope='maintenance_recovery_node_interlocks',parent_task_id=task_id,original_plan_sha256=plan['plan_sha256'],nodes=records,runtime=runtime,execution_available=False,services_restored=False,business_verified=False)

    def preview_power_completion(self,task_id,node,actor,*,daemon_lock,guard=None):
        """按原电源回执和固定节点连接采样；候选不触发节点写入。"""
        context=self.store.recovery_parent(task_id,actor,self.authority);plan=context['plan'];saved=self.store.checkpoints(task_id)
        intent=saved.get('maintenance-intent:'+node)
        if node not in plan['nodes'] or intent is None:raise ValueError('收尾节点没有原电源意图')
        deadline=time.monotonic()+30;report=self.reconcile(task_id,deadline=deadline)
        client=self.power.client();pin=self.power.pin(client,node);control=fingerprint(client.control)
        if pin!=plan['nodes'][node]['transport_pin']:raise ValueError('收尾节点原连接身份已变化')
        statuses=[]
        for _ in range(2):
            status=self.exchange_original(node,'power.status',plan,intent,deadline);checked_receipt(status,intent['request']['params'])
            if status['phase'] not in ('firing','sent') or status['current_boot']==intent['request']['params']['expected_boot']:raise ValueError('原电源发送或新启动尚未确认')
            statuses.append(status)
        if statuses[0]['current_boot']!=statuses[1]['current_boot']:raise ValueError('收尾节点启动身份在采样期间变化')
        sampled_boot=statuses[-1]['current_boot']
        def source(current_plan,current_node):
            if current_node!=node or current_plan!=plan:raise ValueError('收尾原节点或计划已变化')
            latest=self.power.client()
            if time.monotonic()>=deadline or self.power.pin(latest,node)!=pin or fingerprint(latest.control)!=control:raise ValueError('收尾来源或采样期限已变化')
            return dict(control_sha256=control,transport_pin=pin,current_boot=sampled_boot)
        return self.store.create_completion_preview(task_id,node,actor,report,self.authority,source,daemon_lock=daemon_lock,guard=guard)

    def accept_power_completion(self,actor,key,preview_id,plan_sha256):
        """重新观察原电源状态后，在服务守卫中持久受理；不发送节点动作。"""
        text(actor,200);text(key,200)
        guard=self.service.recovery_control_guard;daemon_lock=getattr(self.store,'daemon_lock',None)
        if not callable(guard):raise ValueError('收尾控制来源保护不可用')
        require_daemon_lock(self.store.path.parent,daemon_lock)
        candidate=self.store.get_completion_preview(actor,preview_id)
        if candidate['plan_sha256']!=plan_sha256:raise ValueError('收尾候选摘要不符')
        node=candidate['node_id'];authority=lambda current:self.service.completion_authority(current,node)
        self.store.permission(actor,authority)
        def existing():
            with self.store.connect() as db:
                table=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='maintenance_completion_intents'").fetchone()
                prior=table and db.execute('SELECT 1 FROM maintenance_completion_intents WHERE actor=? AND request_key=?',(actor,key)).fetchone()
            if not prior:return None
            def unavailable(plan,current_node):raise ValueError('原收尾意图已存在，不重新采样')
            return self.store.record_completion_intent(actor,key,preview_id,plan_sha256,authority,unavailable,daemon_lock=daemon_lock,guard=guard)
        prior=existing()
        if prior is not None:return prior
        try:
            source=self.completion_observed_source(actor,candidate,authority)
            return self.store.record_completion_intent(actor,key,preview_id,plan_sha256,authority,source,daemon_lock=daemon_lock,guard=guard)
        except (ValueError,OSError,subprocess.SubprocessError,UnconfirmedNodeAction):
            prior=existing()
            if prior is not None:return prior
            raise

    def completion_observed_source(self,actor,candidate,authority):
        """事务外双读固定节点；结果只可用于受守卫且有时限的受理或领取。"""
        node=candidate['node_id'];context=self.store.recovery_parent(candidate['parent_task_id'],actor,authority);plan=context['plan'];saved=self.store.checkpoints(candidate['parent_task_id']);intent=saved.get('maintenance-intent:'+node)
        if context['lock_mode']!='parent' or node not in plan['nodes'] or intent is None:raise ValueError('原收尾节点、任务或资源锁已变化')
        original=intent['request']['params'];deadline=time.monotonic()+30
        for _ in range(2):
            status=self.exchange_original(node,'power.status',plan,intent,deadline);checked_receipt(status,original)
            if status['phase'] not in ('firing','sent') or status['current_boot']!=candidate['recovery_boot']:raise ValueError('原收尾节点阶段或启动身份已变化')
        def source(current_plan,current_node):
            if current_plan!=plan or current_node!=node or time.monotonic()>=deadline:raise ValueError('原收尾节点、计划或采样期限已变化')
            client=self.power.client()
            return dict(control_sha256=fingerprint(client.control),transport_pin=self.power.pin(client,node),current_boot=status['current_boot'])
        return source

    def replace_power_completion(self,actor,key,preview_id,plan_sha256,replace_id):
        """显式以新候选替换已过期且从未领取的原收尾。"""
        text(actor,200);text(key,200)
        if not isinstance(replace_id,str) or len(replace_id)!=32 or any(c not in '0123456789abcdef' for c in replace_id):raise ValueError('被替换的原收尾编号无效')
        guard=self.service.recovery_control_guard;daemon_lock=getattr(self.store,'daemon_lock',None)
        if not callable(guard):raise ValueError('收尾控制来源保护不可用')
        require_daemon_lock(self.store.path.parent,daemon_lock)
        candidate=self.store.get_completion_preview(actor,preview_id)
        if candidate['plan_sha256']!=plan_sha256:raise ValueError('收尾候选摘要不符')
        authority=lambda current:self.service.completion_authority(current,candidate['node_id'])
        self.store.permission(actor,authority)
        def existing():
            with self.store.connect() as db:
                table=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='maintenance_completion_intents'").fetchone()
                prior=table and db.execute('SELECT 1 FROM maintenance_completion_intents WHERE actor=? AND request_key=?',(actor,key)).fetchone()
            if prior is None:return None
            def unavailable(plan,node):raise ValueError('原收尾替换已存在，不重新采样')
            return self.store.record_completion_intent(actor,key,preview_id,plan_sha256,authority,unavailable,daemon_lock=daemon_lock,guard=guard,replace_id=replace_id)
        prior=existing()
        if prior is not None:return prior
        try:
            source=self.completion_observed_source(actor,candidate,authority)
            return self.store.record_completion_intent(actor,key,preview_id,plan_sha256,authority,source,daemon_lock=daemon_lock,guard=guard,replace_id=replace_id)
        except (ValueError,OSError,subprocess.SubprocessError,UnconfirmedNodeAction):
            prior=existing()
            if prior is not None:return prior
            raise

    def claim_power_completion(self,actor,key):
        """重新观察后领取唯一发送资格；该步骤不发送或重发节点动作。"""
        return self._claim_power_completion(actor,key)

    def _claim_power_completion(self,actor,key,*,dispatch=None):
        text(actor,200);text(key,200)
        guard=self.service.recovery_control_guard;daemon_lock=getattr(self.store,'daemon_lock',None)
        if not callable(guard):raise ValueError('收尾控制来源保护不可用')
        require_daemon_lock(self.store.path.parent,daemon_lock)
        with self.store.connect() as db:
            self.store.permission(actor,self.authority)
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='maintenance_completion_intents'").fetchone() is None:raise ValueError('收尾请求不存在')
            row=db.execute('SELECT preview_id,node_id,status FROM maintenance_completion_intents WHERE actor=? AND request_key=?',(actor,key)).fetchone()
            if row is None or row['status']!='accepted':raise ValueError('收尾请求不存在或已进入发送阶段')
            preview_id,node,_=row
        candidate=self.store.get_completion_preview(actor,preview_id)
        if candidate['node_id']!=node:raise ValueError('原收尾候选节点已变化')
        authority=lambda current:self.service.completion_authority(current,node)
        if dispatch is not None:
            context=self.store.recovery_parent(candidate['parent_task_id'],actor,authority);plan=context['plan']
            if context['lock_mode']!='parent' or node not in plan['nodes']:raise ValueError('原收尾父任务或节点已变化')
            spec=plan['nodes'][node];deadline=time.monotonic()+30;client=self.power.deadline_client(deadline)
            if self.power.pin(client,node)!=spec['transport_pin'] or fingerprint(client.control)!=candidate['control_sha256']:raise ValueError('原收尾连接或控制来源已变化')
            caps=self.power.capabilities(client,node,False)
            if caps['component_digest']!=spec['component_digest'] or caps['component_version']!=spec['component_version'] or caps['component_version'] not in ('0.12.0','0.13.0','0.14.0','0.15.0','0.16.0') or type(caps.get('power_completion_protocol')) is not int or caps['power_completion_protocol']!=1 or type(caps.get('power_completion_cancel_fence')) is not int or caps['power_completion_cancel_fence']!=1 or caps.get('power_completion') is not True or caps.get('enabled') is not True or caps.get('writer')!=dict(prepared=True,owner='manager',generation=plan['control_generation']):raise ValueError('原收尾节点能力或授权未就绪')
        source=self.completion_observed_source(actor,candidate,authority)
        return self.store.claim_completion_intent(actor,key,authority,source,daemon_lock=daemon_lock,guard=guard,_dispatch=dispatch)

    def send_power_completion(self,actor,key):
        """仅唯一领取者发送持久化原请求；回执不明时绝不重发。"""
        def dispatch(claim,plan,original,preview,authorize):
            node=claim['node_id'];spec=dict(plan['nodes'][node],request=original,recovery_control_sha256=preview['control_sha256'])
            try:
                response=self.power.exchange(node,claim['request'],spec,admit=authorize,deadline=time.monotonic()+30)
                if response.get('ok') is not True:raise ValueError('原收尾节点未确认')
            except Exception as error:
                raise UnconfirmedNodeAction('原收尾可能已发送，仅能查询原回执，不能重发') from error
        self._claim_power_completion(actor,key,dispatch=dispatch)
        try:return self.reconcile_power_completion(actor,key)
        except Exception as error:raise UnconfirmedNodeAction('原收尾回执尚未核对，仅能查询原请求，不能重发') from error

    def query_completion_intent(self,actor,key,*,daemon_lock=None,persist=False,guard=None):
        """只查询已领取的原收尾回执；结果未知时不重新发送。"""
        started=time.monotonic();deadline=started+30
        if persist:
            if not callable(guard):raise ValueError('收尾回执来源保护无效')
            require_daemon_lock(self.store.path.parent,daemon_lock)
        with self.store.connect() as db:
            self.store.permission(actor,self.authority)
            row=db.execute('SELECT * FROM maintenance_completion_intents WHERE actor=? AND request_key=?',(actor,key)).fetchone()
            if row is None or row['status']!='sending':raise ValueError('原收尾请求不存在或尚未进入发送阶段')
            frozen=dict(row);request=json.loads(row['request']);task_id=row['parent_task_id'];node=row['node_id']
            candidate=db.execute('SELECT * FROM maintenance_completion_previews WHERE id=? AND actor=?',(row['preview_id'],actor)).fetchone()
            if candidate is None:raise ValueError('原收尾候选不存在')
            candidate=dict(candidate);preview=json.loads(candidate['plan']);payload=json.loads(row['payload'])
            if payload!=dict(preview_id=row['preview_id'],plan_sha256=candidate['sha256']) or preview.get('plan_sha256')!=candidate['sha256'] or fingerprint({k:v for k,v in preview.items() if k!='plan_sha256'})!=candidate['sha256'] or preview.get('preview_id')!=row['preview_id'] or preview.get('actor')!=actor or preview.get('parent_task_id')!=task_id or preview.get('node_id')!=node or preview.get('execution_available') is not False or preview.get('expires_at')!=candidate['expires_at']:raise ValueError('原收尾候选已变化')
        context=self.store.recovery_parent(task_id,actor,self.authority);plan=context['plan']
        if context['lock_mode']!='parent' or node not in plan['nodes']:raise ValueError('原收尾父任务或节点已变化')
        saved=self.store.checkpoints(task_id);intent=saved.get('maintenance-intent:'+node)
        if intent is None:raise ValueError('原电源意图不存在')
        original=intent['request']['params'];params={k:original[k] for k in REFERENCES}
        if preview.get('original_plan_sha256')!=plan['plan_sha256'] or preview.get('original_action_id')!=original['action_id'] or preview.get('transport_pin')!=plan['nodes'][node]['transport_pin']:raise ValueError('原收尾候选与维护计划不符')
        params.update(recovery_id=frozen['id'],recovery_boot=preview.get('recovery_boot'))
        if request!=dict(version=1,id=frozen['id'],method='power.complete',params=params):raise ValueError('原收尾请求关联不符')
        before=self.exchange_original(node,'power.status',plan,intent,deadline);checked_receipt(before,original)
        if before['phase'] not in ('firing','sent') or before['current_boot']!=params['recovery_boot']:raise ValueError('原电源阶段或恢复启动已变化')
        result=self.exchange_original(node,'power.completion',plan,intent,deadline)
        fields(result,('protocol_version','scope',*REFERENCES,'completion'))
        if type(result['protocol_version']) is not int or result['protocol_version']!=1 or result['scope']!='power_interlock_status' or any(result[k]!=original[k] for k in REFERENCES):raise ValueError('原收尾查询关联不符')
        after=self.exchange_original(node,'power.status',plan,intent,deadline);checked_receipt(after,original)
        if after['phase'] not in ('firing','sent') or after['current_boot']!=before['current_boot']:raise ValueError('收尾查询期间启动或阶段变化')
        marker=result['completion']
        if marker is not None:checked_completion(marker,original,params)
        def verify(db):
            current=db.execute('SELECT * FROM maintenance_completion_intents WHERE actor=? AND request_key=?',(actor,key)).fetchone()
            current_candidate=db.execute('SELECT * FROM maintenance_completion_previews WHERE id=? AND actor=?',(frozen['preview_id'],actor)).fetchone()
            if current is None or dict(current)!=frozen or current_candidate is None or dict(current_candidate)!=candidate or self.store.checkpoints_db(db,task_id).get('maintenance-intent:'+node)!=intent:raise ValueError('查询期间原收尾或电源意图已变化')
            self.store.permission(actor,self.authority)
            if self.power.pin(self.power.client(),node)!=plan['nodes'][node]['transport_pin']:raise ValueError('查询期间原节点连接身份已变化')
        if self.store.recovery_parent(task_id,actor,self.authority,verify=verify)!=context or time.monotonic()>=deadline:raise ValueError('原收尾查询期间父任务、锁或期限已变化')
        if persist and marker is not None:
            from core.database import canonical
            with self.store.connect(write=True,exclusive=True) as db, guard() as guard_check:
                if guard_check is not None:
                    if not callable(guard_check):raise ValueError('收尾来源保护检查无效')
                    guard_check()
                require_daemon_lock(self.store.path.parent,daemon_lock)
                task,current_plan=self.store.task_plan(db,task_id);self.store.holds(db,task_id,current_plan)
                if task['status']!='needs_attention' or current_plan!=plan or self.store.registry(db)!=plan['registry']:raise ValueError('收尾保存时原维护任务或登记已变化')
                verify(db);self.store.permission(actor,self.authority)
                if time.monotonic()>=deadline:raise ValueError('原收尾查询已过期')
                name='maintenance-completion:'+node;encoded=canonical(marker)
                existing=db.execute('SELECT payload FROM task_checkpoints WHERE task_id=? AND name=?',(task_id,name)).fetchone()
                if existing is not None and existing[0]!=encoded:raise ValueError('原收尾已记录不同回执')
                if existing is None:db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(task_id,name,encoded))
                if guard_check is not None:guard_check()
                require_daemon_lock(self.store.path.parent,daemon_lock)
                db.commit()
        return dict(parent_task_id=task_id,node_id=node,recovery_id=frozen['id'],state='pending' if marker is None else 'confirmed',receipt=marker,services_restored=False,business_verified=False)

    def reconcile_completion_intent(self,actor,key,*,daemon_lock,guard=None):
        return self.query_completion_intent(actor,key,daemon_lock=daemon_lock,persist=True,guard=guard)

    def reconcile_power_completion(self,actor,key):
        """经服务来源守卫保存原回执；结果未知时只查询，不补发。"""
        guard=self.service.recovery_control_guard;daemon_lock=getattr(self.store,'daemon_lock',None)
        if not callable(guard):raise ValueError('收尾控制来源保护不可用')
        require_daemon_lock(self.store.path.parent,daemon_lock)
        return self.reconcile_completion_intent(actor,key,daemon_lock=daemon_lock,guard=guard)

    def inspect_recovery_interlocks(self,task_id,actor):
        """查询原电源与收尾状态；不发新动作，不授权启动或释放锁。"""
        started=time.monotonic();sampled_at=self.store.clock();context=self.store.recovery_parent(task_id,actor,self.authority);plan=context['plan'];saved=self.store.checkpoints(task_id);nodes={}
        for node in plan['impact']['power_order']:
            intent=saved.get('maintenance-intent:'+node)
            if intent is None:nodes[node]=dict(state='no_intent',current_boot=None);continue
            original=intent['request']['params']
            try:
                status=self.exchange_original(node,'power.status',plan,intent,None);checked_receipt(status,original)
                state='pending_power';current=status['current_boot']
                if closed(status):state='closed'
                elif status['phase'] in ('firing','sent') and current!=original['expected_boot']:
                    result=self.exchange_original(node,'power.completion',plan,intent,None)
                    fields(result,('protocol_version','scope',*REFERENCES,'completion'))
                    if type(result['protocol_version']) is not int or result['protocol_version']!=1 or result['scope']!='power_interlock_status' or any(result[k]!=original[k] for k in REFERENCES):raise ValueError('原电源收尾查询身份不符')
                    after=self.exchange_original(node,'power.status',plan,intent,None);checked_receipt(after,original)
                    if after['current_boot']!=current or after['phase'] not in ('firing','sent'):raise ValueError('电源收尾核对期间启动或阶段变化')
                    marker=result['completion'];state='completion_required'
                    if marker is not None:
                        checked_completion(marker,original)
                        if marker['recovery_boot']!=current:raise ValueError('原收尾不属于当前启动')
                        state='released'
                nodes[node]=dict(state=state,current_boot=current)
            except (ValueError,KeyError,TypeError,OSError,subprocess.SubprocessError,UnconfirmedNodeAction):nodes[node]=dict(state='unknown',current_boot=None)
        def verify_saved(db):
            def relevant(value):return {key:item for key,item in value.items() if key not in ('maintenance-observation','maintenance-reboot-evidence') and not (context['lock_mode']=='parent' and key.startswith('maintenance-node:'))}
            if relevant(self.store.checkpoints_db(db,task_id))!=relevant(saved):raise ValueError('电源联锁核对期间原记录已变化')
            self.store.permission(actor,self.authority)
        if self.store.recovery_parent(task_id,actor,self.authority,verify=verify_saved)!=context:raise ValueError('电源联锁核对期间原任务或资源锁已变化')
        if time.monotonic()-started>30:raise ValueError('电源联锁核对耗时过长，请重新核对')
        return dict(schema_version=1,parent_task_id=task_id,plan_sha256=plan['plan_sha256'],checked_at=sampled_at,nodes=nodes,services_restored=False,business_verified=False)

    def schedule(self,task_id,node,deadline,intents,receipts):
        _,plan=self.plan(task_id);deadline=min(time.monotonic()+10,deadline-20);self.power_sources(plan,deadline=deadline)
        params=dict(node_id=node,generation=plan['control_generation'],task_id=task_id,action_id=uuid.uuid4().hex,action=plan['request']['action'],expected_boot=plan['nodes'][node]['expected_boot'])
        request=dict(version=1,id=uuid.uuid4().hex,method='power.schedule',params=params)
        recorded_at=self.store.clock()
        if not self.store.record_power_intent(task_id,node,request,self.authority):raise UnconfirmedNodeAction('原电源意图已存在，不重复安排')
        intents[node]=dict(request=request,recorded_at=recorded_at)
        def admission():
            self.power_sources(plan,deadline=deadline);self.store.admit_power(task_id,self.authority)
        value=self.power.exchange(node,request,dict(plan['nodes'][node],request=params),admit=admission,deadline=deadline)
        if value['ok'] is not True:raise UnconfirmedNodeAction('原电源安排未取得确认')
        receipts[node]=value['result']
        self.store.record_power_result(task_id,node,value['result'])
        if value['result']['phase']!='arranged':raise UnconfirmedNodeAction('原电源未确认安排，不继续后续节点')
        return value['result']

    def execute(self,task_id):
        task,plan=self.plan(task_id)
        if task['status']!='queued':raise ValueError('原维护任务已开始或中断，不能重新执行')
        deadline=None;intents={};receipts={}
        try:
            self.prepare_services(task_id)
            deadline=time.monotonic()+40
            for node in plan['impact']['power_order']:
                receipt=self.schedule(task_id,node,deadline,intents,receipts)
                deadline=min(deadline,time.monotonic()+receipt['cancel_before']-time.time()-5)
            return self.store.record_arrangements(task_id,self.authority)
        except Exception as error:
            # 取消每个已持久化意图，包括“发送前/回执前中断”的同一原动作。
            abort_error=None
            try:self.store.abort_arrangements(task_id)
            except (sqlite3.Error,ValueError) as failure:abort_error=failure
            try:self.cancel_snapshot(task_id,task['actor'],plan,intents,receipts,finish=abort_error is None)
            except Exception as cancel_error:raise UnconfirmedNodeAction('原维护与原取消均未完成；原意图和完整锁仍保留') from cancel_error
            if abort_error is not None:raise UnconfirmedNodeAction('原安排已尝试撤销，本机中止记录仍未确认，保留锁') from abort_error
            raise UnconfirmedNodeAction('原维护未完成；仅尝试取消原安排，未补发或恢复服务') from error

    def original_power(self,task_id,node,method,*,deadline=None):
        _,plan=self.plan(task_id);intent=self.store.checkpoints(task_id).get('maintenance-intent:'+node)
        if intent is None:raise ValueError('原电源意图不存在')
        value=self.exchange_original(node,method,plan,intent,deadline)
        self.store.record_power_result(task_id,node,value);return value

    def exchange_original(self,node,method,plan,intent,deadline):
        original=intent['request']['params'];request=dict(version=1,id=uuid.uuid4().hex,method=method,params={key:original[key] for key in REFERENCES})
        value=self.power.exchange(node,request,dict(plan['nodes'][node],request=original),deadline=deadline)
        if value['ok'] is not True:raise UnconfirmedNodeAction('原电源查询或取消尚未确认')
        return value['result']

    def reconcile(self,task_id,*,deadline=None,interrupt=None):
        _,plan=self.plan(task_id);saved=self.store.checkpoints(task_id);samples={};intents={}
        for node in plan['impact']['power_order']:
            intent=saved.get('maintenance-intent:'+node)
            if intent is None:continue
            intents[node]=intent['request']['params'];samples[node]=[]
            for _ in range(2):
                if interrupt is not None and interrupt():raise UnconfirmedNodeAction('原状态观察让位于取消或停止')
                value=None;issue=None
                try:value=self.exchange_original(node,'power.status',plan,intent,deadline)
                except (OSError,subprocess.SubprocessError):issue='unavailable'
                except (ValueError,UnconfirmedNodeAction):issue='unverified'
                samples[node].append(dict(received_at=self.store.clock(),receipt=value,issue=issue))
        return power_observation(plan,task_id,intents,samples,self.store.clock())

    def evidence_source(self,plan):
        client=self.power.client()
        for node,spec in plan['nodes'].items():
            if self.power.pin(client,node)!=spec['transport_pin']:raise ValueError('原维护启动观察控制连接或信任来源已变化')

    def cancel(self,task_id,actor,*,request_id=None):
        task,plan=self.plan(task_id);local_error=None
        self.store.permission(actor,self.authority)
        if task['status']=='cancelled':return
        saved=self.store.checkpoints(task_id)
        try:
            current=self.store.request_cancel(task_id,actor,self.authority,**({} if request_id is None else dict(request_id=request_id)))
            if current['status']=='cancelled':return
            saved=current['checkpoints']
        except sqlite3.Error as error:local_error=error
        intents={node:saved['maintenance-intent:'+node] for node in plan['nodes'] if 'maintenance-intent:'+node in saved}
        receipts={node:saved['maintenance-node:'+node] for node in plan['nodes'] if 'maintenance-node:'+node in saved}
        self.cancel_snapshot(task_id,actor,plan,intents,receipts,finish=local_error is None)
        if local_error is not None:raise UnconfirmedNodeAction('原安排已尝试撤销，本机取消请求未确认，保留锁') from local_error

    def cancel_snapshot(self,task_id,actor,plan,intents,receipts,*,finish):
        # 仅使用已经提交的原意图快照；外部撤销全部尝试后才逐一补记SQLite。
        errors=[];results={}
        def cutoff(node):return min(intents[node]['recorded_at']+55,receipts.get(node,{}).get('cancel_before',float('inf')))-5
        nodes=sorted(intents,key=cutoff)
        for node in nodes:
            if closed(receipts.get(node,dict(phase='unconfirmed'))):continue
            try:
                # 原截止只决定紧急顺序；过窗仍须沿原意图查询/停止并建立撤销fence。
                remaining=cutoff(node)-time.time();deadline=time.monotonic()+(min(10,remaining) if remaining>0 else 10)
                value=self.exchange_original(node,'power.cancel',plan,intents[node],deadline);results[node]=value
                if not closed(value):raise UnconfirmedNodeAction('原电源取消或timer停止未确认')
            except Exception as error:errors.append(error)
        for node,value in results.items():
            try:self.store.record_power_result(task_id,node,value)
            except Exception as error:errors.append(error)
        if errors:
            self.store.abort_arrangements(task_id);raise UnconfirmedNodeAction('部分原电源取消未确认，已继续核对其他节点；保留完整锁') from errors[0]
        if not finish:return
        try:self.store.finish_cancel(task_id,actor,self.authority)
        except Exception:
            self.store.abort_arrangements(task_id);raise
