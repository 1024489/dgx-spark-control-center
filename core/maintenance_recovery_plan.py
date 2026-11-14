"""将当前已批准模式与维护恢复证据组合为不可执行的候选步骤。"""
import hashlib
import math
import re
import time

from .database import canonical
from .modes import plan_mode, require_recovery_mode_approval


def _digest(value):
    return hashlib.sha256(canonical(value).encode('utf-8')).hexdigest()


def _fresh(value,now):
    return type(value) in (int,float) and math.isfinite(value) and -5 <= now-value <= 30


def _boot(value):
    return isinstance(value,str) and re.fullmatch(r'[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}',value) is not None


def _catalog_matches_registry(catalog,registry):
    if not isinstance(catalog,dict) or catalog.get('registry_revision')!=registry['revision'] or type(catalog.get('registry_revision')) is not int:raise ValueError('恢复目录修订不符')
    nodes=catalog.get('nodes');services=catalog.get('services')
    if not isinstance(nodes,dict) or set(nodes)!=set(registry['nodes']) or not isinstance(services,dict) or set(services)!=set(registry['services']):raise ValueError('恢复目录对象不完整')
    guards=catalog.get('guard_nodes');expected=sorted(k for k,v in registry['nodes'].items() if v['role']=='guard')
    if not isinstance(guards,list) or sorted(guards)!=expected:raise ValueError('恢复保护设备不符')
    for key,spec in registry['nodes'].items():
        node=nodes[key]
        if not isinstance(node,dict) or any(canonical(node.get(field))!=canonical(value) for field,value in spec.items()):raise ValueError('恢复设备登记不符')
    for key,spec in registry['services'].items():
        service=services[key]
        if not isinstance(service,dict) or any(canonical(service.get(field))!=canonical(value) for field,value in spec.items() if field!='allocations'):raise ValueError('恢复服务登记不符')
        allocations={}
        for node,reservation in spec['allocations'].items():
            kind,value=next(iter(reservation.items()));total=nodes[node].get('memory_gib');reserved=nodes[node].get('reserved_memory_gib')
            if kind=='gib':allocations[node]=value
            elif type(total) not in (int,float) or not math.isfinite(total) or total<=0:allocations[node]=None
            elif kind=='fraction':allocations[node]=total*value
            else:allocations[node]=max(0,total-reserved)
        if canonical(service.get('allocations'))!=canonical(allocations):raise ValueError('恢复服务资源分配不符')


