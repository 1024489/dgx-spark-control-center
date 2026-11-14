"""固定入口文件组的内部迁移事务；不启动容器，不开放入口，不接公开写RPC。"""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time

from core.database import canonical
from core.ingress_gates import prepare_gate_config
from core.ingress_legacy import prepare_legacy_gate_source
from .download_control import CONTROL_FILES
from .ingress_control import CONFIGS, MAIN, sources, containers
from .model_runtime import read_boot_id, read_docker_json
from .power_control import boot
from .runtime_sandbox import require_settled
from .writer_guard import render_wrapper

COMPONENT_FILES=CONTROL_FILES+('agents/power_control.py','agents/maintenance_control.py','agents/ingress_control.py','core/ingress_gates.py','core/ingress_legacy.py','agents/ingress_migration.py')
LIMIT=1024*1024
def digest(raw):return hashlib.sha256(raw).hexdigest()
def text(value):return json.dumps(value,ensure_ascii=False,sort_keys=True)
def sha(value):return isinstance(value,str) and re.fullmatch(r'[0-9a-f]{64}',value) is not None


class IngressMigration:
    def __init__(self,node,component_digest,source_sha256=None,command=None,predecessor=None):
        self.node=node;self.home=node.root.parent;self.expected_component=component_digest;self.fault=lambda stage:None
        if source_sha256 is not None and not sha(source_sha256):raise ValueError('迁移原来源摘要无效')
        self.expected_source=source_sha256
        self.command=command
        self.predecessor=predecessor if predecessor is not None else command.get('predecessor') if isinstance(command,dict) else None
        if self.predecessor is not None:self.validate_predecessor(self.predecessor)
        if not sha(component_digest) or node.policy['role']!='head' or node.root!=self.home/'spark-mode' or node.state_dir!=self.home/'.local/state/sparkmanager-control' or self.home.resolve()!=self.home or node.component_root.resolve()!=node.component_root:raise ValueError('迁移只支持固定head布局和确切组件')
        self.paths=dict({label:self.home/path for label,path in CONFIGS.items()},implementation=node.root/'spark_legacy_remote.py',entry=node.root/'remote_agent.py',manifest=node.root/'manifest.json',readonly_policy=self.home/'.local/state/sparkmanager-node/policy.json',control_policy=node.state_dir/'policy.json',takeover=node.state_dir/'takeover.json',writer=node.state_dir/'writer.json')
        self.plan_path=node.state_dir/'ingress-migration.plan.json';self.active=node.state_dir/'ingress-migration.active.json'
        self.command_path=node.state_dir/'ingress-migration.command.json'

    def validate_command(self,value,migration_id,*,stored=False):
        common={'node_id','generation','component_digest','migration_id','source_sha256','command_revision','command_key','operation','expected_boot'}
        if isinstance(value,dict) and 'predecessor' in value:
            predecessor=value['predecessor'];common.add('predecessor')
            self.validate_predecessor(predecessor)
            if predecessor['migration_id']==migration_id or type(value.get('command_revision')) is not int or predecessor['command_revision']>=value['command_revision'] or value.get('operation') not in ('prepare','rollback') or value['operation']=='rollback' and value.get('plan_sha256') is not None:raise ValueError('继任命令的原关闭屏障或序号无效')
        if isinstance(value,dict) and 'unprepared_source_sha256' in value:
            if value.get('operation')!='rollback' or value.get('plan_sha256') is not None or not sha(value['unprepared_source_sha256']):raise ValueError('重新确认来源只允许未准备的原意图撤销')
            common.add('unprepared_source_sha256')
        if not isinstance(value,dict) or value.get('operation') not in ('prepare','apply','rollback') or set(value)!=common|({'plan_sha256'} if value['operation']!='prepare' else set()) or value['node_id']!=self.node.policy['node_id'] or value['generation']!=self.node.policy['generation'] or value['component_digest']!=self.expected_component or value['migration_id']!=migration_id or not isinstance(migration_id,str) or re.fullmatch(r'[0-9a-f]{32}',migration_id) is None or not sha(value['source_sha256']) or not stored and self.expected_source is not None and value['source_sha256']!=self.expected_source or type(value['command_revision']) is not int or not 1<=value['command_revision']<=2**31-1 or not isinstance(value['command_key'],str) or re.fullmatch(r'[0-9a-f]{32}',value['command_key']) is None or not boot(value['expected_boot']) or value['operation']!='prepare' and not (sha(value['plan_sha256']) or value['operation']=='rollback' and value['plan_sha256'] is None):raise ValueError('原迁移命令身份、序号或完整参数无效')
        if len(canonical(value).encode())>4096:raise ValueError('当前命令超过固定预算，不能占用未来撤销空间')

    @staticmethod
    def validate_predecessor(value):
        if not isinstance(value,dict) or set(value)!={'migration_id','source_sha256','command_revision','ledger_sha256'} or not isinstance(value['migration_id'],str) or re.fullmatch(r'[0-9a-f]{32}',value['migration_id']) is None or not sha(value['source_sha256']) or not sha(value['ledger_sha256']) or type(value['command_revision']) is not int or not 1<=value['command_revision']<=2**31-1:raise ValueError('继任前驱身份、来源、序号或账本摘要无效')

    @staticmethod
    def predecessor_reference(entry):
        command=entry['command']
        return dict(migration_id=command['migration_id'],source_sha256=command['source_sha256'],command_revision=command['command_revision'],ledger_sha256=entry['ledger_sha256'])

    def read_ledger(self):
        raw,_,_=self.read(self.command_path,private=True)
        if raw is None:return None,None
        value=json.loads(raw)
        if not isinstance(value,dict) or type(value.get('protocol_version')) is not int or value['protocol_version'] not in (1,2) or set(value)!=({'protocol_version','command'} if value['protocol_version']==1 else {'protocol_version','command','predecessors'}) or canonical(value).encode()!=raw:raise ValueError('迁移账本格式、版本或完整字节无效')
        current=value['command']
        if not isinstance(current,dict):raise ValueError('迁移账本缺少完整当前命令')
        self.validate_command(current,current.get('migration_id'),stored=True)
        if value['protocol_version']==1:
            if 'predecessor' in current:raise ValueError('旧账本不能声称已经接续前驱')
            return value,raw
        history=value['predecessors']
        if not isinstance(history,list) or not history or len(canonical(dict(protocol_version=2,command={},predecessors=history)).encode())>LIMIT-4096:raise ValueError('封存链缺失或未保留未来撤销空间')
        commands=[]
        for entry in history:
            if not isinstance(entry,dict) or set(entry)!={'command','ledger_sha256','successor_id','successor_source_sha256'} or not isinstance(entry['command'],dict):raise ValueError('封存链记录字段无效')
            command=entry['command'];self.validate_command(command,command.get('migration_id'),stored=True)
            if command['operation']!='rollback' or command['plan_sha256'] is not None or not sha(entry['ledger_sha256']):raise ValueError('只有未准备且已经明确关闭的原意图可封存')
            commands.append(command)
        identities=[command['migration_id'] for command in (*commands,current)]
        if len(set(identities))!=len(identities):raise ValueError('封存链不能重复原编号或回到旧编号')
        for index,(entry,command) in enumerate(zip(history,commands)):
            prefix=dict(protocol_version=1,command=command) if index==0 else dict(protocol_version=2,command=command,predecessors=history[:index])
            following=commands[index+1] if index+1<len(commands) else current
            if digest(canonical(prefix).encode())!=entry['ledger_sha256'] or entry['successor_id']!=following['migration_id'] or entry['successor_source_sha256']!=following['source_sha256'] or command['command_revision']>=following['command_revision']:raise ValueError('原账本摘要、相邻继任或全局序号不符')
            if 'predecessor' in command and (index==0 or command['predecessor']!=self.predecessor_reference(history[index-1])):raise ValueError('封存命令不是原链的确切前驱')
        if 'predecessor' in current and current['predecessor']!=self.predecessor_reference(history[-1]):raise ValueError('当前命令不能从其他旧编号分叉')
        return value,raw

    def selected_command(self,migration_id,*,allow_stage=False,write=False):
        ledger,raw=self.read_ledger()
        if not allow_stage and os.path.lexists(self.command_path.with_name(self.command_path.name+'.spark-ingress-next')):raise ValueError('原迁移命令仍有未确认暂存')
        if ledger is None:
            if self.predecessor is not None:raise ValueError('原关闭账本不存在，不能报告继任未受理')
            return None,None,[],False,False
        current=ledger['command'];history=ledger.get('predecessors',[])
        if current['migration_id']==migration_id:
            self.validate_command(current,migration_id)
            if self.predecessor is not None and (not history or self.predecessor!=self.predecessor_reference(history[-1])):raise ValueError('当前原编号的前驱引用不符')
            return current,raw,history,False,False
        for index,entry in enumerate(history):
            if entry['command']['migration_id']==migration_id:
                if write:raise ValueError('该原编号已经永久封存，不能以更高序号重新写入')
                self.validate_command(entry['command'],migration_id)
                if self.predecessor is not None and (index==0 or self.predecessor!=self.predecessor_reference(history[index-1])):raise ValueError('封存编号的原前驱不符')
                return entry['command'],raw,history,True,False
        reference=dict(migration_id=current['migration_id'],source_sha256=current['source_sha256'],command_revision=current['command_revision'],ledger_sha256=digest(raw))
        if self.predecessor!=reference or current['operation']!='rollback' or current['plan_sha256'] is not None:raise ValueError('只能从确切当前未准备撤销屏障接续，不能分叉或猜测不存在')
        if self.read(self.plan_path,private=True)[0] is not None or any(os.path.lexists(path) for path in (self.active,self.plan_path.with_name(self.plan_path.name+'.spark-ingress-next'),self.active.with_name(self.active.name+'.spark-ingress-next'))):raise ValueError('前驱仍有原备份或未知现场，不能接续')
        return None,raw,history,False,True

    def command_record(self,migration_id,allow_stage=False):
        command,raw,_,_,_=self.selected_command(migration_id,allow_stage=allow_stage)
        return command,raw

    def admit_command(self,migration_id,operation):
        if self.command is None:
            ledger,_=self.read_ledger()
            if self.predecessor is not None or ledger is not None and ledger['protocol_version']==2:raise ValueError('继任写入也必须绑定持久命令身份')
            return
        self.validate_command(self.command,migration_id)
        if self.command['operation']!=operation:raise ValueError('原迁移命令动作不匹配')
        old,raw,history,_,transition=self.selected_command(migration_id,allow_stage=True,write=True)
        if old is not None and (self.command['command_revision']<old['command_revision'] or self.command['command_revision']==old['command_revision'] and self.command!=old):raise ValueError('原迁移命令已被后续明确操作取代或同序号参数变化')
        if transition:
            previous=json.loads(raw)['command']
            if self.command.get('predecessor')!=self.predecessor or self.command['command_revision']<=previous['command_revision']:raise ValueError('继任首命令未绑定当前屏障或更高序号')
            history=[*history,dict(command=previous,ledger_sha256=digest(raw),successor_id=migration_id,successor_source_sha256=self.command['source_sha256'])]
        encoded=canonical(dict(protocol_version=2,command=self.command,predecessors=history) if history else dict(protocol_version=1,command=self.command)).encode()
        if len(encoded)>LIMIT or history and len(canonical(dict(protocol_version=2,command={},predecessors=history)).encode())>LIMIT-4096:raise ValueError('账本未保留未来撤销空间，不能再接续')
        pending,_,_=self.read(self.command_path.with_name(self.command_path.name+'.spark-ingress-next'),private=True,empty=True)
        if pending is not None and pending!=encoded:raise ValueError('命令暂存未完整绑定本次原序号和原参数，不能清理或重放')
        self.put(self.command_path,encoded,0o600,(raw,),'command')

    def closed_handoff(self):
        raw,_,_=self.read(self.paths['writer'],private=True);owner=json.loads(raw)
        if not isinstance(owner,dict) or set(owner)!={'version','node_id','generation','owner'} or type(owner['version']) is not int or owner!=dict(version=1,node_id=self.node.policy['node_id'],generation=self.node.policy['generation'],owner='handoff'):raise ValueError('未准备迁移撤销要求确切handoff归属')
        policy,_,_=self.read(self.paths['control_policy'],private=True)
        if json.loads(policy)!=self.node.policy:raise ValueError('撤销时原控制策略已变化')
        values={name:self.read(self.paths[name])[0] for name in ('entry','implementation')}
        if any(raw is None or digest(raw)!=self.node.policy['files'][self.paths[name].name] for name,raw in values.items()):raise ValueError('撤销时原入口实现或包装来源不符')
        guard=self.read(self.node.component_root/'agents/writer_guard.py',private=True)[0]
        if render_wrapper('head',self.node.policy['node_id'],digest(values['implementation']),digest(guard)).encode()!=values['entry']:raise ValueError('撤销时原入口保护绑定不符')

    def reconfirm_unprepared(self,expected_boot,expected_source):
        first=sources(self.node,self.home);deadline=time.monotonic()+10;observed=containers(first[1],self.home,deadline,reader=read_docker_json);last=sources(self.node,self.home)
        repeated=containers(first[1],self.home,deadline,reader=read_docker_json);final=sources(self.node,self.home)
        if read_boot_id()!=expected_boot or first[0]!=last[0] or last[0]!=final[0] or observed!=repeated or final[6] or final[3]!=dict(prepared=True,owner='handoff',generation=self.node.policy['generation']) or any(value['running'] for value in observed.values()):raise ValueError('无计划撤销的当前完整来源、启动或停止状态变化')
        last=final
        raw,_,_,writer,component,_,_=last
        scope=dict(node_id=self.node.policy['node_id'],generation=self.node.policy['generation'],boot_id=expected_boot,protected_sha256=digest(canonical({name:digest(value) for name,value in raw.items()}).encode()),containers=observed,writer=writer,component_version=component['version'],component_digest=component['digest'])
        if digest(canonical(scope).encode())!=expected_source or read_boot_id()!=expected_boot or any(os.path.lexists(path.with_name(path.name+'.spark-ingress-next')) for path in self.paths.values()):raise ValueError('本次重新确认的完整来源不符或有未知暂存，未撤销')

    @contextmanager
    def directory(self,path):
        relative=path.relative_to(self.home)
        descriptor=os.open(self.home,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        try:
            for part in (None,*relative.parts):
                if part is not None:
                    child=os.open(part,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=descriptor);os.close(descriptor);descriptor=child
                info=os.fstat(descriptor)
                if info.st_uid!=os.geteuid() or info.st_mode&0o022:raise ValueError('迁移目录必须归当前账号且不可被组或其他账号写入')
            yield descriptor
        finally:os.close(descriptor)

    def named(self,directory,name,*,private=False,empty=False):
        try:descriptor=os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=directory)
        except FileNotFoundError:return None,None,None
        try:
            before=os.fstat(descriptor)
            if not stat.S_ISREG(before.st_mode) or before.st_uid!=os.geteuid() or before.st_mode&(0o077 if private else 0o022) or before.st_nlink!=1 or not (0 if empty else 1)<=before.st_size<=LIMIT:raise ValueError('迁移来源文件身份、权限或大小无效')
            raw=bytearray()
            while len(raw)<=LIMIT:
                part=os.read(descriptor,min(65536,LIMIT+1-len(raw)))
                if not part:break
                raw.extend(part)
            after=os.fstat(descriptor);current=os.stat(name,dir_fd=directory,follow_symlinks=False)
            identity=lambda value:(value.st_dev,value.st_ino,value.st_mode,value.st_uid,value.st_gid,value.st_nlink,value.st_size,value.st_mtime_ns,value.st_ctime_ns)
            if identity(before)!=identity(after) or identity(after)!=identity(current) or len(raw)!=before.st_size:raise ValueError('迁移来源读取期间变化')
            return bytes(raw),stat.S_IMODE(before.st_mode),before.st_gid
        finally:os.close(descriptor)

    def read(self,path,**kwargs):
        with self.directory(path.parent) as directory:return self.named(directory,path.name,**kwargs)

    @contextmanager
    def locks(self,exclusive=True):
        descriptors=[]
        try:
            with self.directory(self.node.state_dir) as directory:
                for name in ('operation.lock','writer.lock'):
                    descriptor=os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=directory);descriptors.append(descriptor);info=os.fstat(descriptor)
                    if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_mode&0o077 or info.st_nlink!=1:raise ValueError('迁移原锁身份无效')
                    try:fcntl.flock(descriptor,(fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)|fcntl.LOCK_NB)
                    except BlockingIOError as error:raise ValueError('节点正在执行或交接，不能迁移') from error
            yield
        finally:
            for descriptor in reversed(descriptors):os.close(descriptor)

    def component(self):
        root=self.node.component_root;meta_raw,_,_=self.read(root/'release.json',private=True)
        meta=json.loads(meta_raw)
        if not isinstance(meta,dict) or set(meta)!={'version','digest'} or meta['version']!='0.14.0' or meta['digest']!=self.expected_component:raise ValueError('入口迁移需要完整且确切的0.14组件')
        values={name:self.read(root/name,private=True)[0].decode() for name in COMPONENT_FILES}
        if digest(canonical(values).encode())!=self.expected_component:raise ValueError('入口迁移完整组件摘要已变化')
        return values

    def settled(self):
        database=self.node.state_dir/'actions.sqlite'
        with self.directory(database.parent) as directory:
            try:info=os.stat(database.name,dir_fd=directory,follow_symlinks=False)
            except FileNotFoundError:info=None
            if info is not None and (not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_mode&0o077 or info.st_nlink!=1):raise ValueError('原节点数据库身份或权限无效')
        if info is not None:
            try:
                with sqlite3.connect(database.as_uri()+'?mode=ro',uri=True) as connection:
                    if connection.execute("SELECT 1 FROM node_actions WHERE status IS NOT 'succeeded' LIMIT 1").fetchone():raise ValueError('原节点动作尚未收尾，不能迁移入口')
            except sqlite3.Error as error:raise ValueError('不能核对原节点动作库') from error
        runtime=self.node.state_dir/'runtime'
        if runtime.exists() or runtime.is_symlink():require_settled(runtime)

    def after(self,before,modes,gids):
        configs={label:prepare_gate_config('embedding' if label.startswith('embedding') else label,before[label].encode(),digest(before[label].encode()))['after'] for label in CONFIGS}
        implementation=prepare_legacy_gate_source(before['implementation'].encode(),digest(before['implementation'].encode()))['after']
        record=json.loads(before['takeover']);base=record['after'];original=record['before']
        if record.get('phase')!='prepared' or original.get('writer') is not None or original.get('implementation') is not None or original.get('entry')!=before['implementation'] or base.get('implementation')!=before['implementation']:raise ValueError('迁移原交接基线不是完整且受支持的旧实现')
        expected_original=json.loads(base['manifest'])
        expected_original['files'].pop(str(self.paths['implementation']));expected_original['files'][str(self.paths['entry'])]=digest(before['implementation'].encode())
        old_policy=json.loads(base['control_policy']);expected_policy=dict(old_policy,files=dict(old_policy['files']),manifest_sha256=digest(original['manifest'].encode()))
        expected_policy['files'].pop(self.paths['implementation'].name);expected_policy['files'][self.paths['entry'].name]=digest(before['implementation'].encode())
        expected_reader=dict(json.loads(base['readonly_policy']),files=expected_policy['files'])
        if json.loads(original['manifest'])!=expected_original or json.loads(original['control_policy'])!=expected_policy or json.loads(original['readonly_policy'])!=expected_reader or old_policy.get('enabled') is not False:raise ValueError('迁移不能重写不一致的历史交接基线')
        guard=digest(self.read(self.node.component_root/'agents/writer_guard.py',private=True)[0])
        def rebase(snapshot,wrapped):
            updated=dict(snapshot,entry=render_wrapper('head',self.node.policy['node_id'],digest(implementation.encode()),guard) if wrapped else implementation,implementation=implementation if wrapped else None)
            manifest=json.loads(snapshot['manifest']);policy=json.loads(snapshot['control_policy']);reader=json.loads(snapshot['readonly_policy'])
            for label,content in configs.items():
                path=str(self.paths[label])
                if path in manifest['files']:manifest['files'][path]=digest(content.encode())
            manifest['production']['routes']={mode:digest(configs['embedding-'+mode].encode()) for mode in ('head','production')}
            for label in ('entry','implementation') if wrapped else ('entry',):manifest['files'][str(self.paths[label])]=digest(updated[label].encode());policy['files'][self.paths[label].name]=digest(updated[label].encode())
            updated['manifest']=text(manifest);updated['control_policy']=text(dict(policy,enabled=False,manifest_sha256=digest(updated['manifest'].encode())));updated['readonly_policy']=text(dict(reader,files=policy['files']))
            return updated
        rebased=dict(record,before=rebase(original,False),after=rebase(base,True),modes={name:modes[name] for name in base},gids={name:gids[name] for name in base},owner_uid=os.geteuid())
        current=dict(configs,**{label:rebased['after'][label] for label in ('implementation','entry','manifest','readonly_policy','control_policy')},takeover=text(rebased),writer=text(dict(json.loads(base['writer']),owner='handoff')))
        return current

    def staged(self,plan,name):
        path=self.paths[name].with_name(self.paths[name].name+'.spark-ingress-next');raw,mode,gid=self.read(path,empty=True)
        if raw is not None and (mode not in (0o600,plan['modes'][name]) or mode!=0o600 and gid!=plan['gids'][name] or not any(content.encode().startswith(raw) for content in (plan['before'][name],plan['after'][name]))):raise ValueError('迁移暂存不是原事务已知内容或权限')
        return raw is not None

    def put(self,path,data,mode,allowed,label,gid=None):
        gid=os.getegid() if gid is None else gid
        with self.directory(path.parent) as directory:
            actual,actual_mode,actual_gid=self.named(directory,path.name,empty=True)
            if actual not in allowed or actual is not None and (actual_mode!=mode or actual_gid!=gid):raise ValueError('迁移目标不是原事务已知内容或权限')
            temporary=path.name+'.spark-ingress-next';pending,pending_mode,pending_gid=self.named(directory,temporary,empty=True)
            if pending is not None:
                if pending_mode not in (0o600,mode) or pending_mode!=0o600 and pending_gid!=gid or not any(value is not None and value.startswith(pending) for value in (*allowed,data)):raise ValueError('迁移暂存内容不属于本次明确目标')
                os.unlink(temporary,dir_fd=directory)
            if actual==data:
                descriptor=os.open(path.name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=directory)
                try:
                    info=os.fstat(descriptor);named=os.stat(path.name,dir_fd=directory,follow_symlinks=False)
                    if (info.st_dev,info.st_ino,info.st_gid,stat.S_IMODE(info.st_mode))!=(named.st_dev,named.st_ino,gid,mode):raise ValueError('迁移目标补同步前身份变化')
                    os.fsync(descriptor);os.fsync(directory)
                finally:os.close(descriptor)
                return
            descriptor=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=directory)
            with os.fdopen(descriptor,'wb') as stream:stream.write(data);stream.flush();os.fchown(stream.fileno(),-1,gid);os.fchmod(stream.fileno(),mode);os.fsync(stream.fileno())
            current,current_mode,current_gid=self.named(directory,path.name,empty=True)
            if (current,current_mode,current_gid)!=(actual,actual_mode,actual_gid):raise ValueError('迁移目标在替换前变化')
            self.fault('before_replace:'+label)
            os.replace(temporary,path.name,src_dir_fd=directory,dst_dir_fd=directory);os.fsync(directory)

    def reference(self,migration_id,plan_sha256=None):
        if not isinstance(migration_id,str) or re.fullmatch(r'[0-9a-f]{32}',migration_id) is None or plan_sha256 is not None and not sha(plan_sha256):raise ValueError('迁移原编号或摘要无效')
        raw,_,_=self.read(self.plan_path,private=True)
        if raw is None:return None,None
        value=json.loads(raw)
        if self.expected_source is not None and (not isinstance(value,dict) or value.get('source_sha256')!=self.expected_source):raise ValueError('迁移原编号不能更换完整来源')
        if not isinstance(value,dict) or set(value)!={'protocol_version','migration_id','node_id','generation','component_digest','original_boot','source_sha256','before','after','modes','gids','owner_uid','guards'} or type(value['protocol_version']) is not int or value['protocol_version']!=1 or value['migration_id']!=migration_id or value['node_id']!=self.node.policy['node_id'] or value['generation']!=self.node.policy['generation'] or value['component_digest']!=self.expected_component or type(value['owner_uid']) is not int or value['owner_uid']!=os.geteuid() or not boot(value['original_boot']) or not sha(value['source_sha256']) or canonical(value).encode()!=raw or plan_sha256 is not None and digest(raw)!=plan_sha256:raise ValueError('原迁移备份身份或完整摘要不匹配')
        if any(not isinstance(value[key],dict) or set(value[key])!=set(self.paths) for key in ('before','after','modes','gids')) or any(not isinstance(content,str) or not 0<len(content.encode())<=LIMIT for key in ('before','after') for content in value[key].values()) or any(type(mode) is not int or not 0<=mode<=0o777 or mode&0o022 for mode in value['modes'].values()) or any(type(gid) is not int or not 0<=gid<=2**31-1 for gid in value['gids'].values()) or value['after']!=self.after(value['before'],value['modes'],value['gids']):raise ValueError('原迁移文件组或确定性目标不一致')
        if not isinstance(value['guards'],dict) or not all(isinstance(name,str) and not Path(name).is_absolute() and '..' not in Path(name).parts and isinstance(spec,dict) and set(spec)=={'sha256','mode','gid'} and sha(spec['sha256']) and type(spec['mode']) is int and not spec['mode']&0o022 and type(spec['gid']) is int and 0<=spec['gid']<=2**31-1 for name,spec in value['guards'].items()):raise ValueError('迁移原保护来源无效')
        return value,digest(raw)

    def ensure_active(self,plan,plan_sha256):
        expected=canonical(dict(migration_id=plan['migration_id'],plan_sha256=plan_sha256)).encode();actual,_,_=self.read(self.active,private=True,empty=True)
        if actual is not None and not expected.startswith(actual):raise ValueError('存在其他入口迁移保护，不能覆盖')
        self.put(self.active,expected,0o600,(None,actual),'active')

    def verify(self,plan,stopped=True):
        self.component()
        if stopped:self.settled()
        actual={}
        for name,path in self.paths.items():
            raw,mode,gid=self.read(path,private=name in ('writer','takeover','readonly_policy','control_policy'))
            if mode!=plan['modes'][name] or gid!=plan['gids'][name] or raw is None or raw.decode() not in (plan['before'][name],plan['after'][name]):raise ValueError('迁移文件或权限出现事务外变化，保持关闭等待核对')
            self.staged(plan,name)
            actual[name]=raw.decode()
        for name,spec in plan['guards'].items():
            raw,mode,gid=self.read(self.home/name)
            if raw is None or digest(raw)!=spec['sha256'] or mode!=spec['mode'] or gid!=spec['gid']:raise ValueError('迁移期间原保护来源发生变化')
        if stopped:
            manifest=json.loads(plan['before']['manifest']);deadline=time.monotonic()+10
            observed=containers(manifest,self.home,deadline,reader=read_docker_json)
            if any(value['running'] for value in observed.values()):raise ValueError('迁移必须保持全部固定入口容器停止，不会自动停启')
        return actual

    def summary(self,plan,plan_sha256,actual):
        try:
            raw,_,_=self.read(self.active,private=True,empty=True);active=raw is not None or any(self.staged(plan,name) for name in self.paths) or any(os.path.lexists(path.with_name(path.name+'.spark-ingress-next')) for path in (self.active,self.plan_path,self.command_path))
        except (ValueError,OSError):active=True
        before=actual==plan['before'];after=actual==plan['after'];phase='prepared' if active and before else 'needs_attention' if active else 'installed_closed' if after else 'rolled_back' if before else 'needs_attention'
        return dict(migration_id=plan['migration_id'],plan_sha256=plan_sha256,phase=phase,installed=after and not active,original_boot=plan['original_boot'],current_boot=read_boot_id(),target_hashes={name:digest(content.encode()) for name,content in plan['after'].items()},mutations_available=False,runtime_config_confirmed=False,services_restored=False,business_verified=False)

    def prepare(self,migration_id,source_sha256,expected_boot):
        if not sha(source_sha256) or not boot(expected_boot):raise ValueError('迁移需要原完整来源摘要与当前启动身份')
        with self.locks():
            self.component();self.settled();self.selected_command(migration_id,allow_stage=True,write=True);old,old_sha=self.reference(migration_id)
            if read_boot_id()!=expected_boot:raise ValueError('迁移准备的当前启动身份未确认')
            if old is not None:
                if old['source_sha256']!=source_sha256:raise ValueError('迁移原编号已绑定其他来源')
                self.admit_command(migration_id,'prepare')
                return self.summary(old,old_sha,self.verify(old))
            if self.read(self.active,private=True,empty=True)[0] is not None:raise ValueError('其他入口迁移仍未核对')
            first=sources(self.node,self.home);deadline=time.monotonic()+10;observed=containers(first[1],self.home,deadline,reader=read_docker_json);last=sources(self.node,self.home)
            if read_boot_id()!=expected_boot or first[0]!=last[0] or observed!=containers(first[1],self.home,deadline,reader=read_docker_json) or last[6] or last[3]!=dict(prepared=True,owner='handoff',generation=self.node.policy['generation']) or self.node.policy['enabled'] is not False or any(self.node.policy.get(key,{}).get('enabled',False) is not False for key in ('downloads','power')) or any(value['running'] for value in observed.values()):raise ValueError('完整来源、停止状态、关闭策略或交接归属未满足迁移条件')
            raw,manifest,mode,writer,component,plans,findings=last
            scope=dict(node_id=self.node.policy['node_id'],generation=self.node.policy['generation'],boot_id=expected_boot,protected_sha256=digest(canonical({name:digest(value) for name,value in raw.items()}).encode()),containers=observed,writer=writer,component_version=component['version'],component_digest=component['digest'])
            if digest(canonical(scope).encode())!=source_sha256:raise ValueError('迁移完整来源已变化，须重新核对')
            before={name:raw['config:'+name if name in CONFIGS else name].decode() for name in self.paths}
            evidence=json.loads(raw['filesystem-evidence']);modes={name:evidence['file:'+str(path.relative_to(self.home))]['mode'] for name,path in self.paths.items()};gids={name:evidence['file:'+str(path.relative_to(self.home))]['gid'] for name,path in self.paths.items()}
            if any(mode>0o777 or mode&0o022 for mode in modes.values()) or any(gid not in {*os.getgroups(),os.getegid()} for gid in gids.values()):raise ValueError('不能在当前身份下保持原文件权限及组归属，拒绝迁移')
            for path in self.paths.values():
                if self.read(path.with_name(path.name+'.spark-ingress-next'),empty=True)[0] is not None:raise ValueError('首次迁移前存在暂存，必须先核对其原事务')
            guards={}
            for path,expected in {**manifest['files'],**{str(self.node.root/name):value for name,value in self.node.policy['files'].items()}}.items():
                path=Path(path)
                if path in self.paths.values():continue
                info=evidence['file:'+str(path.relative_to(self.home))]
                guards[str(path.relative_to(self.home))]=dict(sha256=expected,mode=info['mode'],gid=info['gid'])
            plan=dict(protocol_version=1,migration_id=migration_id,node_id=self.node.policy['node_id'],generation=self.node.policy['generation'],component_digest=self.expected_component,original_boot=expected_boot,source_sha256=source_sha256,before=before,after=self.after(before,modes,gids),modes=modes,gids=gids,owner_uid=os.geteuid(),guards=guards)
            encoded=canonical(plan).encode()
            if len(encoded)>LIMIT:raise ValueError('迁移整组备份超过固定上限')
            self.verify(plan);self.admit_command(migration_id,'prepare');self.put(self.plan_path,encoded,0o600,(None,),'plan');plan_sha=digest(encoded);self.ensure_active(plan,plan_sha)
            return self.summary(plan,plan_sha,before)

    def execute(self,migration_id,plan_sha256,expected_boot,direction):
        if not sha(plan_sha256) and not (direction=='before' and self.command is not None and plan_sha256 is None):raise ValueError('继续原迁移需要确切计划摘要')
        if not boot(expected_boot):raise ValueError('继续原迁移需要明确当前boot')
        with self.locks():
            self.component();self.selected_command(migration_id,allow_stage=True,write=True);plan,plan_sha=self.reference(migration_id,plan_sha256)
            if plan is None:
                if direction!='before' or self.command is None or plan_sha256 is not None or read_boot_id()!=expected_boot or self.node.policy['enabled'] is not False or any(self.node.policy.get(key,{}).get('enabled',False) is not False for key in ('downloads','power')) or any(os.path.lexists(path) for path in (self.active,self.plan_path.with_name(self.plan_path.name+'.spark-ingress-next'),self.active.with_name(self.active.name+'.spark-ingress-next'))):raise ValueError('没有完整原计划，不能执行文件回退或清除未知现场')
                self.closed_handoff();self.settled()
                if 'unprepared_source_sha256' in self.command or self.predecessor is not None:self.reconfirm_unprepared(expected_boot,self.command.get('unprepared_source_sha256',self.command['source_sha256']))
                self.admit_command(migration_id,'rollback');return None
            if self.command is not None and 'unprepared_source_sha256' in self.command:raise ValueError('已存在原备份，不能按无计划来源撤销')
            if not sha(plan_sha256):raise ValueError('已有迁移备份必须绑定确切计划摘要')
            actual=self.verify(plan)
            if read_boot_id()!=expected_boot:raise ValueError('当前启动身份与本次明确确认不符')
            self.admit_command(migration_id,'apply' if direction=='after' else 'rollback')
            target=plan[direction]
            # 原备份不可改写；仅核对、同步同一字节并清理本事务已知元数据暂存。
            plan_raw,plan_mode,plan_gid=self.read(self.plan_path,private=True)
            self.put(self.plan_path,plan_raw,plan_mode,(plan_raw,),'plan',gid=plan_gid)
            self.ensure_active(plan,plan_sha)
            for name,path in self.paths.items():
                actual=self.verify(plan)
                if read_boot_id()!=expected_boot:raise ValueError('迁移期间启动身份变化')
                self.put(path,target[name].encode(),plan['modes'][name],(plan['before'][name].encode(),plan['after'][name].encode()),name,gid=plan['gids'][name]);self.fault('after:'+name)
            actual=self.verify(plan)
            if actual!=target or read_boot_id()!=expected_boot:raise ValueError('原迁移完整文件组未确认')
            expected=canonical(dict(migration_id=migration_id,plan_sha256=plan_sha)).encode()
            with self.directory(self.active.parent) as directory:
                if self.named(directory,self.active.name,private=True)[0]!=expected:raise ValueError('原迁移保护发生变化')
                os.unlink(self.active.name,dir_fd=directory)
                try:os.fsync(directory)
                except OSError:
                    # 清保护的落盘失败时重新留下原保护；明确重试前不能确认完成。
                    self.put(self.active,expected,0o600,(None,),'active')
                    raise
            return self.summary(plan,plan_sha,actual)

    def apply(self,migration_id,plan_sha256,expected_boot):return self.execute(migration_id,plan_sha256,expected_boot,'after')
    def rollback(self,migration_id,plan_sha256,expected_boot):return self.execute(migration_id,plan_sha256,expected_boot,'before')
    def status(self,migration_id,plan_sha256):
        if not sha(plan_sha256):raise ValueError('查询原迁移需要确切计划摘要')
        return self.inspect(migration_id,plan_sha256,require_plan=True)[0]

    def lookup(self,migration_id):
        return self.inspect(migration_id)[0]

    def fence(self,migration_id):
        with self.locks(False):
            self.component();command,raw,_,sealed,_=self.selected_command(migration_id)
            if sealed or command is None or command['operation']!='rollback' or command['plan_sha256'] is not None or self.node.policy['enabled'] is not False or any(self.node.policy.get(key,{}).get('enabled',False) is not False for key in ('downloads','power')):raise ValueError('只有当前未准备且关闭的原意图可提供接续屏障')
            if self.read(self.plan_path,private=True)[0] is not None or any(os.path.lexists(path) for path in (self.active,self.plan_path.with_name(self.plan_path.name+'.spark-ingress-next'),self.active.with_name(self.active.name+'.spark-ingress-next'))):raise ValueError('原备份或未知元数据仍存在，不能提供未准备屏障')
            self.closed_handoff();self.settled()
            return dict(protocol_version=1,scope='ingress_successor_fence',node_id=self.node.policy['node_id'],generation=self.node.policy['generation'],component_digest=self.expected_component,predecessor=self.predecessor_reference(dict(command=command,ledger_sha256=digest(raw))),command=command,revoked_without_plan=True)

    def inspect(self,migration_id,plan_sha256=None,require_plan=False):
        with self.locks(False):
            self.component();command,_,_,sealed,_=self.selected_command(migration_id)
            if sealed:
                if require_plan:raise ValueError('封存的未准备原编号没有备份，不能读取继任计划')
                return None,command
            plan,plan_sha=self.reference(migration_id,plan_sha256)
            if plan is None:
                if require_plan or any(os.path.lexists(path) for path in (self.active,self.plan_path.with_name(self.plan_path.name+'.spark-ingress-next'),self.active.with_name(self.active.name+'.spark-ingress-next'))):raise ValueError('原迁移不存在或元数据仍未确认')
                return None,command
            try:return self.summary(plan,plan_sha,self.verify(plan,stopped=False)),command
            except (ValueError,OSError):
                result=self.summary(plan,plan_sha,{})
                result.update(phase='needs_attention',installed=False)
                return result,command


