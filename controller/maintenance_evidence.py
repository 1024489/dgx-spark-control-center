"""原电源任务的双读启动证据；不证明命令因果或服务业务恢复。"""
from core.database import canonical
from core.system_versions import finite
from .power_transport import checked_receipt,SCHEDULE
from .recipes import fields


def power_observation(plan,task_id,intents,samples,now):
    if not finite(now) or set(samples)!=set(intents) or not set(intents)<=set(plan['nodes']):raise ValueError('维护启动观察的原节点或时钟不符')
    nodes={};boots={}
    for node,spec in plan['nodes'].items():
        expected=spec['expected_boot'];status='not_arranged';current=None
        if node in intents:
            original=intents[node];fields(original,tuple(SCHEDULE))
            if original['node_id']!=node or original['task_id']!=task_id or original['generation']!=plan['control_generation'] or original['action']!=plan['request']['action'] or original['expected_boot']!=expected:raise ValueError('启动观察与原维护请求不符')
            pair=samples[node]
            if not isinstance(pair,list) or len(pair)!=2:raise ValueError('维护启动观察需要两次原状态')
            for item in pair:
                fields(item,('received_at','receipt','issue'))
                if not finite(item['received_at']) or not -5<=now-item['received_at']<=30 or item['issue'] not in (None,'unavailable','unverified') or (item['receipt'] is None)!=(item['issue'] is not None):raise ValueError('维护启动观察时间或未知原因不符')
                if item['receipt'] is not None:checked_receipt(item['receipt'],original)
            if not 0<=pair[1]['received_at']-pair[0]['received_at']<=5:raise ValueError('维护两次启动观察跨度无效')
            first,last=(item['receipt'] for item in pair);nodes[node]=last
            if any(item['issue']=='unverified' for item in pair):status='unverified'
            elif first is None or last is None:status='unavailable'
            else:
                current=last['current_boot']
                if first['current_boot']!=current:status='boot_unstable'
                elif current==expected:status='original_boot'
                elif plan['request']['action']=='poweroff':status='online_after_poweroff'
                elif all(item['phase'] in ('firing','sent') for item in (first,last)) and all(pair[i]['received_at']>=item['not_before']-5 for i,item in enumerate((first,last))):status='reboot_observed'
                else:status='new_boot_unattributed'
        boots[node]=dict(expected_boot=expected,current_boot=current,status=status,reboot_observed=status=='reboot_observed')
    confirmed=plan['request']['action']=='reboot' and all(value['reboot_observed'] for value in boots.values())
    return dict(schema_version=2,scope='maintenance_power_observation',plan_sha256=plan['plan_sha256'],nodes=nodes,samples=samples,boots=boots,power_confirmed=confirmed,causality_confirmed=False,service_recovery_required=True,services_restored=False,business_verified=False)


def validate_observation(plan,task_id,intents,report,now):
    if not isinstance(report,dict) or canonical(report)!=canonical(power_observation(plan,task_id,intents,report.get('samples',{}),now)):raise ValueError('维护启动观察派生结果或成功边界不符')


