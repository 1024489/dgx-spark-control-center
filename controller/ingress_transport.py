"""原迁移固定通道；混合文件组查询不依赖普通能力或旧业务摘要。"""
import re
import time
from pathlib import Path

from core.system_versions import finite
from .power_transport import boot, fingerprint
from .recipes import fields
from .runtime_transport import RuntimeControlTransport

CONFIGS={'qwen','deepseek','embedding','embedding-head','embedding-production'}
TARGETS=CONFIGS|{'implementation','entry','manifest','readonly_policy','control_policy','takeover','writer'}
SCOPE=('node_id','generation','boot_id','protected_sha256','containers','writer','component_version','component_digest')
FALSE_FLAGS=('mutations_available','runtime_config_confirmed','services_restored','business_verified')


def sha(value):return isinstance(value,str) and re.fullmatch(r'[0-9a-f]{64}',value) is not None
def migration_id(value):return isinstance(value,str) and re.fullmatch(r'[0-9a-f]{32}',value) is not None


def checked_predecessor(value):
    fields(value,('migration_id','source_sha256','command_revision','ledger_sha256'))
    if not migration_id(value['migration_id']) or not sha(value['source_sha256']) or not sha(value['ledger_sha256']) or type(value['command_revision']) is not int or not 1<=value['command_revision']<=2**31-1:raise ValueError('前驱屏障的身份、来源、序号或账本摘要无效')


def checked_command(value,spec,original_id):
    if not isinstance(value,dict) or value.get('operation') not in ('prepare','apply','rollback'):raise ValueError('原迁移命令元数据无效')
    reconfirmed=('unprepared_source_sha256',) if 'unprepared_source_sha256' in value else ()
    predecessor=('predecessor',) if 'predecessor' in value else ()
    fields(value,('node_id','generation','component_digest','migration_id','source_sha256','command_revision','command_key','operation','expected_boot')+(('plan_sha256',) if value['operation']!='prepare' else ())+reconfirmed+predecessor)
    if reconfirmed and (value['operation']!='rollback' or value.get('plan_sha256') is not None or not sha(value['unprepared_source_sha256'])):raise ValueError('本次来源重新确认只允许无计划撤销')
    if any(value[k]!=spec[k] for k in ('node_id','generation','component_digest','source_sha256')) or value['migration_id']!=original_id or type(value['command_revision']) is not int or not 1<=value['command_revision']<=2**31-1 or not migration_id(value['command_key']) or not boot(value['expected_boot']) or value['operation']!='prepare' and not (sha(value['plan_sha256']) or value['operation']=='rollback' and value['plan_sha256'] is None):raise ValueError('原迁移命令来源、序号或参数不符')
    if predecessor:
        checked_predecessor(value['predecessor'])
        if value['predecessor']['migration_id']==original_id or value['predecessor']['command_revision']>=value['command_revision'] or value['operation'] not in ('prepare','rollback') or value['operation']=='rollback' and value['plan_sha256'] is not None:raise ValueError('继任命令不能更换前驱或绕过原关闭序号')


def checked_observation(value,spec,original_id):
    fields(value,('protocol_version','node_id','generation','component_digest','migration_id','source_sha256','found','status','command','revoked_without_plan'))
    if type(value['protocol_version']) is not int or value['protocol_version']!=2 or type(value['found']) is not bool or any(value[k]!=spec[k] for k in ('node_id','generation','component_digest','source_sha256')) or value['migration_id']!=original_id:raise ValueError('原迁移回执身份或协议不符')
    command=value['command']
    if command is not None:checked_command(command,spec,original_id)
    revoked=value['found'] is False and command is not None and command['operation']=='rollback' and command['plan_sha256'] is None
    if type(value['revoked_without_plan']) is not bool or value['revoked_without_plan']!=revoked:raise ValueError('原迁移未准备撤销边界不符')
    if value['found'] is False:
        if value['status'] is not None:raise ValueError('未找到原计划时不能携带迁移状态')
        return value
    status=value['status'];fields(status,('migration_id','plan_sha256','phase','installed','original_boot','current_boot','target_hashes',*FALSE_FLAGS))
    if command is not None and command['operation']!='prepare' and command['plan_sha256']!=status['plan_sha256']:raise ValueError('原命令不属于该完整迁移计划')
    if status['migration_id']!=original_id or not sha(status['plan_sha256']) or status['phase'] not in ('prepared','needs_attention','installed_closed','rolled_back') or type(status['installed']) is not bool or status['installed']!=(status['phase']=='installed_closed') or status['original_boot']!=spec['expected_boot'] or not boot(status['current_boot']) or any(status[k] is not False for k in FALSE_FLAGS):raise ValueError('原迁移状态、计划或成功边界无效')
    fields(status['target_hashes'],TARGETS)
    if not all(sha(v) for v in status['target_hashes'].values()) or any(status['target_hashes'][label]!=spec['source']['configurations'][label]['after_sha256'] for label in CONFIGS):raise ValueError('原迁移目标不是已核对的完整候选')
    return value