def handle(node,method,params):
    operation=method.removeprefix('ingress.migration.')
    common={'node_id','generation','component_digest','migration_id','source_sha256'}
    extra={'prepare':{'expected_boot'},'apply':{'plan_sha256','expected_boot'},'rollback':{'plan_sha256','expected_boot'},'status':{'plan_sha256'},'find':set(),'fence':set()}
    for key in ('prepare','apply','rollback'):extra[key]|={'command_revision','command_key'}
    if operation in ('prepare','rollback','find','status') and isinstance(params,dict) and 'predecessor' in params:extra[operation].add('predecessor')
    if operation=='rollback' and isinstance(params,dict) and 'unprepared_source_sha256' in params:extra[operation].add('unprepared_source_sha256')
    if operation not in extra or not isinstance(params,dict) or set(params)!=common|extra[operation] or params['node_id']!=node.policy['node_id'] or params['generation']!=node.policy['generation'] or not sha(params['source_sha256']):raise ValueError('固定原迁移请求字段、节点或代次无效')
    command=dict(params,operation=operation) if operation in ('prepare','apply','rollback') else None
    migration=IngressMigration(node,params['component_digest'],params['source_sha256'],command=command,predecessor=params.get('predecessor'))
    if command is not None:migration.validate_command(command,params['migration_id'])
    if operation=='prepare':status=migration.prepare(params['migration_id'],params['source_sha256'],params['expected_boot'])
    elif operation=='fence':return dict(ok=True,result=migration.fence(params['migration_id']))
    elif operation=='find':pass
    elif operation=='status':
        if not sha(params['plan_sha256']):raise ValueError('查询原迁移需要确切计划摘要')
    else:status=getattr(migration,operation)(params['migration_id'],params['plan_sha256'],params['expected_boot'])
    status,current=migration.inspect(params['migration_id'],params.get('plan_sha256') if operation=='status' else None,require_plan=operation=='status')
    revoked=status is None and current is not None and current['operation']=='rollback' and current['plan_sha256'] is None
    return dict(ok=True,result=dict(protocol_version=2,**{key:params[key] for key in common},found=status is not None,status=status,command=current,revoked_without_plan=revoked))