def recovery_runtime_observation(plan,observed,boots,now):
    """解释真实只读采样；阻碍条件只供决策，不授予执行许可。"""
    from core.registry import build_catalog
    from .power_transport import boot
    if not isinstance(plan,dict) or plan.get('schema_version')!=2 or not finite(now) or not isinstance(observed,dict) or not isinstance(boots,dict):raise ValueError('恢复运行观察来源无效')
    roles=plan['preparation']['roles'];nodes=set(roles.values())
    if set(observed)!=nodes or set(boots)!=nodes or not all(boot(value) for value in boots.values()):raise ValueError('恢复运行观察节点范围无效')
    for role,node in roles.items():
        sample=observed[node]
        if not isinstance(sample,dict) or sample.get('online') is not True or not finite(sample.get('observed_at')) or not -5<=now-sample['observed_at']<=30:raise ValueError('恢复运行采样离线、缺失或过期')
        group=sample.get('guard') if role=='business' else sample.get('resources')
        if not isinstance(group,dict) or group.get('boot_id')!=boots[node]:raise ValueError('恢复运行观察的启动身份不一致')
    blockers=[];head=roles['head'];worker=roles['worker'];business=roles['business']
    hguard=observed[head].get('guard');wguard=observed[worker].get('guard');bguard=observed[business].get('guard')
    hguard=hguard if isinstance(hguard,dict) else {};wguard=wguard if isinstance(wguard,dict) else {};bguard=bguard if isinstance(bguard,dict) else {}
    gates=hguard.get('gates');gates=gates if isinstance(gates,dict) and set(gates)=={'qwen','deepseek'} else {}
    for key in ('qwen','deepseek'):
        value=gates.get(key)
        if value=='open':blockers.append('entry_open:'+head+':'+key)
        elif value!='blocked':blockers.append('entry_unknown:'+head+':'+key)
    video=wguard.get('video');video=video if isinstance(video,dict) else {}
    for node,label,value in ((worker,'video',video.get('blocked')),(business,'business',bguard.get('blocked'))):
        if value is False:blockers.append('entry_open:'+node+':'+label)
        elif value is not True:blockers.append('entry_unknown:'+node+':'+label)
    route=hguard.get('route');route=route if isinstance(route,dict) else {}
    if route.get('mode') not in ('head','production') or route.get('verified') is not True:blockers.append('route_unknown:'+head)
    elif route['mode']!='head':blockers.append('route_production:'+head)
    business_counts=[bguard.get('active_workflows'),bguard.get('db_running')]
    if any(not finite(value) or value<0 for value in business_counts):blockers.append('business_unknown:'+business)
    elif any(value>0 for value in business_counts):blockers.append('business_active:'+business)
    for role,bindings in (('head',('qwen','deepseek')),('worker',('qwen','embedding','video'))):
        node=roles[role];services=observed[node].get('services');services=services if isinstance(services,dict) else {}
        for binding in bindings:
            item=services.get(binding);item=item if isinstance(item,dict) else {};state=item.get('state');label=node+':'+binding
            if state=='stopped':continue
            if state!='running' or item.get('ready') is not True:blockers.append('service_unknown:'+label);continue
            keys=('running','waiting') if binding=='video' else ('num_requests_running','num_requests_waiting')
            counts=[item.get(key) for key in keys]
            if any(not finite(value) or value<0 for value in counts):blockers.append('queue_unknown:'+label)
            elif any(value>0 for value in counts):blockers.append('queue_active:'+label)
    covered={(head,'qwen'),(head,'deepseek'),(worker,'qwen'),(worker,'embedding'),(worker,'video')}
    for spec in plan['registry']['services'].values():
        for node,binding in spec['members'].items():
            if (node,binding) in covered or spec['driver']=='legacy_route':continue
            covered.add((node,binding));sample=observed.get(node,{});services=sample.get('services') if isinstance(sample,dict) else None;item=services.get(binding) if isinstance(services,dict) else None;item=item if isinstance(item,dict) else {};label=node+':'+binding
            if item.get('state')=='stopped':continue
            if item.get('state')!='running' or item.get('ready') is not True:blockers.append('service_unknown:'+label);continue
            if (node,binding)!=(head,'protected.embedding'):blockers.append('queue_unverified:'+label);continue
            counts=[item.get('num_requests_running'),item.get('num_requests_waiting')]
            if any(not finite(value) or value<0 for value in counts):blockers.append('queue_unknown:'+label)
            elif any(value>0 for value in counts):blockers.append('queue_active:'+label)
    catalog=build_catalog(plan['registry'],observed)
    for key,value in catalog['services'].items():
        if value['state'] not in ('running','stopped'):blockers.append('registered_service_unknown:'+key)
    return dict(scope='maintenance_recovery_runtime_observation',original_plan_sha256=plan['plan_sha256'],current_boot_ids=dict(boots),sampled_at={node:observed[node]['observed_at'] for node in sorted(nodes)},services={key:value['state'] for key,value in sorted(catalog['services'].items())},blockers=sorted(blockers),execution_available=False,services_restored=False,business_verified=False)
