"""版本化固定 RPC；身份由本机套接字的内核凭据决定。"""
import platform
import hashlib
import json
import time
import threading
import uuid
import subprocess
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from agents.readonly_probe import sample
from core.modes import ModeStore, ModeRecoveryApprovals, plan_mode
from core.registry import RegistryStore, build_catalog
from core.database import canonical
from core.system_versions import make_snapshot, finite
from core.maintenance import check_request as maintenance_request, maintenance_impact
from core.maintenance_recovery_plan import plan_recovery
from core.model_sources import digest, resolve_model_source
from .store import TaskStore
from .errors import UnconfirmedNodeAction
from .power_transport import fingerprint
from .configuration_tasks import ACTIONS as CONFIGURATION_ACTIONS, ConfigurationStore, check_payload as configuration_payload
from .alerts import ACTIONS as ALERT_ACTIONS, NODE_METRICS, AlertStore, check_payload as alert_payload
from .fleet import FleetReader, private_file, validate_fleet
from .recipes import RecipeStore
from .file_checks import FileCheckStore, ModelFileChecks, check_payload
from .usage import UsageQueries
from .recipe_assessments import AssessmentStore, RecipeAssessments, check_payload as assessment_payload
from .recipe_runtime import RuntimeStore, RecipeRuntimes, check_payload as runtime_payload
from .model_validation_tasks import ModelValidationStore,ModelValidations,check_payload as model_payload
from .diagnostic_access import DiagnosticAccessStore
from .schedules import ACTIONS as SCHEDULE_ACTIONS, ScheduleStore, check_payload as schedule_payload
from .storage import ACTION as STORAGE_ACTION, StorageStore, StorageJobs, check_payload as storage_payload
from .backup_tasks import ACTIONS as BACKUP_ACTIONS, BackupStore, BackupJobs, CHUNK_BYTES, check_payload as backup_payload
from .download_tasks import ACTION as DOWNLOAD_ACTION, CONTROL_ACTIONS as DOWNLOAD_CONTROLS,DownloadStore,Downloads,check_payload as download_payload,check_control_payload,check_resume_payload
from .maintenance_tasks import MaintenanceStore, ACTION as MAINTENANCE_ACTION, check_payload as maintenance_payload
from .ingress_tasks import ACTION as INGRESS_ACTION, SUCCESSOR_ACTION, IngressRecoveryStore, IngressRecoveryJobs, check_payload as ingress_payload

INGRESS_ACTIONS=(INGRESS_ACTION,'recover_ingress')
INGRESS_RESERVED_ACTIONS=(*INGRESS_ACTIONS,SUCCESSOR_ACTION)


@dataclass(frozen=True)
class Principal:
    identity: str
    role: str


def fields(data, required=(), optional=()):
    if not isinstance(data, dict) or not set(required) <= set(data) or set(data) - set(required) - set(optional):
        raise ValueError('请求参数缺失或包含不支持的字段')


def positive(value, name):
    if type(value) is not int or not 1 <= value <= 2 ** 31 - 1:
        raise ValueError(name + ' 必须为正整数')
    return value


def text(value, name, maximum=200):
    if not isinstance(value, str) or not value or len(value) > maximum or any(ord(c) < 32 for c in value):
        raise ValueError(name + ' 格式无效')
    return value


def recovery_plan_sample_nodes(mode,plan,catalog):
    """包含规划器为共享资源约束读取的所有节点。"""
    locks=plan['required_locks'] if 'required_locks' in plan else plan['lock_resources']
    nodes=set(mode['scope'])|{resource.split(':',1)[1] for resource in locks if resource.startswith(('node:','guard:'))}
    profiles={resource[8:] for resource in locks if resource.startswith('profile:')}
    for service in catalog['services'].values():
        if set(service.get('claims',{}))&profiles:nodes.update(service['allocations'])
    return nodes


def inspect_local():
    return {'system': platform.system(), 'architecture': platform.machine(),
            'sample': sample({'disk_path': '/', 'probes': [], 'diagnostics': True})}