def checked_source(value):
    fields(value,('protocol_version','scope',*SCOPE,'source_sha256','active_mode','configurations','checked_at','host_sources_verified','legacy_adapter_update_required','permission_review_required','permission_findings_count','source_write_guards_satisfied','migration_ready','installed','ingress_migration_protocol',*FALSE_FLAGS))
    if type(value['protocol_version']) is not int or value['protocol_version']!=1 or value['scope']!='ingress_migration_precheck' or value['component_version'] not in ('0.14.0','0.15.0','0.16.0') or not all(sha(value[k]) for k in ('component_digest','protected_sha256','source_sha256')) or not boot(value['boot_id']) or value['source_sha256']!=fingerprint({k:value[k] for k in SCOPE}):raise ValueError('迁移完整来源协议或摘要不符')
    if type(value['ingress_migration_protocol']) is not int or value['ingress_migration_protocol']!=2:raise ValueError('迁移需要明确支持持久命令排序的协议2')
    if value['writer']!=dict(prepared=True,owner='handoff',generation=value['generation']) or value['active_mode'] not in ('head','production') or value['host_sources_verified'] is not True or value['legacy_adapter_update_required'] is not True or value['source_write_guards_satisfied'] is not True or value['permission_review_required'] is not False or type(value['permission_findings_count']) is not int or value['permission_findings_count']!=0 or not finite(value['checked_at']) or any(value[k] is not False for k in (*FALSE_FLAGS,'migration_ready','installed')):raise ValueError('迁移来源不是关闭且完整的handoff基线')
    fields(value['containers'],('qwen','deepseek','embedding'));ids=[]
    for label,item in value['containers'].items():
        fields(item,('id','image','config_sha256','running','bind_sha256','bind_kind'))
        if item['running'] is not False or not all(sha(item[k]) for k in ('id','config_sha256','bind_sha256')) or not isinstance(item['image'],str) or re.fullmatch(r'sha256:[0-9a-f]{64}',item['image']) is None or item['bind_kind']!=('directory' if label=='embedding' else 'file'):raise ValueError('迁移原固定容器必须停止且身份完整')
        ids.append(item['id'])
    if len(set(ids))!=3:raise ValueError('迁移固定容器身份重复')
    fields(value['configurations'],CONFIGS)
    for item in value['configurations'].values():
        fields(item,('before_sha256','after_sha256','candidate_sha256'))
        if not all(sha(v) for v in item.values()):raise ValueError('迁移配置候选摘要不完整')


