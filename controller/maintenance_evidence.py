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