class RPCService:
    READS = {'system.capabilities', 'catalog.get', 'registry.get', 'inventory.get', 'models.source', 'models.weights.preview', 'models.weights.baseline', 'models.weights.baselines', 'recipes.list', 'recipes.get', 'recipes.diff', 'recipes.assessment.preview', 'recipes.assessment.get', 'recipes.assessments', 'modes.list', 'modes.get', 'modes.preflight',
             'recipes.runtime.preview', 'recipes.runtime.get', 'recipes.runtime.recovery.find', 'recipes.model.preview','recipes.model.get','recipes.model.recovery.find', 'tasks.list', 'tasks.find', 'tasks.get', 'tasks.events', 'tasks.result', 'usage.query', 'usage.page', 'usage.csv',
             'alerts.rules', 'alerts.states', 'alerts.list', 'alerts.get', 'alerts.events', 'diagnostics.access.list',
             'schedules.list', 'schedules.get', 'schedules.runs', 'backups.list','backups.get','backups.chunk','backups.access','storage.summary','storage.list','storage.cleanup.preview','storage.node'}
    WRITES = {'registry.save', 'modes.save', 'modes.clone', 'modes.archive', 'modes.delete', 'tasks.submit', 'tasks.withdraw', 'tasks.cancel', 'recipes.runtime.recover', 'recipes.runtime.recovery.withdraw','recipes.model.recover','recipes.model.recovery.withdraw'}
    READS=READS|{'downloads.catalog','downloads.preview','downloads.resume.preview','downloads.assets','downloads.asset','downloads.manifest','maintenance.node','maintenance.impact','maintenance.power.preflight'}
    READS=READS|{'maintenance.preview.get','maintenance.preparation.preflight','maintenance.recovery.preflight','maintenance.recovery.modes','maintenance.recovery.plan','maintenance.recovery.readiness','maintenance.recovery.drafts','maintenance.recovery.draft.get','maintenance.recovery.draft.find','modes.recovery.approval.preview'}
    WRITES=WRITES|{'modes.recovery.approval.approve','modes.recovery.approval.revoke','modes.recovery.approval.fence','maintenance.recovery.draft','maintenance.recovery.draft.withdraw','maintenance.preview','ingress.preview','ingress.recovery.preview','ingress.successor.preview','ingress.successor.recovery.preview'}
    READS=READS|{'ingress.preflight','ingress.preview.get','ingress.recovery.preview.get','maintenance.completion.preview.get','maintenance.completion.find'}
    WRITES=WRITES|{'maintenance.completion.preview','maintenance.completion.accept','maintenance.completion.replace','maintenance.completion.reconcile','maintenance.completion.withdraw'}
    RECIPE_ACTIONS = {'recipe_save': 'save_recipe', 'recipe_clone': 'clone_recipe', 'recipe_archive': 'archive_recipe'}

    def __init__(self, root, snapshot=None, inspector=None, read_only=False, mode_adapter_factory=None):
        self._state_lock=threading.RLock()
        if (Path(root)/'RESTORE_OFFLINE.json').exists() or (Path(root)/'RESTORE_OFFLINE.json').is_symlink():
            raise ValueError('离线恢复目录禁止启动协调服务，请先独立核验并重新纳管')
        if mode_adapter_factory is not None and not callable(mode_adapter_factory):
            raise ValueError('模式执行器必须使用按任务创建适配器的工厂')
        root = Path(root)
        self.tasks = TaskStore(root / 'control.sqlite')
        self.download_store=DownloadStore(root/'control.sqlite');self.download_transport=None;self.role_lookup=lambda actor:None
        self.download_wakeup=threading.Event();self.download_health=lambda:{'status':'not_started','alive':False}
        self.backup_store=BackupStore(root/'control.sqlite')
        self.storage_store=StorageStore(root/'control.sqlite');self.storage_jobs=StorageJobs(self.storage_store)
        self.diagnostic_access = DiagnosticAccessStore(root / 'control.sqlite')
        self.recovery_draft_guard=None
        self.recovery_control_guard=None
        self.modes = ModeStore(root / 'control.sqlite')
        self.recovery_mode_approvals=ModeRecoveryApprovals(root/'control.sqlite')
        self.registry = RegistryStore(root / 'control.sqlite')
        self.maintenance_store=MaintenanceStore(root/'control.sqlite')
        self.ingress_store=IngressRecoveryStore(root/'control.sqlite');self.ingress_transport=None
        self.ingress_wakeup=threading.Event();self.ingress_health=lambda:dict(status='not_started',alive=False)
        self.configurations = ConfigurationStore(root / 'control.sqlite')
        self.alerts = AlertStore(root / 'control.sqlite')
        self.alert_wakeup = threading.Event()
        self.alert_health = lambda: {'status': 'not_started', 'alive': False}
        self.schedules = ScheduleStore(root / 'control.sqlite')
        self.schedule_wakeup = threading.Event()
        self.schedule_health = lambda: {'status': 'not_started', 'alive': False}
        self.recipes = RecipeStore(root / 'control.sqlite')
        self.file_check_store = FileCheckStore(root / 'control.sqlite')
        self.assessment_store = AssessmentStore(root / 'control.sqlite')
        self.runtime_store = RuntimeStore(root / 'control.sqlite')
        self.runtime_transport = None
        self.power_transport=None;self.preparation_transport=None
        self.maintenance_wakeup=threading.Event();self.maintenance_health=lambda:dict(status='not_started',alive=False)
        self.model_validation_store=ModelValidationStore(root/'control.sqlite');self.model_transport=None
        self.usage_queries = UsageQueries(root=root)
        self.fleet = FleetReader(root)
        self.snapshot = snapshot or self.registered_snapshot
        self.inspector = inspector or inspect_local
        self.read_only = read_only
        self.mode_adapter_factory = mode_adapter_factory
        self.control_generation = None
        self.control_message = '模式控制尚未接管'
        manifest = Path(__file__).resolve().parents[1] / 'release.json'
        metadata = json.loads(manifest.read_text()) if manifest.is_file() else {}
        self.component_digest = metadata.get('digest')
        self.server_version = metadata.get('version', '0.72.0')
        self.worker_health = lambda: {'status': 'not_started', 'alive': False}

    def registered_snapshot(self):
        registry = self.registry.get()
        return build_catalog(registry, self.fleet.collect(registry['nodes'])) if registry else {'nodes': {}, 'services': {}}

    def maintenance_impact_with_catalog(self,request,*,include_catalog=False,include_observed=False):
        """维护影响与服务目录共享一次观测；目录只供内部进一步核对。"""
        registry=self.registry.get();maintenance_request(registry,request)
        path=self.fleet.root/'fleet.json'
        def connection():
            try:
                private_file(path);value=json.loads(path.read_text());validate_fleet(value)
            except (OSError,ValueError) as error:raise ValueError('维护预览的节点连接目录未通过校验') from error
            if value['local_node'] not in registry['nodes'] or registry['nodes'][value['local_node']]['role']!='spark':raise ValueError('维护预览需要已登记的Spark协调节点')
            return value
        config=connection();observed=self.fleet.collect(registry['nodes'],config=config)
        with self.tasks.connect() as db:
            locks=[dict(row) for row in db.execute('SELECT resource,task_id FROM resource_locks ORDER BY resource')]
        # SQL读取可能等待；来源复核及新鲜时间必须放在所有数据库读取之后。
        if self.registry.get()!=registry or connection()!=config:raise ValueError('读取维护影响期间登记或节点连接已变化，请重新读取')
        value=maintenance_impact(registry,request,observed,config['local_node'],time.time())
        value['connection_sha256']=hashlib.sha256(canonical(config).encode()).hexdigest()
        value['observed_lock_conflicts']=[row for row in locks if row['resource'] in value['required_locks']]
        value['node_boot_ids']={node:((observed.get(node,{}) or {}).get('guard',{}) or {}).get('boot_id') if registry['nodes'][node]['role']=='guard' else ((observed.get(node,{}) or {}).get('resources',{}) or {}).get('boot_id') for node in set(value['affected_nodes'])|set(value['guard_nodes'])}
        catalog=build_catalog(registry,observed) if include_catalog else None
        return (value,catalog,observed) if include_observed else (value,catalog)

    def maintenance_recovery_plan(self,task_id,draft_id,actor,*,_capture=None):
        """只读生成原草案的候选步骤，最终执行仍需要独立受理与核验。"""
        store=self.maintenance_store;authority=self.maintenance_authority
        draft=store.get_recovery_draft(task_id,draft_id,actor,authority)
        key=draft.get('request_key');choice=draft.get('choice')
        if not isinstance(key,str) or not isinstance(choice,dict) or choice.get('policy')!='approved_mode':raise ValueError('请使用按编号保存的已批准模式草案')
        current=[]
        def verify(db):
            saved=store._find_recovery_draft_db(db,task_id,key,actor)
            if saved is None or canonical(saved)!=canonical(draft):raise ValueError('原恢复草案已变化')
            mode,_,_=ModeRecoveryApprovals.current(db,choice['mode_id'],choice['revision'])
            approval=ModeRecoveryApprovals.active_db(db,choice['mode_id'],choice['revision'])
            state=(mode,approval)
            if current and canonical(current[0])!=canonical(state):raise ValueError('恢复模式或批准已变化')
            if not current:current.append(state)
        original=store.recovery_parent(task_id,actor,authority,verify=verify);plan=original['plan']
        if self.power_transport is None or self.preparation_transport is None:raise ValueError('电源联锁核对能力未就绪')
        interlocks=self.maintenance_jobs.inspect_recovery_interlocks(task_id,actor)
        if _capture is None:impact,catalog=self.maintenance_impact_with_catalog(plan['request'],include_catalog=True)
        else:
            impact,catalog,observed=self.maintenance_impact_with_catalog(plan['request'],include_catalog=True,include_observed=True)
            _capture.append(observed)
        preflight=dict(schema_version=2,scope='maintenance_recovery_preflight',parent_task_id=task_id,original_plan_sha256=plan['plan_sha256'],lock_mode=original['lock_mode'],lock_conflicts=original['lock_conflicts'],current_impact=impact,power_interlocks=interlocks,execution_available=False,reason='recovery_protocol_unavailable',services_restored=False,business_verified=False)
        def verify_final(db):
            verify(db)
            if store.registry(db)!=plan['registry']:raise ValueError('恢复计划期间登记目录已变化')
            path=self.fleet.root/'fleet.json'
            try:private_file(path);config=json.loads(path.read_text());validate_fleet(config)
            except (OSError,ValueError) as error:raise ValueError('恢复计划连接来源无效') from error
            if hashlib.sha256(canonical(config).encode()).hexdigest()!=impact['connection_sha256']:raise ValueError('恢复计划期间连接来源已变化')
        if store.recovery_parent(task_id,actor,authority,verify=verify_final)!=original:raise ValueError('恢复计划期间原任务或锁已变化')
        mode,approval=current[0]
        result=plan_recovery(plan,draft,preflight,catalog,mode,approval,latest_revision=mode['revision'],archived=False)
        if store.recovery_parent(task_id,actor,authority,verify=verify_final)!=original:raise ValueError('恢复计划交付前原任务或锁已变化')
        required_nodes=recovery_plan_sample_nodes(mode,result,catalog)
        if not required_nodes.issubset(catalog['nodes']):raise ValueError('恢复计划节点范围不完整')
        now=time.time();stamps=[impact['checked_at'],interlocks['checked_at']]+[item['sampled_at'] for item in impact['node_observations'].values()]+[catalog['nodes'][node].get('sampled_at') for node in required_nodes]
        if not finite(now) or any(not finite(value) or not -5<=now-value<=30 for value in stamps):raise ValueError('恢复计划采样已过期')
        result.update(preflight=preflight,checked_at=now,expires_at=min(value+30 for value in stamps))
        return result

    def maintenance_recovery_readiness(self,task_id,draft_id,actor):
        """核对批准候选与节点/现场证据；不受理任务或授予恢复权限。"""
        started=time.monotonic();first=self.maintenance_recovery_plan(task_id,draft_id,actor)
        evidence=self.maintenance_jobs.inspect_original_node_interlocks(task_id,actor)
        captured=[];latest=self.maintenance_recovery_plan(task_id,draft_id,actor,_capture=captured)
        stable=lambda value:{key:item for key,item in value.items() if key not in ('preflight','checked_at','expires_at')}
        if canonical(stable(first))!=canonical(stable(latest)):raise ValueError('恢复候选步骤、批准或影响已变化')
        fields(evidence,('scope','parent_task_id','original_plan_sha256','nodes','runtime','execution_available','services_restored','business_verified'))
        if evidence['scope']!='maintenance_recovery_node_interlocks' or evidence['parent_task_id']!=task_id or evidence['original_plan_sha256']!=latest['original_plan_sha256'] or any(evidence[key] is not False for key in ('execution_available','services_restored','business_verified')):raise ValueError('恢复节点证据与原任务不符')
        preflight=latest['preflight'];impact=preflight['current_impact'];boots=impact['node_boot_ids'];nodes=evidence['nodes'];runtime=evidence['runtime']
        fields(runtime,('scope','original_plan_sha256','current_boot_ids','sampled_at','services','blockers','execution_available','services_restored','business_verified'))
        if runtime['scope']!='maintenance_recovery_runtime_observation' or runtime['original_plan_sha256']!=latest['original_plan_sha256'] or runtime['current_boot_ids']!=boots or any(runtime[key] is not False for key in ('execution_available','services_restored','business_verified')) or not isinstance(runtime['sampled_at'],dict) or set(runtime['sampled_at'])!=set(boots) or not isinstance(runtime['services'],dict) or not isinstance(runtime['blockers'],list) or not all(isinstance(item,str) and len(item)<=256 for item in runtime['blockers']):raise ValueError('恢复现场观察范围或结论无效')
        if not isinstance(nodes,dict) or set(nodes)!=set(boots):raise ValueError('恢复节点联锁范围不完整')
        stamps=[first['expires_at']-30,latest['expires_at']-30,*runtime['sampled_at'].values()]
        power=preflight['power_interlocks']['nodes']
        for node,record in nodes.items():
            value=record.get('evidence') if isinstance(record,dict) else None
            if not isinstance(value,dict) or value.get('node_id')!=node or value.get('task_id')!=task_id or value.get('current_boot')!=boots[node] or value.get('scope')!='maintenance_recovery_interlocks' or value.get('runtime_ledger_checked') is not True or any(value.get(key) is not False for key in ('runtime_driver_verified','current_services_verified','execution_available','services_restored','business_verified')):raise ValueError('恢复节点回执与现场不符')
            if node in power:
                state=power[node]['state'];matches={'no_intent':('no_intent',),'closed':('cancelled','rejected'),'released':('released',)}
                if value.get('power_state') not in matches.get(state,()):raise ValueError('恢复电源与节点原联锁状态不一致')
            elif value.get('power_state')!='no_intent':raise ValueError('恢复非电源节点出现原电源意图')
            stamps.append(value.get('checked_at'))
        for row in impact['services']:
            if runtime['services'].get(row['id'])!=row['state']:raise ValueError('恢复候选与当前服务状态不一致')
        store=self.maintenance_store;authority=self.maintenance_authority;draft=store.get_recovery_draft(task_id,draft_id,actor,authority)
        def verify_current(db):
            saved=store._find_recovery_draft_db(db,task_id,draft['request_key'],actor)
            if saved is None or canonical(saved)!=canonical(draft):raise ValueError('恢复草案已变化')
            choice=draft['choice'];mode,_,_=ModeRecoveryApprovals.current(db,choice['mode_id'],choice['revision']);approval=ModeRecoveryApprovals.active_db(db,choice['mode_id'],choice['revision'])
            if canonical(mode)!=canonical(draft['mode']) or canonical(approval)!=canonical(draft['approval']):raise ValueError('恢复模式或批准已变化')
        parent=store.recovery_parent(task_id,actor,authority,verify=verify_current);plan=parent['plan']
        if plan['plan_sha256']!=latest['original_plan_sha256'] or len(captured)!=1:raise ValueError('恢复父计划或最终采样不符')
        from .maintenance_evidence import recovery_runtime_observation
        fresh_samples={node:captured[0][node] for node in boots};runtime=recovery_runtime_observation(plan,fresh_samples,boots,time.time())
        transport=self.preparation_transport;client=transport.client();control=fingerprint(client.control)
        for node,record in nodes.items():
            source=record.get('source')
            if not isinstance(source,dict) or source.get('node_id')!=node or source.get('generation')!=plan['control_generation'] or source.get('control_sha256')!=control or source.get('transport_pin')!=transport.pin(client,node):raise ValueError('恢复节点连接或控制来源已变化')
            caps=client.capabilities(node)
            if caps.get('component_version')!=source.get('component_version') or caps.get('component_digest')!=source.get('component_digest') or caps.get('enabled') is not True or caps.get('writer')!=dict(prepared=True,owner='manager',generation=plan['control_generation']) or type(caps.get('maintenance_recovery_interlock_protocol')) is not int or caps['maintenance_recovery_interlock_protocol']!=1 or caps.get('maintenance_recovery_interlocks') is not True:raise ValueError('恢复节点末次组件或控制权变化')
        if store.recovery_parent(task_id,actor,authority,verify=verify_current)!=parent:raise ValueError('恢复节点核对期间父任务或锁已变化')
        stamps.extend(runtime['sampled_at'].values());store.permission(actor,authority)
        current=transport.client()
        if fingerprint(current.control)!=control or any(transport.pin(current,node)!=nodes[node]['source']['transport_pin'] for node in nodes):raise ValueError('恢复节点最终连接来源已变化')
        now=time.time();end=time.monotonic()
        if not finite(now) or end<started or end-started>60 or any(not finite(stamp) or not -5<=now-stamp<=30 for stamp in stamps):raise ValueError('恢复候选或现场采样已过期')
        return dict(candidate=latest,runtime=runtime,blockers=sorted(set(latest['blockers'])|set(runtime['blockers'])),evidence_sha256=hashlib.sha256(canonical(dict(candidate=latest,node_evidence=evidence,runtime=runtime)).encode()).hexdigest(),checked_at=now,expires_at=min(stamp+30 for stamp in stamps),execution_available=False,services_restored=False,business_verified=False)

    @property
    def read_only(self):
        with self._state_lock:return self._read_only

    @read_only.setter
    def read_only(self,value):
        with self._state_lock:self._read_only=value

    @property
    def role_lookup(self):
        with self._state_lock:return self._role_lookup

    @role_lookup.setter
    def role_lookup(self,value):
        with self._state_lock:self._role_lookup=value

    def poll_schedules(self, roles, *, now=None):
        return self.schedules.tick(roles,read_only=self.read_only,execute_modes=self.execute_modes,generation=self.control_generation,now=now)

    def scheduled_task_rejection(self, task_id, roles, *, now=None, completion_only=False):
        def authority(action):
            ready=self.execute_modes if action=='apply_mode' else False
            return {'read_only':self.read_only,'execute_modes':ready,'generation':self.control_generation,
                    'roles':roles() if callable(roles) else roles}
        return self.schedules.task_rejection(task_id,authority,now=now,completion_only=completion_only)

    def poll_alerts(self, *, now=None):
        rules = [rule for rule in self.alerts.rules() if rule['document']['enabled']]
        catalog = self.registry.get(); nodes = set()
        if catalog is not None:
            for rule in rules:
                if rule['catalog_revision'] != catalog['revision']: continue
                document = rule['document']; target = document['target']
                if document['metric'] in NODE_METRICS:
                    if target in catalog['nodes']: nodes.add(target)
                elif target in catalog['services']:
                    service = catalog['services'][target]
                    nodes.update([service['node']] if document['metric'] == 'queue_waiting' else service['members'])
        observed = self.fleet.collect(sorted(nodes)) if nodes else {}
        self.alerts.evaluate(self.registry.get(), observed, now=now, rule_revisions={rule['id']: rule['revision'] for rule in rules})
        return {'rules': len(rules), 'sampled_nodes': len(nodes)}

    def model_source(self, service_id, revision):
        service_id = text(service_id, '服务 ID', 128); revision = positive(revision, '登记目录修订')
        registry = self.registry.get()
        if registry is None or registry['revision'] != revision: raise ValueError('登记目录已变化，请刷新后重新确认模型来源')
        service = registry['services'].get(service_id)
        if not service or service['driver'] != 'legacy_engine': raise ValueError('来源服务未登记为支持的模型引擎')
        nodes = self.fleet.inventory(service['members'])
        if self.registry.get()['revision'] != revision: raise ValueError('采集期间登记目录已变化，请重新确认模型来源')
        return resolve_model_source(registry, nodes, service_id)

    @property
    def file_checks(self):
        return ModelFileChecks(self.file_check_store, self.recipes, self.registry, self.fleet, self.model_source)

    @property
    def recipe_assessments(self):
        return RecipeAssessments(self.assessment_store,self.file_checks)

    @property
    def recipe_runtimes(self):
        return RecipeRuntimes(self.runtime_store,self.recipe_assessments,self.runtime_transport)

    @property
    def verify_recipe_runtime(self):
        return not self.read_only and self.runtime_transport is not None and self.runtime_transport.ready()

    @property
    def model_validations(self):return ModelValidations(self.model_validation_store,self.recipe_runtimes,self.model_transport)

    @property
    def verify_recipe_model(self):return not self.read_only and self.model_transport is not None and self.model_transport.ready()

    @staticmethod
    def recipe_payload(action, payload):
        if action == 'recipe_save':
            fields(payload, ('service_id', 'catalog_revision', 'source_fingerprint', 'document'), ('recipe_id', 'expected_revision'))
            text(payload['service_id'], '服务 ID', 128); positive(payload['catalog_revision'], '登记目录修订')
            if not digest(payload['source_fingerprint']): raise ValueError('来源预览指纹无效')
            fields(payload['document'], ('name', 'description', 'overrides'))
            if ('recipe_id' in payload) != ('expected_revision' in payload): raise ValueError('编辑配方需要明确ID及修订')
            if 'recipe_id' in payload: text(payload['recipe_id'], '配方 ID', 128); positive(payload['expected_revision'], '修订')
        elif action == 'recipe_clone':
            fields(payload, ('recipe_id', 'revision', 'name'))
            text(payload['recipe_id'], '配方 ID', 128); positive(payload['revision'], '修订'); text(payload['name'], '名称', 80)
        elif action == 'recipe_archive':
            fields(payload, ('recipe_id', 'expected_revision'))
            text(payload['recipe_id'], '配方 ID', 128); positive(payload['expected_revision'], '修订')

    @property
    def backup_jobs(self):return BackupJobs(self.backup_store,{'version':self.server_version,'digest':self.component_digest})

    @property
    def download_enabled(self):return not self.read_only and self.download_transport is not None and self.download_transport.ready()

    def download_authority(self,actor):
        return dict(role=self.role_lookup(actor),read_only=self.read_only,downloads=self.download_enabled,generation=self.download_transport.topology['generation'] if self.download_transport is not None else None)

    def maintenance_authority(self,actor):
        enabled=self.power_transport is not None and self.power_transport.ready() and self.preparation_transport is not None and self.preparation_transport.ready()
        health=self.maintenance_health();ready=not self.read_only and self.power_transport is not None and self.preparation_transport is not None and health.get('alive') is True and health.get('status')=='ready'
        value=dict(read_only=self.read_only,power_maintenance=enabled,execution_ready=ready,generation=self.power_transport.topology['generation'] if self.power_transport is not None else None)
        value['role']=self.role_lookup(actor)
        return value

    def completion_authority(self,actor,node):
        """收尾受理须在来源守卫内调用；只读取当前身份与本机配置。"""
        from .power_transport import fingerprint
        transport=self.power_transport
        if transport is None:raise ValueError('收尾固定电源通道不可用')
        client=transport.client()
        if node not in (client.control['roles']['head'],client.control['roles']['worker']):raise ValueError('收尾节点不是登记的 Spark 控制节点')
        health=self.maintenance_health();read_only=self.read_only
        return dict(role=self.role_lookup(actor),read_only=read_only,
                    completion_recovery_enabled=not read_only and client.control['enabled'] is True and client.control.get('completion_recovery') is True,
                    execution_ready=not read_only and health.get('alive') is True and health.get('status')=='ready',
                    generation=client.control['generation'],control_sha256=fingerprint(client.control),transport_pin=transport.pin(client,node))

    @property
    def completion_recovery_enabled(self):
        if self.read_only or self.power_transport is None or self.preparation_transport is None or not callable(self.recovery_control_guard):return False
        try:
            control=self.power_transport.client().control;health=self.maintenance_health()
            return control['enabled'] is True and control.get('completion_recovery') is True and health.get('alive') is True and health.get('status')=='ready'
        except (OSError,ValueError,AttributeError):return False

    @property
    def ingress_flag(self):
        if self.read_only or self.ingress_transport is None:return False
        try:return self.ingress_transport.client().control.get('ingress_migration') is True
        except (OSError,ValueError):return False

    def ingress_authority(self,actor):
        transport=self.ingress_transport;enabled=transport is not None and transport.ready();health=self.ingress_health();role=self.role_lookup(actor)
        return dict(role=role,read_only=self.read_only,ingress_migration=not self.read_only and enabled,execution_ready=not self.read_only and health.get('alive') is True and health.get('status')=='ready',generation=transport.topology['generation'] if transport is not None else None)

    def ingress_jobs(self,*,stopping=lambda:False):
        if self.ingress_transport is None:raise NotImplementedError()
        return IngressRecoveryJobs(self.ingress_store,self.ingress_transport,self.ingress_authority,stopping=stopping)

    @property
    def maintenance_jobs(self):
        from .maintenance_power import MaintenancePower
        if self.power_transport is None or self.preparation_transport is None:raise NotImplementedError()
        return MaintenancePower(self,self.maintenance_authority)

    @property
    def downloads(self):
        if self.download_transport is None:raise NotImplementedError()
        return Downloads(self.download_store,self.download_transport,self.download_authority)

    @property
    def execute_modes(self):
        factory = self.mode_adapter_factory
        return callable(factory) and not self.read_only and (not hasattr(factory, 'ready') or factory.ready())

    def handle(self, request, principal):
        request_id = request.get('id') if isinstance(request, dict) else None
        method=None
        if not isinstance(request_id, str) or len(request_id) > 100:
            request_id = None
        try:
            fields(request, ('version', 'id', 'method', 'params'))
            if type(request['version']) is not int or request['version'] != 1:
                return self.error(request_id, 'protocol_mismatch', '管理协议版本不兼容')
            text(request['id'], '请求 ID', 100)
            method = text(request['method'], '方法', 80)
            if not isinstance(request['params'], dict):
                raise ValueError('请求参数必须为对象')
            if method not in self.READS | self.WRITES:
                raise ValueError('不支持的固定操作')
            if principal.role not in ('admin', 'operator', 'viewer'):
                return self.error(request_id, 'forbidden', '当前系统身份未获授权')
            download_admin=principal.role=='admin' and self.role_lookup(principal.identity)=='admin'
            if method.startswith('modes.recovery.approval.') and not download_admin:return self.error(request_id,'forbidden','恢复模式审批需要当前管理员权限')
            if method.startswith('maintenance.completion.') and not download_admin:return self.error(request_id,'forbidden','电源收尾需要当前管理员权限')
            if method.startswith('ingress.') and not download_admin:return self.error(request_id,'forbidden','入口迁移及恢复需要当前管理员权限')
            if method in ('tasks.submit','tasks.withdraw') and request['params'].get('action') in INGRESS_RESERVED_ACTIONS and not download_admin:return self.error(request_id,'forbidden','入口迁移及恢复任务需要当前管理员权限')
            if method in ('maintenance.preview','maintenance.preview.get','maintenance.recovery.preflight','maintenance.recovery.modes','maintenance.recovery.plan','maintenance.recovery.readiness','maintenance.recovery.drafts','maintenance.recovery.draft','maintenance.recovery.draft.withdraw','maintenance.recovery.draft.get','maintenance.recovery.draft.find') and not download_admin:return self.error(request_id,'forbidden','持久维护确认计划需要当前管理员权限')
            if method in ('tasks.submit','tasks.withdraw') and request['params'].get('action')==MAINTENANCE_ACTION and not download_admin:return self.error(request_id,'forbidden','维护任务需要当前管理员权限')
            if (method.startswith('downloads.') or (method in ('tasks.submit','tasks.withdraw') and request['params'].get('action') in (DOWNLOAD_ACTION,*DOWNLOAD_CONTROLS))) and not download_admin:return self.error(request_id,'forbidden','模型下载及控制申请需要管理员权限')
            if not download_admin and method in ('tasks.get','tasks.result','tasks.events','tasks.cancel','tasks.find'):
                target=self.tasks.find(principal.identity,request['params'].get('key')) if method=='tasks.find' else self.tasks.get(request['params'].get('task_id'))
                if target is not None and target['action'] in (DOWNLOAD_ACTION,*DOWNLOAD_CONTROLS,MAINTENANCE_ACTION,*INGRESS_RESERVED_ACTIONS):return self.error(request_id,'forbidden','下载及维护任务详情需要当前管理员权限')
            if (method.startswith(('backups.','storage.')) or (method in ('tasks.submit','tasks.withdraw') and request['params'].get('action') in (*BACKUP_ACTIONS,STORAGE_ACTION))) and principal.role!='admin':
                return self.error(request_id,'forbidden','备份配置和下载需要管理员权限')
            if method=='tasks.result' and principal.role!='admin':
                fields(request['params'],('task_id',))
                if self.tasks.get(text(request['params']['task_id'],'任务 ID'))['action'] in (*BACKUP_ACTIONS,STORAGE_ACTION):return self.error(request_id,'forbidden','备份结果需要管理员权限')
            if method == 'diagnostics.access.list' and principal.role != 'admin':
                return self.error(request_id, 'forbidden', '诊断访问审计需要管理员权限')
            if method in ('tasks.submit','tasks.withdraw') and request['params'].get('action') in SCHEDULE_ACTIONS and principal.role != 'admin':
                return self.error(request_id, 'forbidden', '预约配置变更需要管理员权限')
            if method in self.WRITES and (self.read_only or principal.role == 'viewer'):
                return self.error(request_id, 'forbidden', '观察身份或只读服务禁止写操作')
            if method.startswith(('modes.', 'registry.')) and method in self.WRITES and principal.role != 'admin':
                return self.error(request_id, 'forbidden', '模式或登记配置变更需要管理员权限')
            if method in ('tasks.submit', 'tasks.withdraw') and request['params'].get('action') in (*self.RECIPE_ACTIONS, *CONFIGURATION_ACTIONS, 'verify_model_files', 'assess_recipe', 'verify_recipe_runtime','verify_recipe_model') and principal.role != 'admin':
                return self.error(request_id, 'forbidden', '配方配置及完整文件读取需要管理员权限')
            if method in ('tasks.submit', 'tasks.withdraw') and request['params'].get('action') == 'alert_rule_save' and principal.role != 'admin':
                return self.error(request_id, 'forbidden', '告警规则配置需要管理员权限')
            if method in ('recipes.runtime.recover','recipes.runtime.recovery.withdraw','recipes.model.recover','recipes.model.recovery.withdraw') and principal.role != 'admin':
                return self.error(request_id, 'forbidden', '隔离清理恢复需要管理员权限')
            result = self.dispatch(method, request['params'], principal)
            # 读取可能等库；维护详情与缓存回执交付前重新核当前身份。
            sensitive=method.startswith(('ingress.','modes.recovery.approval.','maintenance.completion.')) or method in ('maintenance.recovery.preflight','maintenance.recovery.modes','maintenance.recovery.plan','maintenance.recovery.readiness','maintenance.recovery.drafts','maintenance.recovery.draft','maintenance.recovery.draft.withdraw','maintenance.recovery.draft.get','maintenance.recovery.draft.find') or method in ('tasks.submit','tasks.withdraw') and request['params'].get('action') in (MAINTENANCE_ACTION,*INGRESS_RESERVED_ACTIONS)
            if method in ('tasks.get','tasks.result','tasks.events','tasks.cancel'):
                sensitive=self.tasks.get(request['params']['task_id'])['action'] in (MAINTENANCE_ACTION,*INGRESS_RESERVED_ACTIONS)
            elif method=='tasks.find':sensitive=result['task'] is not None and result['task']['action'] in (MAINTENANCE_ACTION,*INGRESS_RESERVED_ACTIONS)
            if sensitive and (principal.role!='admin' or self.role_lookup(principal.identity)!='admin' or (method in self.WRITES or method=='maintenance.recovery.readiness') and self.read_only):return self.error(request_id,'forbidden','维护任务交付需要当前管理员及相应服务权限')
            if method=='system.capabilities' and (principal.role!='admin' or self.role_lookup(principal.identity)!='admin'):result['ingress_actions']=[]
            if method=='tasks.list' and (principal.role!='admin' or self.role_lookup(principal.identity)!='admin'):result=[task for task in result if task['action'] not in (DOWNLOAD_ACTION,*DOWNLOAD_CONTROLS,MAINTENANCE_ACTION,*INGRESS_RESERVED_ACTIONS)]
            return {'version': 1, 'id': request_id, 'ok': True, 'result': result}
        except NotImplementedError:
            return self.error(request_id, 'unsupported', '该能力尚未接管或未配置，服务器拒绝执行')
        except (ValueError, TypeError, KeyError) as exc:
            if method in self.WRITES and self.read_only:return self.error(request_id,'forbidden','当前只读服务禁止写操作')
            message = str(exc) if isinstance(exc, ValueError) else '请求参数类型无效'
            return self.error(request_id, 'invalid_request', message)
        except Exception:
            return self.error(request_id, 'internal_error', '管理服务未能完成请求，请检查服务端运行记录')

    @staticmethod
    def error(request_id, code, message):
        return {'version': 1, 'id': request_id, 'ok': False, 'error': {'code': code, 'message': message}}

    def dispatch(self, method, p, principal):
        if method=='ingress.preflight':
            fields(p)
            if self.ingress_transport is None:raise NotImplementedError()
            value=self.ingress_transport.catalog();authority=self.ingress_authority(principal.identity)
            return dict(spec=value,execution_available=all(authority.get(k) is True for k in ('ingress_migration','execution_ready')) and authority['role']=='admin')
        if method=='ingress.preview':
            fields(p,(),('direction',));return self.ingress_jobs().preview(principal.identity,direction=p.get('direction','apply'))
        if method=='ingress.successor.preview':
            fields(p);return self.ingress_jobs().successor_preview(principal.identity)
        if method=='ingress.recovery.preview':
            fields(p,('task_id','direction'));return self.ingress_jobs().recovery_preview(principal.identity,text(p['task_id'],'原迁移任务ID'),direction=p['direction'])
        if method=='ingress.successor.recovery.preview':
            fields(p,('task_id','direction'));return self.ingress_jobs().successor_recovery_preview(principal.identity,text(p['task_id'],'原迁移任务ID'),direction=p['direction'])
        if method in ('ingress.preview.get','ingress.recovery.preview.get'):
            fields(p,('preview_id',));preview_id=text(p['preview_id'],'原迁移预览ID');recovery=method=='ingress.recovery.preview.get'
            with self.ingress_store.connect() as db:
                row,plan=(self.ingress_store.recovery_preview_db if recovery else self.ingress_store.preview_db)(db,principal.identity,preview_id);available=False;reference='request_id' if recovery else 'task_id'
                try:self.ingress_store.live(plan,principal.identity,self.ingress_authority);available=row[reference] is None
                except ValueError:pass
            return dict(plan=plan,expired=self.ingress_store.clock()>plan['expires_at'],execution_available=available,**{reference:row[reference]})
        if method=='downloads.catalog':
            fields(p,('node_id',));node=text(p['node_id'],'下载节点',128);registry=self.registry.get()
            if registry is None or registry['nodes'].get(node,{}).get('role')!='spark':raise ValueError('只能查询已登记Spark节点的下载目录')
            return dict(catalog=self.downloads.transport.catalog(node,write=False),can_download=self.download_enabled)
        if method=='downloads.preview':
            fields(p,('node_id','root_id','manifest'))
            if not self.download_enabled:raise NotImplementedError()
            return self.downloads.preview(principal.identity,p['node_id'],p['root_id'],p['manifest'])
        if method=='downloads.resume.preview':
            fields(p,('task_id',))
            if not self.download_enabled:raise NotImplementedError()
            return self.downloads.resume_preview(principal.identity,p['task_id'])
        if method=='downloads.assets':
            fields(p,(),('limit','before'));return self.download_store.assets(p.get('limit',100),p.get('before'))
        if method=='downloads.asset':
            fields(p,('asset_id',));return self.download_store.asset(text(p['asset_id'],'下载资产ID',128))
        if method=='downloads.manifest':
            fields(p,('task_id',));return self.download_store.download(text(p['task_id'],'原下载任务ID',128))['plan']['manifest']
        if method == 'schedules.list':
            fields(p, (), ('limit','before','include_archived'))
            return self.schedules.listing(p.get('limit',100),p.get('before'),p.get('include_archived',False))
        if method == 'schedules.get':
            fields(p, ('schedule_id','revision'))
            return self.schedules.definition(text(p['schedule_id'],'预约ID',128),positive(p['revision'],'预约修订'))
        if method == 'schedules.runs':
            fields(p, (), ('limit','before','schedule_id'))
            schedule_id=text(p['schedule_id'],'预约ID',128) if 'schedule_id' in p else None
            return self.schedules.runs(p.get('limit',100),p.get('before'),schedule_id)
        if method == 'diagnostics.access.list':
            fields(p, (), ('limit', 'before'))
            return self.diagnostic_access.list(p.get('limit', 100), p.get('before'))
        if method == 'usage.query':
            return self.usage_queries.query(principal.identity,p)
        if method in ('usage.page','usage.csv'):
            fields(p, ('query_id','offset','limit'))
            operation=self.usage_queries.page if method=='usage.page' else self.usage_queries.csv_page
            return operation(principal.identity,p['query_id'],p['offset'],p['limit'])
        if method == 'system.capabilities':
            fields(p)
            maintenance=self.maintenance_authority(principal.identity);ingress=self.ingress_authority(principal.identity)
            return {'protocol_version': 1, 'server_version': self.server_version, 'identity': principal.identity,
                    'role': principal.role, 'author_modes': principal.role == 'admin' and not self.read_only,
                    'execute_modes': self.execute_modes and principal.role in ('admin', 'operator'),
                    'control_generation': self.control_generation if self.execute_modes else None, 'control_message': self.control_message,
                    'inspect': principal.role != 'viewer' and not self.read_only,
                    'registered_catalog': True, 'model_inventory': True, 'model_source_preview': True,
                    'download_tasks':True,'download_models':principal.role=='admin' and self.role_lookup(principal.identity)=='admin' and self.download_enabled,'download_resume':principal.role=='admin' and self.role_lookup(principal.identity)=='admin' and self.download_enabled,'download_monitor':self.download_health(),
                    'download_task_actions':([DOWNLOAD_ACTION,*sorted(DOWNLOAD_CONTROLS)] if principal.role=='admin' and self.role_lookup(principal.identity)=='admin' and not self.read_only else []),
                    'model_recipes': True, 'author_recipes': principal.role == 'admin' and not self.read_only, 'deploy_models': False,
                    'verify_model_files': principal.role == 'admin' and not self.read_only,
                    'model_assessments': True, 'assess_recipes': principal.role == 'admin' and not self.read_only,
                    'runtime_verifications': True, 'verify_recipe_runtime': principal.role == 'admin' and self.verify_recipe_runtime,
                    'runtime_recovery_requests': True, 'recover_recipe_runtime': principal.role == 'admin' and self.verify_recipe_runtime,
                    'model_verifications':True,'verify_recipe_model':principal.role=='admin' and self.verify_recipe_model,
                    'model_recovery_requests':True,'recover_recipe_model':principal.role=='admin' and self.verify_recipe_model,
                    'recipe_execution_backends': ['uni','mp','ray'], 'runtime_plan_versions': [1,2],
                    'recovery_mode_approval_protocol':2,
                    'recovery_mode_approval_read':principal.role=='admin' and self.role_lookup(principal.identity)=='admin',
                    'recovery_mode_approval_write':principal.role=='admin' and self.role_lookup(principal.identity)=='admin' and not self.read_only,
                    'configuration_task_actions': sorted(CONFIGURATION_ACTIONS),
                    'diagnostic_access_audit': True, 'diagnostic_access_operations': ['result_read'],
                    'system_snapshots':True,'system_snapshot_versions':[2],
                    'maintenance_impact':True,'maintenance_impact_versions':[1],'maintenance_actions':([MAINTENANCE_ACTION] if principal.role=='admin' and all(maintenance.get(key) is True for key in ('execution_ready','power_maintenance')) and self.role_lookup(principal.identity)=='admin' else []),
                    'ingress_tasks':True,'ingress_history_plans':True,'ingress_migration_protocol':2,'ingress_plan_versions':[1,2],'ingress_recovery_plan_versions':[1,2,3],
                    'ingress_migration':self.ingress_flag,'ingress_monitor':self.ingress_health(),'ingress_actions':list(INGRESS_RESERVED_ACTIONS) if principal.role=='admin' and self.role_lookup(principal.identity)=='admin' and all(ingress.get(k) is True for k in ('ingress_migration','execution_ready')) else [],
                    'maintenance_tasks':True,'maintenance_monitor':self.maintenance_health(),
                    'maintenance_observation_versions':[1,2],'maintenance_boot_evidence':True,
                    'maintenance_power_preflight':True,'maintenance_transport_enabled':not self.read_only and self.power_transport is not None and self.power_transport.ready(),
                    'maintenance_completion_withdraw':principal.role=='admin' and self.role_lookup(principal.identity)=='admin' and not self.read_only and callable(self.recovery_control_guard),'maintenance_completion_replace':principal.role=='admin' and self.role_lookup(principal.identity)=='admin' and self.completion_recovery_enabled,'maintenance_completion_accept':principal.role=='admin' and self.role_lookup(principal.identity)=='admin' and self.completion_recovery_enabled,'maintenance_completion_reconcile':principal.role=='admin' and self.role_lookup(principal.identity)=='admin' and not self.read_only and callable(self.recovery_control_guard) and self.power_transport is not None and self.preparation_transport is not None,'maintenance_completion_find':principal.role=='admin' and self.role_lookup(principal.identity)=='admin','maintenance_completion_previews':principal.role=='admin' and self.role_lookup(principal.identity)=='admin' and not self.read_only and callable(self.recovery_control_guard) and self.power_transport is not None and self.preparation_transport is not None,'maintenance_previews':True,'maintenance_plan_versions':[1,2],'maintenance_preparation_preflight':True,'maintenance_recovery_preflight':True,'maintenance_recovery_preflight_versions':[1,2],'maintenance_recovery_modes':True,'maintenance_recovery_plans':principal.role=='admin' and self.role_lookup(principal.identity)=='admin' and not self.read_only and self.power_transport is not None and self.preparation_transport is not None,'maintenance_recovery_readiness':principal.role=='admin' and self.role_lookup(principal.identity)=='admin' and not self.read_only and self.power_transport is not None and self.preparation_transport is not None,'maintenance_recovery_draft_protocol':3,'maintenance_recovery_draft_history':principal.role=='admin' and self.role_lookup(principal.identity)=='admin','maintenance_recovery_drafts':principal.role=='admin' and self.role_lookup(principal.identity)=='admin' and not self.read_only and callable(self.recovery_draft_guard),'maintenance_recovery_draft_withdraw':principal.role=='admin' and self.role_lookup(principal.identity)=='admin' and not self.read_only and callable(self.recovery_draft_guard),
                    'storage':True,'node_storage':True,'storage_task_actions':[STORAGE_ACTION] if principal.role=='admin' and not self.read_only else [],
                    'backups':True,'backup_task_actions':sorted(BACKUP_ACTIONS) if principal.role=='admin' and not self.read_only else [],
                    'backup_download':principal.role=='admin','backup_chunk_bytes':CHUNK_BYTES,
                    'schedules': True, 'schedule_task_actions': sorted(SCHEDULE_ACTIONS) if principal.role=='admin' and not self.read_only else [],
                    'scheduled_actions': ([] if self.read_only or principal.role not in ('admin','operator') else (['create_backup'] if principal.role=='admin' else [])+(['apply_mode','inspect'] if self.execute_modes else ['inspect'])),
                    'schedule_timezones': ['Asia/Shanghai','UTC'], 'schedule_monitor': self.schedule_health(),
                    'alerts': True, 'alert_task_actions': sorted(action for action in ALERT_ACTIONS if not self.read_only and (principal.role == 'admin' or principal.role == 'operator' and action != 'alert_rule_save')),
                    'alert_monitor': self.alert_health(),
                    'usage_query': True,
                    'worker': self.worker_health(), 'component_digest': self.component_digest}
        if method == 'catalog.get':
            fields(p)
            return self.snapshot()
        if method in ('alerts.rules', 'alerts.states'):
            fields(p)
            return self.alerts.rules() if method == 'alerts.rules' else self.alerts.states()
        if method == 'alerts.list':
            fields(p, (), ('limit', 'before', 'active_only'))
            return self.alerts.incidents(**p)
        if method == 'alerts.get':
            fields(p, ('incident_id',))
            return self.alerts.incident(text(p['incident_id'], '告警事件ID', 128))
        if method == 'alerts.events':
            fields(p, (), ('after', 'limit', 'incident_id'))
            return self.alerts.alert_events(**p)
        if method=='storage.summary':
            fields(p);return self.storage_jobs.summary()
        if method=='maintenance.completion.preview':
            fields(p,('task_id','node_id','expected_actor'))
            task_id=text(p['task_id'],'原维护任务ID',128);node=text(p['node_id'],'节点ID',128)
            if text(p['expected_actor'],'预期管理员身份',200)!=principal.identity:raise ValueError('收尾管理员身份已变化')
            if not callable(self.recovery_control_guard):raise NotImplementedError('收尾来源保护未就绪')
            return self.maintenance_jobs.preview_power_completion(task_id,node,principal.identity,daemon_lock=getattr(self.maintenance_store,'daemon_lock',None),guard=self.recovery_control_guard)
        if method=='maintenance.completion.preview.get':
            fields(p,('preview_id',));preview=self.maintenance_store.get_completion_preview(principal.identity,text(p['preview_id'],'收尾预览ID',128))
            return dict(plan=preview,expired=self.maintenance_store.clock()>preview['expires_at'],execution_available=False)
        if method=='maintenance.completion.find':
            fields(p,('task_id','key','expected_actor'))
            task_id=text(p['task_id'],'原维护任务ID',128);key=text(p['key'],'原收尾请求编号',200)
            if text(p['expected_actor'],'预期管理员身份',200)!=principal.identity:raise ValueError('收尾管理员身份已变化')
            return self.maintenance_store.find_completion_intent(task_id,key,principal.identity,self.maintenance_authority)
        if method=='maintenance.completion.accept':
            fields(p,('task_id','key','preview_id','plan_sha256','expected_actor'))
            task_id=text(p['task_id'],'原维护任务ID',128);key=text(p['key'],'原收尾请求编号',200)
            preview_id=text(p['preview_id'],'收尾预览ID',128);sha=text(p['plan_sha256'],'收尾预览摘要',64)
            if text(p['expected_actor'],'预期管理员身份',200)!=principal.identity:raise ValueError('收尾管理员身份已变化')
            preview=self.maintenance_store.get_completion_preview(principal.identity,preview_id)
            if preview['parent_task_id']!=task_id or preview['plan_sha256']!=sha:raise ValueError('原收尾候选与任务或摘要不符')
            self.maintenance_jobs.accept_power_completion(principal.identity,key,preview_id,sha)
            self.maintenance_wakeup.set()
            return self.maintenance_store.find_completion_intent(task_id,key,principal.identity,self.maintenance_authority)
        if method=='maintenance.completion.replace':
            fields(p,('task_id','key','preview_id','plan_sha256','expected_actor','replace_request_id'))
            task_id=text(p['task_id'],'原维护任务ID',128);key=text(p['key'],'原收尾请求编号',200)
            preview_id=text(p['preview_id'],'收尾预览ID',128);sha=text(p['plan_sha256'],'收尾预览摘要',64)
            replace_id=text(p['replace_request_id'],'被替换的原收尾编号',32)
            if text(p['expected_actor'],'预期管理员身份',200)!=principal.identity:raise ValueError('收尾管理员身份已变化')
            preview=self.maintenance_store.get_completion_preview(principal.identity,preview_id)
            if preview['parent_task_id']!=task_id or preview['plan_sha256']!=sha:raise ValueError('原收尾候选与任务或摘要不符')
            self.maintenance_jobs.replace_power_completion(principal.identity,key,preview_id,sha,replace_id)
            self.maintenance_wakeup.set()
            return self.maintenance_store.find_completion_intent(task_id,key,principal.identity,self.maintenance_authority)
        if method=='maintenance.completion.withdraw':
            fields(p,('task_id','key','preview_id','plan_sha256','expected_actor'))
            task_id=text(p['task_id'],'原维护任务ID',128);key=text(p['key'],'原收尾请求编号',200)
            preview_id=text(p['preview_id'],'收尾预览ID',128);sha=text(p['plan_sha256'],'收尾预览摘要',64)
            if text(p['expected_actor'],'预期管理员身份',200)!=principal.identity:raise ValueError('收尾管理员身份已变化')
            return self.maintenance_store.withdraw_completion_intent(task_id,key,preview_id,sha,principal.identity,self.maintenance_authority,daemon_lock=getattr(self.maintenance_store,'daemon_lock',None),guard=self.recovery_control_guard)
        if method=='maintenance.completion.reconcile':
            fields(p,('task_id','key','expected_actor'))
            task_id=text(p['task_id'],'原维护任务ID',128);key=text(p['key'],'原收尾请求编号',200)
            if text(p['expected_actor'],'预期管理员身份',200)!=principal.identity:raise ValueError('收尾管理员身份已变化')
            intent=self.maintenance_store.find_completion_intent(task_id,key,principal.identity,self.maintenance_authority)['intent']
            if intent is None or intent['state'] not in ('sending','confirmed'):raise ValueError('原收尾请求不存在或尚未进入发送阶段')
            return self.maintenance_jobs.reconcile_power_completion(principal.identity,key)
        if method=='maintenance.preview':
            if self.power_transport is None:raise NotImplementedError()
            report=self.dispatch('maintenance.preparation.preflight' if self.preparation_transport is not None else 'maintenance.power.preflight',p,principal)
            return self.maintenance_store.create_preview(principal.identity,p,report,self.power_transport.topology['roles']['head'],self.maintenance_authority)
        if method=='maintenance.preview.get':
            fields(p,('preview_id',))
            with self.maintenance_store.connect() as db:
                row,plan=self.maintenance_store.preview(db,principal.identity,text(p['preview_id'],'维护预览ID',128));available=False
                try:
                    self.maintenance_store.live(db,plan,principal.identity,self.maintenance_authority,fresh=True);available=plan['schema_version']==2 and row['task_id'] is None
                except ValueError:pass  # 原计划保留可读，当前准入不通过只关闭确认入口。
            result=dict(plan=plan,expired=self.maintenance_store.clock()>plan['expires_at'],execution_available=available,task_id=row['task_id'])
            if self.role_lookup(principal.identity)!='admin':raise ValueError('持久维护确认计划需要当前管理员权限')
            return result
        if method=='maintenance.recovery.draft':
            fields(p,('task_id','choice','key'),('expected_actor',));task_id=text(p['task_id'],'原维护任务ID',128);key=text(p['key'],'草案请求编号',200)
            if 'expected_actor' in p and text(p['expected_actor'],'预期管理员身份',200)!=principal.identity:raise ValueError('恢复草案管理员身份已变化')
            prior=self.maintenance_store.find_recovery_draft(task_id,key,principal.identity,self.maintenance_authority)['draft']
            if prior is not None:
                if canonical(prior['choice'])!=canonical(p['choice']):raise ValueError('恢复草案编号已绑定不同选择')
                return prior
            if not callable(self.recovery_draft_guard):raise NotImplementedError('恢复草案缺少受控来源保护')
            try:preflight=self.dispatch('maintenance.recovery.preflight',dict(task_id=task_id,version=2),principal)
            except (ValueError,OSError,sqlite3.Error,subprocess.SubprocessError,UnconfirmedNodeAction,NotImplementedError):
                prior=self.maintenance_store.find_recovery_draft(task_id,key,principal.identity,self.maintenance_authority)['draft']
                if prior is not None:
                    if canonical(prior['choice'])!=canonical(p['choice']):raise ValueError('恢复草案编号已绑定不同选择')
                    return prior
                raise
            def source(plan,checked):
                path=self.fleet.root/'fleet.json'
                try:private_file(path);config=json.loads(path.read_text());validate_fleet(config)
                except (OSError,ValueError) as error:raise ValueError('恢复草案连接来源无效') from error
                if hashlib.sha256(canonical(config).encode()).hexdigest()!=checked['current_impact']['connection_sha256']:raise ValueError('恢复草案连接来源已变化')
            return self.maintenance_store.create_recovery_draft(task_id,principal.identity,p['choice'],preflight,self.maintenance_authority,source,guard=self.recovery_draft_guard,key=key)
        if method=='maintenance.recovery.draft.withdraw':
            fields(p,('task_id','key','expected_actor'))
            if text(p['expected_actor'],'预期管理员身份',200)!=principal.identity:raise ValueError('恢复草案管理员身份已变化')
            return self.maintenance_store.withdraw_recovery_draft(text(p['task_id'],'原维护任务ID',128),text(p['key'],'草案请求编号',200),principal.identity,self.maintenance_authority,guard=self.recovery_draft_guard)
        if method=='maintenance.recovery.draft.find':
            fields(p,('task_id','key'))
            return self.maintenance_store.find_recovery_draft(text(p['task_id'],'原维护任务ID',128),text(p['key'],'草案请求编号',200),principal.identity,self.maintenance_authority)
        if method=='maintenance.recovery.drafts':
            fields(p,('task_id',))
            return self.maintenance_store.recovery_drafts(text(p['task_id'],'原维护任务ID',128),principal.identity,self.maintenance_authority)
        if method=='maintenance.recovery.draft.get':
            fields(p,('task_id','draft_id'))
            return self.maintenance_store.get_recovery_draft(text(p['task_id'],'原维护任务ID',128),text(p['draft_id'],'草案ID',128),principal.identity,self.maintenance_authority)
        if method=='maintenance.recovery.modes':
            fields(p,('task_id',))
            return self.maintenance_store.recovery_modes(text(p['task_id'],'原维护任务ID',128),principal.identity,self.maintenance_authority)
        if method=='maintenance.recovery.plan':
            fields(p,('task_id','draft_id'))
            return self.maintenance_recovery_plan(text(p['task_id'],'原维护任务ID',128),text(p['draft_id'],'草案ID',128),principal.identity)
        if method=='maintenance.recovery.readiness':
            fields(p,('task_id','draft_id'))
            if self.read_only or self.power_transport is None or self.preparation_transport is None:raise NotImplementedError()
            return self.maintenance_recovery_readiness(text(p['task_id'],'原维护任务ID',128),text(p['draft_id'],'草案ID',128),principal.identity)
        if method=='maintenance.recovery.preflight':
            fields(p,('task_id',),('version',));task_id=text(p['task_id'],'原维护任务ID',128);version=p.get('version',1)
            if type(version) is not int or version not in (1,2):raise ValueError('恢复预检查版本未支持')
            original=self.maintenance_store.recovery_parent(task_id,principal.identity,self.maintenance_authority);plan=original['plan']
            interlocks=self.maintenance_jobs.inspect_recovery_interlocks(task_id,principal.identity) if version==2 and self.power_transport is not None and self.preparation_transport is not None else None
            impact=self.dispatch('maintenance.impact',plan['request'],principal)
            if any(impact[key]!=plan['impact'][key] for key in ('registry_sha256','connection_sha256','power_nodes','affected_nodes','guard_nodes','required_locks')):raise ValueError('恢复预检查期间原登记、连接或影响范围已变化')
            def verify_sources(db):
                if self.maintenance_store.registry(db)!=plan['registry']:raise ValueError('恢复预检查期间登记目录已变化')
                path=self.fleet.root/'fleet.json'
                try:private_file(path);config=json.loads(path.read_text());validate_fleet(config)
                except (OSError,ValueError) as error:raise ValueError('恢复预检查连接来源无效') from error
                if hashlib.sha256(canonical(config).encode()).hexdigest()!=impact['connection_sha256']:raise ValueError('恢复预检查期间连接来源已变化')
            if self.maintenance_store.recovery_parent(task_id,principal.identity,self.maintenance_authority,verify=verify_sources)!=original:raise ValueError('恢复预检查期间原任务或资源锁已变化')
            now=time.time()
            if not finite(now) or not -5<=now-impact['checked_at']<=30 or any(not finite(item['sampled_at']) or not -5<=now-item['sampled_at']<=30 for item in impact['node_observations'].values() if item['status']=='fresh'):raise ValueError('恢复预检查采样已过期')
            if interlocks is not None and (not finite(interlocks['checked_at']) or not -5<=now-interlocks['checked_at']<=30):raise ValueError('原电源联锁核对已过期')
            result=dict(schema_version=version,scope='maintenance_recovery_preflight',parent_task_id=task_id,original_plan_sha256=plan['plan_sha256'],lock_mode=original['lock_mode'],lock_conflicts=original['lock_conflicts'],current_impact=impact,execution_available=False,reason='recovery_protocol_unavailable',services_restored=False,business_verified=False)
            if version==2:result['power_interlocks']=interlocks
            return result
        if method=='maintenance.preparation.preflight':
            if self.preparation_transport is None:raise NotImplementedError()
            report=self.dispatch('maintenance.power.preflight',p,principal);impact=report['impact']
            preparation=self.preparation_transport.context(impact['node_boot_ids'],impact['power_nodes'])
            current=self.dispatch('maintenance.impact',p,principal)
            if any(current[key]!=impact[key] for key in ('registry_sha256','connection_sha256','power_nodes','node_boot_ids')):raise ValueError('维护准备读取期间目录、连接或原boot发生变化')
            if set(preparation['roles'].values())!=set(current['affected_nodes'])|set(current['guard_nodes']):raise ValueError('固定准备只支持完整原入口角色范围')
            for node,spec in report['nodes'].items():
                original=preparation['nodes'][node]
                if any(spec.get(key)!=original[key] for key in ('component_version','component_digest','transport_pin')) or spec.get('control_sha256')!=preparation['control_sha256'] or spec.get('expected_boot')!=preparation['boot_ids'][node]:raise ValueError('维护准备与原电源来源不一致')
            report.update(impact=current,preparation=preparation);return report
        if method=='maintenance.power.preflight':
            baseline=self.dispatch('maintenance.impact',p,principal);nodes={};transport=self.power_transport
            for node in baseline['power_order']:
                value=None
                if transport is not None:
                    try:value=transport.catalog(node,write=False)
                    except (OSError,ValueError,subprocess.SubprocessError):pass
                nodes[node]=dict(status='unavailable',enabled=False,actions=[],reason='control_unavailable') if value is None else dict(value,status='available')
            current=self.dispatch('maintenance.impact',p,principal)
            if any(current[key]!=baseline[key] for key in ('registry_sha256','connection_sha256','power_nodes')):raise ValueError('电源预检查期间维护目录或连接来源改变')
            now=time.time()
            for node,value in nodes.items():
                if value['status']=='available' and value['enabled'] and (not -5<=now-value['sampled_at']<=30 or now+90>value['expires_at']):
                    value.update(status='stale',enabled=False,actions=[],reason='authorization_stale')
                if value['status']=='available' and transport is not None and transport.pin(transport.client(),node)!=value['transport_pin']:raise ValueError('电源预检查完成前控制来源改变')
            return dict(schema_version=1,impact=current,nodes=nodes,checked_at=now,transport_enabled=not self.read_only and transport is not None and transport.ready(),execution_available=False,drain_verified=False,power_confirmed=False,business_verified=False)
        if method=='maintenance.impact':
            return self.maintenance_impact_with_catalog(p)[0]
        if method=='maintenance.node':
            fields(p,('node_id','registry_revision'));node=text(p['node_id'],'节点ID',128);revision=positive(p['registry_revision'],'登记目录修订')
            registry=self.registry.get()
            if not registry or registry['revision']!=revision or node not in registry['nodes'] or registry['nodes'][node]['role']!='spark':raise ValueError('系统快照节点未登记为Spark或目录修订已变化')
            snapshot=None
            try:
                value=self.fleet.system_inventory(node)
                snapshot=make_snapshot(node,revision,value['transport_pin'],value['inventory'],time.time())
            except (OSError,ValueError):pass
            latest=self.registry.get()
            if not latest or latest['revision']!=revision:raise ValueError('读取系统快照期间登记目录已变化，请重新读取')
            status='unavailable' if snapshot is None else 'available' if snapshot['inventory']['complete'] else 'partial'
            return dict(schema_version=1,registry_revision=revision,node_id=node,status=status,snapshot=snapshot)
        if method=='storage.node':
            fields(p,('node_id','registry_revision'));node=text(p['node_id'],'节点ID',128);revision=positive(p['registry_revision'],'登记目录修订')
            registry=self.registry.get()
            if not registry or registry['revision']!=revision or node not in registry['nodes'] or registry['nodes'][node]['role']!='spark':raise ValueError('节点未登记为Spark或目录修订已变化')
            value=None
            try:value=self.fleet.storage_inventory(node)
            except ValueError:pass
            latest=self.registry.get()
            if not latest or latest['revision']!=revision:raise ValueError('读取节点存储期间登记目录已变化，请重新读取')
            status='unavailable' if value is None else 'unsupported' if not value['supported'] else 'available' if value['complete'] else 'partial'
            return dict(schema_version=1,registry_revision=revision,node_id=node,status=status,received_at=time.time(),storage=value)
        if method=='storage.list':
            fields(p,(),('limit','before'));return self.storage_jobs.listing(**p)
        if method=='storage.cleanup.preview':
            fields(p,('backup_id','sha256'));return self.storage_jobs.preview(**p)
        if method=='backups.list':
            fields(p,(),('limit','before'));return self.backup_store.listing(**p)
        if method=='backups.access':
            fields(p,(),('limit','before'));return self.backup_store.access(**p)
        if method=='backups.get':
            fields(p,('backup_id',));return self.backup_store.get_artifact(p['backup_id'])[0]
        if method=='backups.chunk':
            fields(p,('backup_id','sha256','offset','length'));return self.backup_jobs.chunk(principal.identity,**p)
        if method == 'registry.get':
            fields(p)
            return {'document': self.registry.get()}
        if method == 'inventory.get':
            fields(p); registry = self.registry.get()
            return {'registry_revision': registry['revision'] if registry else None, 'nodes': self.fleet.inventory(registry['nodes']) if registry else {}}
        if method == 'models.source':
            fields(p, ('service_id', 'catalog_revision'))
            return self.model_source(p['service_id'], p['catalog_revision'])
        if method == 'models.weights.preview':
            fields(p, ('recipe_id', 'revision'), ('baseline_task_id',))
            return self.file_checks.preview(text(p['recipe_id'], '配方 ID', 128), positive(p['revision'], '修订'),
                                            text(p['baseline_task_id'], '基线任务 ID', 128) if 'baseline_task_id' in p else None)
        if method == 'models.weights.baseline':
            fields(p, ('task_id',))
            return self.file_check_store.baseline(text(p['task_id'], '基线任务 ID', 128))
        if method == 'models.weights.baselines':
            fields(p, ('recipe_id', 'revision'))
            return self.file_check_store.baselines(text(p['recipe_id'], '配方 ID', 128), positive(p['revision'], '修订'))
        if method == 'recipes.list':
            fields(p)
            return self.recipes.list_recipes()
        if method == 'recipes.assessment.preview':
            fields(p, ('recipe_id','revision','baseline_task_id'))
            return self.recipe_assessments.preview(text(p['recipe_id'],'配方 ID',128),positive(p['revision'],'修订'),text(p['baseline_task_id'],'基线任务 ID',128))
        if method == 'recipes.assessment.get':
            fields(p, ('task_id',))
            return self.assessment_store.assessment(text(p['task_id'],'检查任务 ID',128))
        if method == 'recipes.runtime.preview':
            fields(p, ('recipe_id','revision','assessment_task_id'))
            return self.recipe_runtimes.preview(text(p['recipe_id'],'配方 ID',128),positive(p['revision'],'修订'),text(p['assessment_task_id'],'平台任务 ID',128))
        if method == 'recipes.runtime.get':
            fields(p, ('task_id',))
            return self.runtime_store.runtime(text(p['task_id'],'隔离任务 ID',128))
        if method=='recipes.model.preview':
            fields(p,('recipe_id','revision','runtime_task_id'))
            return self.model_validations.preview(text(p['recipe_id'],'配方 ID',128),positive(p['revision'],'修订'),text(p['runtime_task_id'],'原运行时任务 ID',128))
        if method=='recipes.model.get':
            fields(p,('task_id',));return self.model_validation_store.model(text(p['task_id'],'模型任务 ID',128))
        if method in ('recipes.model.recover','recipes.model.recovery.find','recipes.model.recovery.withdraw'):
            fields(p,('task_id','key','control_generation'))
            args=(text(p['task_id'],'模型任务 ID',128),principal.identity,text(p['key'],'恢复请求编号'),text(p['control_generation'],'控制权版本',128))
            if method.endswith('.find'):return self.model_validation_store.find_model_recovery(*args)
            if method.endswith('.withdraw'):return self.model_validation_store.withdraw_model_recovery(*args)
            prior=self.model_validation_store.find_model_recovery(*args)
            if prior['recovery'] is not None:return prior['recovery']
            if prior['withdrawn']:raise ValueError('原模型恢复请求已撤销')
            if not self.verify_recipe_model:raise NotImplementedError()
            return self.model_validation_store.request_model_recovery(*args)
        if method == 'recipes.runtime.recover':
            fields(p, ('task_id','key','control_generation'))
            args=(text(p['task_id'],'隔离任务 ID',128),principal.identity,text(p['key'],'恢复请求编号'),text(p['control_generation'],'控制权版本',128))
            prior=self.runtime_store.find_recovery(*args)
            if prior['recovery'] is not None: return prior['recovery']
            if prior['withdrawn']: raise ValueError('原恢复请求已撤销')
            if not self.verify_recipe_runtime: raise NotImplementedError()
            return self.runtime_store.request_recovery(*args)
        if method in ('recipes.runtime.recovery.find','recipes.runtime.recovery.withdraw'):
            fields(p, ('task_id','key','control_generation'))
            operation=self.runtime_store.find_recovery if method.endswith('.find') else self.runtime_store.withdraw_recovery
            return operation(text(p['task_id'],'隔离任务 ID',128),principal.identity,text(p['key'],'恢复请求编号'),text(p['control_generation'],'控制权版本',128))
        if method == 'recipes.assessments':
            fields(p, ('recipe_id','revision'))
            return self.assessment_store.assessments(text(p['recipe_id'],'配方 ID',128),positive(p['revision'],'修订'))
        if method == 'recipes.get':
            fields(p, ('recipe_id', 'revision'))
            return self.recipes.get_recipe(text(p['recipe_id'], '配方 ID', 128), positive(p['revision'], '修订'))
        if method == 'recipes.diff':
            fields(p, ('recipe_id', 'before_revision', 'after_revision'))
            return self.recipes.diff_recipe(text(p['recipe_id'], '配方 ID', 128), positive(p['before_revision'], '修订'), positive(p['after_revision'], '修订'))
        if method == 'registry.save':
            fields(p, ('document', 'expected_revision'))
            task = self.configurations.perform(principal.identity, uuid.uuid4().hex, 'registry_save', p)
            return self.tasks.checkpoints(task['id'])['configuration']['after']
        if method.startswith('modes.recovery.approval.'):
            authority=lambda actor:dict(role=self.role_lookup(actor),read_only=self.read_only)
            if method=='modes.recovery.approval.preview':
                fields(p,('mode_id','revision'))
                return self.recovery_mode_approvals.preview(principal.identity,text(p['mode_id'],'模式 ID'),positive(p['revision'],'修订'),authority)
            if method=='modes.recovery.approval.fence':
                fields(p,('mode_id','revision','key','approval_version','expected_actor'))
                if p['expected_actor']!=principal.identity:raise ValueError('同步前管理身份已变化')
                return self.recovery_mode_approvals.fence(principal.identity,text(p['key'],'请求编号'),text(p['mode_id'],'模式 ID'),positive(p['revision'],'修订'),authority,expected_approval_version=p['approval_version'])
            if method=='modes.recovery.approval.approve':
                fields(p,('mode_id','revision','key','mode_sha256','catalog_revision','approval_version','expected_actor'))
                if p['expected_actor']!=principal.identity:raise ValueError('审批前管理身份已变化')
                receipt=self.recovery_mode_approvals.approve(principal.identity,text(p['key'],'请求编号'),text(p['mode_id'],'模式 ID'),positive(p['revision'],'修订'),authority,expected_sha256=p['mode_sha256'],expected_catalog_revision=positive(p['catalog_revision'],'登记目录修订'),expected_approval_version=p['approval_version'])
                return dict(receipt=receipt,receipt_is_historical=True,execution_available=False)
            if method=='modes.recovery.approval.revoke':
                fields(p,('approval_id','key','approval_version','expected_actor'))
                if p['expected_actor']!=principal.identity:raise ValueError('撤销前管理身份已变化')
                receipt=self.recovery_mode_approvals.revoke(principal.identity,text(p['key'],'请求编号'),text(p['approval_id'],'批准编号'),authority,expected_approval_version=p['approval_version'])
                return dict(receipt=receipt,receipt_is_historical=True,execution_available=False)
        if method == 'modes.list':
            fields(p)
            return self.modes.list()
        if method in ('modes.get', 'modes.preflight'):
            fields(p, ('mode_id', 'revision'))
            document = self.modes.get(text(p['mode_id'], '模式 ID'), positive(p['revision'], '修订'))
            if method == 'modes.get': return document
            return dict(plan_mode(document, self.snapshot()), mode_id=document['id'], mode_revision=document['revision'],
                        catalog_revision=document.get('catalog_revision'), control_generation=self.control_generation if self.execute_modes else None,
                        checked_at=time.time())
        if method == 'modes.save':
            task = self.configurations.perform(principal.identity, uuid.uuid4().hex, 'mode_save', p)
            return self.tasks.checkpoints(task['id'])['configuration']['after']
        if method == 'modes.clone':
            task = self.configurations.perform(principal.identity, uuid.uuid4().hex, 'mode_clone', p)
            return self.tasks.checkpoints(task['id'])['configuration']['after']
        if method in ('modes.archive', 'modes.delete'):
            fields(p, ('mode_id',))
            mode_id = text(p['mode_id'], '模式 ID')
            payload = {'mode_id': mode_id, 'expected_revision': self.configurations.current_revision(mode_id)}
            self.configurations.perform(principal.identity, uuid.uuid4().hex, 'mode_archive' if method.endswith('.archive') else 'mode_delete', payload)
            return {'saved': True}
        if method == 'tasks.submit':
            fields(p, ('key', 'action', 'payload'))
            action = p['action']
            if action == 'inspect':
                fields(p['payload'])
            elif action in INGRESS_RESERVED_ACTIONS:ingress_payload(p['payload'])
            elif action==MAINTENANCE_ACTION:maintenance_payload(p['payload'])
            elif action==DOWNLOAD_ACTION:download_payload(p['payload'])
            elif action=='resume_download':check_resume_payload(p['payload'])
            elif action in DOWNLOAD_CONTROLS:check_control_payload(p['payload'])
            elif action==STORAGE_ACTION:storage_payload(p['payload'])
            elif action in BACKUP_ACTIONS:
                backup_payload(action,p['payload'])
            elif action in CONFIGURATION_ACTIONS:
                configuration_payload(action, p['payload'])
            elif action in SCHEDULE_ACTIONS:
                schedule_payload(action,p['payload'])
            elif action in ALERT_ACTIONS:
                alert_payload(action, p['payload'])
            elif action in self.RECIPE_ACTIONS:
                self.recipe_payload(action, p['payload'])
            elif action == 'verify_model_files':
                check_payload(p['payload'])
            elif action == 'assess_recipe':
                assessment_payload(p['payload'])
            elif action == 'verify_recipe_runtime':
                runtime_payload(p['payload'])
            elif action=='verify_recipe_model':model_payload(p['payload'])
            elif action == 'apply_mode':
                fields(p['payload'], ('mode_id', 'revision'), ('control_generation',))
                text(p['payload']['mode_id'], '模式 ID'); positive(p['payload']['revision'], '修订')
                if 'control_generation' in p['payload']: text(p['payload']['control_generation'], '控制权版本', 128)
            else:
                raise ValueError('不支持的任务类型')
            key = text(p['key'], '幂等键')
            prior = self.tasks.find(principal.identity, key)
            if prior is not None:
                if prior['action'] != action or canonical(prior['payload']) != canonical(p['payload']): raise ValueError('幂等键已被不同请求使用')
                return prior
            if action in INGRESS_ACTIONS:
                if action==INGRESS_ACTION:operation=self.ingress_store.submit_migration
                else:
                    plan=self.ingress_store.get_recovery_preview(principal.identity,p['payload']['preview_id'])
                    operation=self.ingress_store.submit_successor_recovery if plan['schema_version']==3 else self.ingress_store.submit_recovery
                task=operation(principal.identity,key,p['payload'],self.ingress_authority);self.ingress_wakeup.set();return task
            if action==SUCCESSOR_ACTION:
                task=self.ingress_jobs().submit_successor(principal.identity,key,p['payload']);self.ingress_wakeup.set();return task
            if action==MAINTENANCE_ACTION:
                plan=self.maintenance_store.get_preview(principal.identity,p['payload']['preview_id'])
                if plan['schema_version']!=2:raise ValueError('公开维护需要完整v2原计划，请重新预检查')
                task=self.maintenance_store.submit_maintenance(principal.identity,key,p['payload'],self.maintenance_authority);self.maintenance_wakeup.set();return task
            if action==DOWNLOAD_ACTION:
                if not self.download_enabled:raise NotImplementedError()
                payload=p['payload'];plan=self.downloads.preview(principal.identity,payload['node_id'],payload['root_id'],payload['manifest'],checked_at=payload['checked_at'])
                task=self.download_store.submit_download(principal.identity,key,payload,plan,self.download_authority);self.download_wakeup.set();return task
            if action=='pause_download':
                task=self.download_store.perform_pause(principal.identity,key,p['payload'],self.download_authority);self.download_wakeup.set();return task
            if action=='resume_download':
                if not self.download_enabled:raise NotImplementedError()
                payload=p['payload'];plan=self.downloads.resume_preview(principal.identity,payload['task_id'],checked_at=payload['checked_at'])
                task=self.download_store.perform_resume(principal.identity,key,payload,plan,self.download_authority);self.download_wakeup.set();return task
            if action==STORAGE_ACTION:
                self.storage_jobs.check_submit(p['payload']);return self.tasks.submit(principal.identity,key,action,p['payload'])
            if action in BACKUP_ACTIONS:
                if action=='verify_backup' and self.backup_store.get_artifact(p['payload']['backup_id'])[0]['sha256']!=p['payload']['sha256']:raise ValueError('备份摘要不符')
                return self.tasks.submit(principal.identity,key,action,p['payload'])
            if action in CONFIGURATION_ACTIONS:
                return self.configurations.perform(principal.identity, key, action, p['payload'])
            if action in SCHEDULE_ACTIONS:
                if action=='schedule_save' and p['payload']['document']['action']=='apply_mode' and not self.execute_modes: raise NotImplementedError()
                task=self.schedules.perform(principal.identity,key,action,p['payload'],generation=self.control_generation)
                self.schedule_wakeup.set();return task
            if action in ALERT_ACTIONS:
                task = self.alerts.perform(principal.identity, key, action, p['payload'])
                self.alert_wakeup.set()
                return task
            if action in self.RECIPE_ACTIONS:
                args = (principal.identity, key, p['payload'])
                if action == 'recipe_save':
                    source = self.model_source(p['payload']['service_id'], p['payload']['catalog_revision'])
                    return self.recipes.save_recipe(*args, source)
                return getattr(self.recipes, self.RECIPE_ACTIONS[action])(*args)
            if action == 'verify_model_files':
                payload = p['payload']
                plan = self.file_checks.preview(payload['recipe_id'], payload['revision'], payload.get('baseline_task_id'))
                return self.file_check_store.submit_check(principal.identity, key, payload, plan)
            if action == 'assess_recipe':
                payload=p['payload']; plan=self.recipe_assessments.preview(payload['recipe_id'],payload['revision'],payload['baseline_task_id'])
                return self.assessment_store.submit_assessment(principal.identity,key,payload,plan)
            if action == 'verify_recipe_runtime':
                if not self.verify_recipe_runtime: raise NotImplementedError()
                payload=p['payload']; plan=self.recipe_runtimes.preview(payload['recipe_id'],payload['revision'],payload['assessment_task_id'])
                return self.runtime_store.submit_runtime(principal.identity,key,payload,plan)
            if action=='verify_recipe_model':
                if not self.verify_recipe_model:raise NotImplementedError()
                payload=p['payload'];plan=self.model_validations.preview(payload['recipe_id'],payload['revision'],payload['runtime_task_id'])
                return self.model_validation_store.submit_model(principal.identity,key,payload,plan)
            if action == 'apply_mode':
                if not self.execute_modes: raise NotImplementedError()
                if self.control_generation is not None:
                    if p['payload'].get('control_generation') != self.control_generation: raise ValueError('提交时控制权版本已变化，请重新检查并确认')
                    document = self.modes.get(p['payload']['mode_id'], p['payload']['revision'])
                    plan_mode(document, self.snapshot())
            return self.tasks.submit(principal.identity, key, action, p['payload'])
        if method == 'tasks.withdraw':
            if p.get('action')==SUCCESSOR_ACTION:
                fields(p,('key','action','payload'));ingress_payload(p['payload'])
                return self.ingress_store.withdraw(principal.identity,text(p['key'],'幂等键'),SUCCESSOR_ACTION,p['payload'],before_write=lambda:self.ingress_store.permission(principal.identity,self.ingress_authority,mutate=True))
            if p.get('action') in INGRESS_ACTIONS:
                fields(p,('key','action','payload'));operation=self.ingress_store.withdraw_migration if p['action']==INGRESS_ACTION else self.ingress_store.withdraw_recovery
                return operation(principal.identity,text(p['key'],'幂等键'),p['payload'],self.ingress_authority)
            if p.get('action')==MAINTENANCE_ACTION:
                fields(p,('key','action','payload'));maintenance_payload(p['payload']);return self.maintenance_store.withdraw_maintenance(principal.identity,text(p['key'],'幂等键'),p['payload'],self.maintenance_authority)
            if p.get('action') in (DOWNLOAD_ACTION,*DOWNLOAD_CONTROLS):
                fields(p,('key','action','payload'));(download_payload if p['action']==DOWNLOAD_ACTION else check_resume_payload if p['action']=='resume_download' else check_control_payload)(p['payload']);return self.tasks.withdraw(principal.identity,text(p['key'],'幂等键'),p['action'],p['payload'])
            if p.get('action')==STORAGE_ACTION:
                fields(p,('key','action','payload'));storage_payload(p['payload']);return self.tasks.withdraw(principal.identity,text(p['key'],'幂等键'),p['action'],p['payload'])
            if p.get('action') in BACKUP_ACTIONS:
                fields(p,('key','action','payload'));backup_payload(p['action'],p['payload']);return self.tasks.withdraw(principal.identity,text(p['key'],'幂等键'),p['action'],p['payload'])
            fields(p, ('key', 'action', 'payload'))
            if p['action'] in SCHEDULE_ACTIONS:
                schedule_payload(p['action'],p['payload'])
                return self.tasks.withdraw(principal.identity,text(p['key'],'幂等键'),p['action'],p['payload'])
            if p['action'] in ALERT_ACTIONS:
                alert_payload(p['action'], p['payload'])
                return self.tasks.withdraw(principal.identity, text(p['key'], '幂等键'), p['action'], p['payload'])
            if p['action'] in CONFIGURATION_ACTIONS:
                configuration_payload(p['action'], p['payload'])
                return self.tasks.withdraw(principal.identity, text(p['key'], '幂等键'), p['action'], p['payload'])
            if p['action']=='verify_recipe_model':
                model_payload(p['payload']);return self.tasks.withdraw(principal.identity,text(p['key'],'幂等键'),p['action'],p['payload'])
            if p['action'] == 'verify_recipe_runtime':
                runtime_payload(p['payload'])
                return self.tasks.withdraw(principal.identity,text(p['key'],'幂等键'),p['action'],p['payload'])
            if p['action'] == 'assess_recipe':
                assessment_payload(p['payload'])
                return self.tasks.withdraw(principal.identity,text(p['key'],'幂等键'),p['action'],p['payload'])
            if p['action'] == 'verify_model_files':
                check_payload(p['payload'])
                return self.tasks.withdraw(principal.identity, text(p['key'], '幂等键'), p['action'], p['payload'])
            if p['action'] in self.RECIPE_ACTIONS:
                self.recipe_payload(p['action'], p['payload'])
                return self.tasks.withdraw(principal.identity, text(p['key'], '幂等键'), p['action'], p['payload'])
            if p['action'] != 'apply_mode': raise ValueError('仅支持撤销未受理的模式提交')
            fields(p['payload'], ('mode_id', 'revision'), ('control_generation',))
            text(p['payload']['mode_id'], '模式 ID'); positive(p['payload']['revision'], '修订')
            if 'control_generation' in p['payload']: text(p['payload']['control_generation'], '控制权版本', 128)
            return self.tasks.withdraw(principal.identity, text(p['key'], '幂等键'), p['action'], p['payload'])
        if method == 'tasks.find':
            fields(p, ('key',))
            return {'task': self.tasks.find(principal.identity, text(p['key'], '幂等键'))}
        if method == 'tasks.list':
            fields(p, (), ('limit',))
            excluded=() if principal.role=='admin' and self.role_lookup(principal.identity)=='admin' else (DOWNLOAD_ACTION,*DOWNLOAD_CONTROLS,MAINTENANCE_ACTION,*INGRESS_RESERVED_ACTIONS)
            return self.tasks.list(p.get('limit',100),summary=True,exclude_actions=excluded)
        if method in ('tasks.get', 'tasks.result', 'tasks.cancel', 'tasks.events'):
            fields(p, ('task_id',), ('after',) if method == 'tasks.events' else ())
            task_id = text(p['task_id'], '任务 ID')
            task = self.tasks.get(task_id)
            if method == 'tasks.get':
                return task
            if method == 'tasks.result':
                if task['action'] == 'inspect':
                    return self.diagnostic_access.release_result(principal.identity, principal.role, task_id)
                records=self.tasks.checkpoints(task_id,exclude_prefix='maintenance-recovery-draft:') if task['action']==MAINTENANCE_ACTION else self.tasks.checkpoints(task_id)
                if task['action']=='recover_ingress':
                    plan=self.ingress_store.recovery_history(task_id)
                    if 'ingress-recovery-plan' in records and records['ingress-recovery-plan']!=plan:raise ValueError('原恢复历史计划与持久引用不符')
                    records['ingress-recovery-plan']=plan
                return records
            if method == 'tasks.cancel':
                if task['actor'] != principal.identity and principal.role != 'admin':
                    return self._forbidden_cancel()
                if task['action'] in INGRESS_RESERVED_ACTIONS:
                    operation=self.ingress_store.cancel_recovery if task['action']=='recover_ingress' else self.ingress_store.request_cancel
                    operation(task_id,principal.identity,self.ingress_authority);self.ingress_wakeup.set();return self.tasks.get(task_id)
                if task['action']==MAINTENANCE_ACTION:
                    self.maintenance_store.request_cancel(task_id,principal.identity,self.maintenance_authority);self.maintenance_wakeup.set();return self.tasks.get(task_id)
                if task['action']==DOWNLOAD_ACTION:
                    self.download_store.signal_download(task_id,'cancel',lambda unused:self.download_authority(principal.identity));self.download_wakeup.set();return self.tasks.get(task_id)
                (self.runtime_store if task['action']=='verify_recipe_runtime' else self.model_validation_store if task['action']=='verify_recipe_model' else self.tasks).request_cancel(task_id)
                return self.tasks.get(task_id)
            after = p.get('after', 0)
            if type(after) is not int or not 0 <= after <= 2 ** 31 - 1:
                raise ValueError('事件游标无效')
            return self.tasks.events(task_id, after)
        raise ValueError('不支持的固定操作')

    @staticmethod
    def _forbidden_cancel():
        raise ValueError('无权取消其他身份提交的任务')