class IngressMigrationTransport(RuntimeControlTransport):
    @staticmethod
    def enabled(client):
        return client.control.get('ingress_migration') is True and all(client.control.get(key,False) is False for key in ('enabled','runtime_probes','model_probes','downloads','power_maintenance','completion_recovery'))

    def ready(self):
        try:return self.enabled(self.client())
        except (OSError,ValueError):return False

    def catalog(self,write=False):
        client=self.client();node=client.control['roles']['head'];pin=self.pin(client,node);control=fingerprint(client.control)
        if write and not self.enabled(client):raise ValueError('迁移独立开关未启用或其他写通道未关闭')
        response=client.exchange(node,client.request('ingress.describe',{}),30)
        if response['ok'] is not True:raise ValueError('迁移完整来源未确认')
        value=response['result'];checked_source(value)
        if value['node_id']!=node or value['generation']!=client.control['generation'] or not -5<=time.time()-value['checked_at']<=30:raise ValueError('迁移来源节点、代次或时间不符')
        latest=self.client()
        if self.pin(latest,node)!=pin or fingerprint(latest.control)!=control or write and not self.enabled(latest):raise ValueError('迁移来源采样期间本机控制身份或开关改变')
        return dict(node_id=node,generation=value['generation'],component_version=value['component_version'],component_digest=value['component_digest'],transport_pin=pin,control_sha256=control,source_sha256=value['source_sha256'],expected_boot=value['boot_id'],source=value)

    def local_source(self,spec,write):
        fields(spec,('node_id','generation','component_version','component_digest','transport_pin','control_sha256','source_sha256','expected_boot','source'))
        checked_source(spec['source']);client=self.client()
        if spec['node_id']!=client.control['roles']['head'] or spec['generation']!=client.control['generation'] or any(spec[k]!=spec['source'][k] for k in ('node_id','generation','component_version','component_digest','source_sha256')) or spec['expected_boot']!=spec['source']['boot_id'] or not sha(spec['transport_pin']) or not sha(spec['control_sha256']) or self.pin(client,spec['node_id'])!=spec['transport_pin']:raise ValueError('原迁移完整来源、节点或连接身份变化')
        if write and (not self.enabled(client) or fingerprint(client.control)!=spec['control_sha256']):raise ValueError('原迁移控制配置或独立开关变化，未发送写入')
        return client

    def fence(self,spec,original_id):
        if not migration_id(original_id):raise ValueError('读取原接续屏障需要确切编号')
        client=self.local_source(spec,False);params={k:spec[k] for k in ('node_id','generation','component_digest','source_sha256')};params['migration_id']=original_id
        response=client.exchange(spec['node_id'],client.request('ingress.migration.fence',params),30);self.local_source(spec,False)
        if response['ok'] is not True:raise ValueError('当前原撤销屏障未确认，不能推定可接续')
        value=response['result'];fields(value,('protocol_version','scope','node_id','generation','component_digest','predecessor','command','revoked_without_plan'))
        checked_command(value['command'],spec,original_id);checked_predecessor(value['predecessor']);command=value['command'];predecessor=value['predecessor']
        if type(value['protocol_version']) is not int or value['protocol_version']!=1 or value['scope']!='ingress_successor_fence' or any(value[k]!=spec[k] for k in ('node_id','generation','component_digest')) or value['revoked_without_plan'] is not True or command['operation']!='rollback' or command['plan_sha256'] is not None or any(predecessor[k]!=command[k] for k in ('migration_id','source_sha256','command_revision')):raise ValueError('原接续屏障范围、命令或来源不符')
        return value

    def exchange(self,operation,spec,original_id,*,plan_sha256=None,current_boot=None,command_revision=None,command_key=None,admit=None,unprepared_source_sha256=None,predecessor=None):
        if operation not in ('prepare','apply','rollback','status','find') or not migration_id(original_id):raise ValueError('只允许固定原迁移操作和编号')
        write=operation in ('prepare','apply','rollback')
        if operation in ('apply','status') and not sha(plan_sha256) or operation=='rollback' and not (sha(plan_sha256) or plan_sha256 is None) or operation in ('prepare','find') and plan_sha256 is not None or write and not boot(current_boot) or not write and current_boot is not None:raise ValueError('原迁移计划摘要或本次明确启动身份无效')
        if write and (type(command_revision) is not int or not 1<=command_revision<=2**31-1 or not migration_id(command_key)) or not write and (command_revision is not None or command_key is not None):raise ValueError('写入必须绑定持久命令序号和原键；查询不能携带新写意图')
        if unprepared_source_sha256 is not None and (operation!='rollback' or plan_sha256 is not None or not sha(unprepared_source_sha256)):raise ValueError('重新确认来源只用于无计划撤销')
        if predecessor is not None:
            checked_predecessor(predecessor)
            predecessor=dict(predecessor)
            if predecessor['migration_id']==original_id or operation not in ('prepare','rollback','find','status') or operation=='rollback' and plan_sha256 is not None or write and predecessor['command_revision']>=command_revision:raise ValueError('继任操作的前驱或序号不符')
        client=self.local_source(spec,write)
        if operation=='prepare':
            latest=self.catalog(write=True)
            if any(latest[k]!=spec[k] for k in ('node_id','generation','component_version','component_digest','transport_pin','control_sha256','source_sha256','expected_boot')) or current_boot!=spec['expected_boot']:raise ValueError('原迁移准备前完整来源或启动身份变化')
        if write and admit is not None:admit()
        client=self.local_source(spec,write)
        params={k:spec[k] for k in ('node_id','generation','component_digest','source_sha256')};params['migration_id']=original_id
        if write:params.update(expected_boot=current_boot,command_revision=command_revision,command_key=command_key)
        if operation in ('apply','rollback','status'):params['plan_sha256']=plan_sha256
        if unprepared_source_sha256 is not None:params['unprepared_source_sha256']=unprepared_source_sha256
        if predecessor is not None:params['predecessor']=predecessor
        response=client.exchange(spec['node_id'],client.request('ingress.migration.'+operation,params),240 if write else 30)
        self.local_source(spec,False)
        if response['ok'] is not True:raise ValueError('原迁移节点结果未确认，未重发')
        value=checked_observation(response['result'],spec,original_id)
        if predecessor is not None and value['command'] is not None and 'predecessor' in value['command'] and value['command']['predecessor']!=predecessor:raise ValueError('查询回执的继任前驱与本次原屏障不符')
        if write and value['command']!=dict(params,operation=operation):raise ValueError('原迁移写回执不是本次明确有序命令')
        if value['found'] is False:
            if operation!='find' and not (operation=='rollback' and value['revoked_without_plan']):raise ValueError('只有原查询或已排序未准备撤销可报告事务不存在')
            return value
        if plan_sha256 is not None and value['status']['plan_sha256']!=plan_sha256 or write and value['status']['current_boot']!=current_boot:raise ValueError('原迁移计划或本次启动身份不符')
        return value


def configure_ingress_transport(service,root,*,home=None,runner=None):
    service.ingress_transport=None
    if service.read_only or not (Path(root)/'control.json').exists():return
    try:service.ingress_transport=IngressMigrationTransport(root,home=home,**({} if runner is None else {'runner':runner}))
    except (OSError,ValueError):return