def plan_recovery(original,draft,preflight,catalog,mode,approval,*,latest_revision,archived,now=None):
    """仅组合调用方提供的证据；调用方仍须从受信来源重读并在执行时核验。"""
    now=time.time() if now is None else now
    if type(now) not in (int,float) or not math.isfinite(now):raise ValueError('恢复计划时间无效')
    if not isinstance(original,dict) or original.get('plan_sha256')!=_digest({k:v for k,v in original.items() if k!='plan_sha256'}):raise ValueError('原维护计划摘要无效')
    if not isinstance(draft,dict) or draft.get('draft_sha256')!=_digest({k:v for k,v in draft.items() if k!='draft_sha256'}):raise ValueError('原恢复草案摘要无效')
    parent=draft.get('parent_task_id');choice=draft.get('choice')
    if not isinstance(parent,str) or re.fullmatch(r'[0-9a-f]{32}',parent) is None or draft.get('original_plan_sha256')!=original['plan_sha256'] or draft.get('complete') is not False or any(draft.get(k) is not False for k in ('execution_available','services_restored','business_verified')):raise ValueError('原恢复草案或父任务不符')
    if not isinstance(choice,dict) or set(choice)!={'policy','mode_id','revision','approval_id','mode_sha256'} or choice.get('policy')!='approved_mode':raise ValueError('仅已批准模式可生成模式恢复候选')
    if not isinstance(mode,dict) or not isinstance(approval,dict) or type(choice['revision']) is not int or choice['revision']<1:raise ValueError('当前模式或批准无效')
    require_recovery_mode_approval(mode,latest_revision=latest_revision,archived=archived,catalog_revision=original['registry']['revision'],approval=approval)
    if mode.get('id')!=choice['mode_id'] or mode.get('revision')!=choice['revision'] or approval.get('approval_id')!=choice['approval_id'] or approval.get('mode_sha256')!=choice['mode_sha256'] or canonical(draft.get('mode'))!=canonical(mode) or canonical(draft.get('approval'))!=canonical(approval):raise ValueError('当前模式或批准与原草案不符')
    if not isinstance(preflight,dict) or type(preflight.get('schema_version')) is not int or preflight['schema_version']!=2 or preflight.get('scope')!='maintenance_recovery_preflight' or preflight.get('parent_task_id')!=parent or preflight.get('original_plan_sha256')!=original['plan_sha256'] or preflight.get('reason')!='recovery_protocol_unavailable' or any(preflight.get(k) is not False for k in ('execution_available','services_restored','business_verified')):raise ValueError('当前恢复预检查与原维护不符')
    impact=preflight.get('current_impact');before=original['impact']
    if not isinstance(impact,dict) or any(impact.get(k)!=before.get(k) for k in ('registry_sha256','connection_sha256','power_nodes','power_order','affected_nodes','guard_nodes','required_locks')) or not _fresh(impact.get('checked_at'),now):raise ValueError('恢复影响来源或采样无效')
    observations=impact.get('node_observations');boots=impact.get('node_boot_ids');nodes=set(before['affected_nodes'])|set(before['guard_nodes'])
    if not isinstance(observations,dict) or set(observations)!=nodes or not isinstance(boots,dict) or set(boots)!=nodes:raise ValueError('恢复节点观察不完整')
    for node,value in observations.items():
        if not isinstance(value,dict) or value.get('status')!='fresh' or not _fresh(value.get('sampled_at'),now) or not _boot(boots[node]):raise ValueError('恢复节点启动或采样未确认')
    interlocks=preflight.get('power_interlocks')
    if not isinstance(interlocks,dict) or type(interlocks.get('schema_version')) is not int or interlocks['schema_version']!=1 or interlocks.get('parent_task_id')!=parent or interlocks.get('plan_sha256')!=original['plan_sha256'] or not _fresh(interlocks.get('checked_at'),now) or interlocks.get('services_restored') is not False or interlocks.get('business_verified') is not False:raise ValueError('当前电源联锁未核对')
    entries=interlocks.get('nodes');power_nodes=before['power_nodes']
    if not isinstance(entries,dict) or set(entries)!=set(power_nodes):raise ValueError('电源联锁节点不完整')
    blockers=[]
    for node,item in sorted(entries.items()):
        if not isinstance(item,dict) or set(item)!={'state','current_boot'} or item['state'] not in ('no_intent','pending_power','closed','completion_required','released','unknown'):raise ValueError('电源联锁状态无效')
        if item['state'] in ('no_intent','unknown') and item['current_boot'] is not None or item['state'] not in ('no_intent','unknown') and not _boot(item['current_boot']):raise ValueError('电源联锁启动身份无效')
        if item['state'] in ('pending_power','completion_required','unknown'):blockers.append(item['state']+':'+node)
        if item['state'] not in ('no_intent','unknown') and item['current_boot']!=boots[node]:raise ValueError('电源联锁与当前启动身份不一致')
        if item['state']=='released' and item['current_boot']==original['nodes'][node]['expected_boot']:raise ValueError('原启动不能证明电源联锁已收尾')
    conflicts=preflight.get('lock_conflicts');lock_mode=preflight.get('lock_mode')
    if not isinstance(conflicts,dict) or not set(conflicts).issubset(before['required_locks']) or lock_mode not in ('parent','reacquire'):raise ValueError('原维护锁来源无效')
    if conflicts:blockers.append('resource_conflict')
    if lock_mode=='reacquire':blockers.append('parent_locks_reacquire_required')
    _catalog_matches_registry(catalog,original['registry'])
    for node in nodes:
        if catalog['nodes'][node].get('online') is not True or catalog['nodes'][node].get('sampled_at')!=observations[node]['sampled_at']:raise ValueError('恢复目录与原预检查采样不一致')
    rows=impact.get('services');expected_services={row['id'] for row in before['services']}
    if not isinstance(rows,list) or len(rows)!=len(expected_services):raise ValueError('恢复服务观察不完整')
    seen=set()
    for row in rows:
        if not isinstance(row,dict) or not isinstance(row.get('id'),str) or row['id'] not in expected_services or row['id'] in seen or row.get('state')!=catalog['services'][row['id']].get('state'):raise ValueError('恢复服务状态与预检查不一致')
        seen.add(row['id'])
    planned=plan_mode(mode,catalog);required=sorted(set(before['required_locks'])|set(planned['lock_resources'])|{'entry:managed'})
    additional=sorted(set(required)-set(before['required_locks']))
    if additional:blockers.append('additional_locks_required')
    affected={row['id'] for row in before['services']};desired=set(mode['desired'])
    unspecified=sorted(affected-desired);outside=sorted(resource[8:] for resource in planned['lock_resources'] if resource.startswith('service:') and resource[8:] not in affected)
    if unspecified:blockers.append('affected_services_unspecified')
    if outside:blockers.append('outside_impact_recheck_required')
    return dict(schema_version=1,parent_task_id=parent,original_plan_sha256=original['plan_sha256'],draft_id=draft['draft_id'],mode_id=mode['id'],mode_revision=mode['revision'],steps=planned['steps'],required_locks=required,additional_locks=additional,unspecified_affected_services=unspecified,additional_services=sorted(desired-affected),additional_nodes=sorted(set(mode['scope'])-set(before['affected_nodes'])),outside_impact_services=outside,blockers=blockers,execution_available=False,services_restored=False,business_verified=False)
