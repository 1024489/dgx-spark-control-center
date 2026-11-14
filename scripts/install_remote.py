"""安装本应用自有用户服务；不操作模型、容器、网络或系统权限。"""
import hashlib
import fcntl
import json
import os
import re
import subprocess
import sqlite3
import stat
import sys
import time
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

MARKER = '# Spark 管理中心自有服务'


def confirm_control_closed(home):
    path = Path(home) / '.local/state/sparkmanager/control.json'
    if not path.exists() and not path.is_symlink(): return
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1:
        raise ValueError('安装控制配置必须为私有普通文件')
    value = json.loads(path.read_text())
    if not isinstance(value, dict) or value.get('enabled') is not False or any(value.get(field,False) is not False for field in ('runtime_probes','model_probes','downloads','power_maintenance','ingress_migration','completion_recovery')):
        raise ValueError('模式、运行时、GPU模型及入口迁移执行必须均已关闭')


@contextmanager
def installation_lock(home):
    state = Path(home) / '.local/state/sparkmanager'
    if state.is_symlink(): raise ValueError('安装状态目录不能为符号链接')
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = state.stat()
    if info.st_uid != os.geteuid() or info.st_mode & 0o077: raise ValueError('安装状态目录必须为当前账号私有')
    descriptor = os.open(state / 'installation.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1:
            raise ValueError('安装锁文件身份无效')
        try: fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc: raise ValueError('另一安装或恢复流程尚未结束') from exc
        yield
    finally:
        os.close(descriptor)


@contextmanager
def stopped_idle_service(home, run=subprocess.run):
    home = Path(home); state = home / '.local/state/sparkmanager'; database = state / 'control.sqlite'
    unit = home / '.config/systemd/user/spark-manager.service'
    with installation_lock(home):
        for path in (unit, database, state / 'control.json'):
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1:
                raise ValueError('停机所需文件身份或权限无效')
        confirm_control_closed(home)
        if not unit.read_text().startswith(MARKER + '\n') or json.loads((state / 'control.json').read_text()).get('enabled') is not False:
            raise ValueError('必须确认本应用自有服务且设备控制已关闭')
        db = sqlite3.connect(database, timeout=5, isolation_level=None)
        try:
            # 提交和任务领取均需写事务；屏障保留至服务确认停止。
            db.execute('BEGIN IMMEDIATE')
            count = db.execute("SELECT COUNT(*) FROM tasks WHERE status NOT IN ('succeeded','failed','cancelled','rolled_back')").fetchone()[0]
            locks = db.execute('SELECT COUNT(*) FROM resource_locks').fetchone()[0]
            if count or locks: raise ValueError('仍有未完成任务或资源锁，拒绝停止管理服务')
            run(['systemctl', '--user', 'stop', 'spark-manager.service'], check=True, capture_output=True, timeout=20)
            result = run(['systemctl', '--user', 'show', 'spark-manager.service', '--property=ActiveState,MainPID'], check=True, capture_output=True, text=True, timeout=10)
            values = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
            if values.get('ActiveState') != 'inactive' or values.get('MainPID') != '0':
                raise ValueError('管理服务尚未确认停止')
        finally:
            if db.in_transaction: db.rollback()
            db.close()
        yield database


def validate_bundle(bundle):
    if not isinstance(bundle, dict) or set(bundle) != {'version', 'digest', 'files'}:
        raise ValueError('组件包字段无效')
    if not isinstance(bundle['version'], str) or not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', bundle['version']):
        raise ValueError('组件版本无效')
    files = bundle['files']
    if not isinstance(files, dict) or not {'controller/daemon.py', 'controller/client.py', 'core/database.py', 'agents/readonly_probe.py'} <= set(files):
        raise ValueError('组件包缺少必要文件')
    for name, content in files.items():
        path = PurePosixPath(name)
        if len(path.parts) != 2 or path.parts[0] not in ('controller', 'core', 'agents') or not re.fullmatch(r'[a-z_]+\.py', path.name):
            raise ValueError('组件路径超出安装范围')
        if not isinstance(content, str) or len(content.encode()) > 200000:
            raise ValueError('组件内容无效或超限')
    encoded = json.dumps(files, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
    if hashlib.sha256(encoded).hexdigest() != bundle['digest']:
        raise ValueError('组件包完整性校验失败')
    return encoded


def write_private(path, content):
    if path.is_symlink():
        raise ValueError('拒绝覆盖符号链接文件')
    with open(path, 'w', opener=lambda p, flags: os.open(p, flags, 0o600)) as stream:
        stream.write(content)
    path.chmod(0o600)


def confirm_stopped(home,*,daemon_locked=False):
    data = home / '.local/state/sparkmanager'
    lock = data / 'daemon.lock'
    if lock.is_symlink():
        raise ValueError('管理服务锁状态无效')
    if lock.exists() and not daemon_locked:
        with lock.open('r') as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ValueError('管理服务仍在运行，拒绝替换组件') from exc
    database = data / 'control.sqlite'
    if database.exists():
        if database.is_symlink():
            raise ValueError('管理数据库状态无效')
        try:
            with sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True, timeout=1) as db:
                count = db.execute("SELECT COUNT(*) FROM tasks WHERE status NOT IN ('succeeded','failed','cancelled','rolled_back')").fetchone()[0]
            if count:
                raise ValueError('仍有待执行或待核查任务，拒绝更换组件')
        except sqlite3.Error as exc:
            raise ValueError('无法核对任务数据库状态，拒绝升级') from exc


def switch_current(base, target):
    temporary = base / 'current.next'
    if temporary.exists() or temporary.is_symlink():
        raise ValueError('存在未完成安装入口，请先核对')
    temporary.symlink_to(target)
    os.replace(temporary, base / 'current')


def confirm_database_compatible(home,version):
    path=Path(home)/'.local/state/sparkmanager/control.sqlite'
    if not path.exists() and not path.is_symlink():return
    info=path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_mode&0o077 or info.st_nlink!=1:raise ValueError('数据库格式检查需要私有普通文件')
    with sqlite3.connect(path.absolute().as_uri()+'?mode=ro',uri=True,timeout=1) as db:
        objects=db.execute("SELECT lower(name),type,sql FROM sqlite_master WHERE lower(name) IN ('ingress_origins','ingress_origins_next','ingress_origin_slots','ingress_origin_schema')").fetchall()
        recovery=db.execute("SELECT lower(name),type,sql FROM sqlite_master WHERE lower(name) IN ('maintenance_recovery_schema','maintenance_completion_previews','maintenance_completion_intents')").fetchall()
        archive=db.execute("SELECT lower(name),type,sql FROM sqlite_master WHERE lower(name)='maintenance_completion_archives'").fetchall()
        approval_objects=db.execute("SELECT lower(name),type,sql FROM sqlite_master WHERE lower(name) IN ('mode_recovery_approvals','mode_recovery_approval_requests')").fetchall()
        checkpoint=db.execute("SELECT type FROM sqlite_master WHERE lower(name)='task_checkpoints'").fetchone()
        if checkpoint is not None and checkpoint[0]!='table':raise ValueError('任务检查点名称被未知对象占用')
        has_fences=checkpoint is not None and db.execute("SELECT 1 FROM task_checkpoints WHERE substr(name,1,33)='maintenance-recovery-draft:fence:' LIMIT 1").fetchone() is not None
        if any(kind!='table' for name,kind,sql in recovery):raise ValueError('维护恢复数据库存在未知结构')
        recovery_defs={name:sql for name,kind,sql in recovery}
        if not objects:
            if has_fences or recovery or archive or approval_objects or db.execute("SELECT 1 FROM sqlite_master WHERE substr(lower(name),1,8)='ingress_'").fetchone():raise ValueError('入口或维护恢复子对象仍在而主记录缺损，禁止切换组件')
            return
        if any(kind!='table' or name=='ingress_origins_next' for name,kind,sql in objects):raise ValueError('数据库格式存在未知结构，禁止切换组件')
        if db.execute("SELECT 1 FROM sqlite_master WHERE type IN ('trigger','index') AND sql IS NOT NULL AND lower(tbl_name) IN ('ingress_origins','ingress_origin_slots','ingress_origin_schema','maintenance_recovery_schema','maintenance_completion_previews','maintenance_completion_intents')").fetchone():raise ValueError('数据库格式存在未知索引或触发器')
        # 远程引导尚未安装候选源码，须独立识别与候选相同的固定DDL。
        origins='CREATE TABLE ingress_origins(migration_id TEXT PRIMARY KEY,node_id TEXT NOT NULL,generation TEXT NOT NULL,spec TEXT NOT NULL,last_revision INTEGER NOT NULL,node_plan_sha256 TEXT)'
        expected={'ingress_origins':origins,
                  'ingress_origin_slots':'CREATE TABLE ingress_origin_slots(node_id TEXT NOT NULL,generation TEXT NOT NULL,migration_id TEXT NOT NULL UNIQUE REFERENCES ingress_origins(migration_id),PRIMARY KEY(node_id,generation))',
                  'ingress_origin_schema':'CREATE TABLE ingress_origin_schema(singleton INTEGER PRIMARY KEY CHECK(singleton=1),version INTEGER NOT NULL CHECK(version=2))'}
        def normalized(sql):return re.sub(r'[\s"`\[\];]','',sql.lower().replace('if not exists',''))
        definitions={name:sql for name,kind,sql in objects}
        if has_fences and (not definitions or set(definitions)=={'ingress_origins'}):raise ValueError('旧格式包含恢复草案封存记录')
        if set(definitions)=={'ingress_origins'} and normalized(definitions['ingress_origins'])==normalized(origins[:-1]+',UNIQUE(node_id,generation))'):
            if recovery or archive or approval_objects:raise ValueError('旧入口格式包含维护恢复对象')
            return
        if set(definitions)!=set(expected):raise ValueError('数据库格式未知或不完整，禁止切换组件')
        marker=normalized(definitions['ingress_origin_schema']);format_version=2 if marker==normalized(expected['ingress_origin_schema']) else 3 if marker==normalized(expected['ingress_origin_schema'].replace('version=2','version=3')) else 4 if marker==normalized(expected['ingress_origin_schema'].replace('version=2','version=4')) else 5 if marker==normalized(expected['ingress_origin_schema'].replace('version=2','version=5')) else 6 if marker==normalized(expected['ingress_origin_schema'].replace('version=2','version=6')) else 7 if marker==normalized(expected['ingress_origin_schema'].replace('version=2','version=7')) else 8 if marker==normalized(expected['ingress_origin_schema'].replace('version=2','version=8')) else 9 if marker==normalized(expected['ingress_origin_schema'].replace('version=2','version=9')) else 10 if marker==normalized(expected['ingress_origin_schema'].replace('version=2','version=10')) else None
        if format_version is None or any(normalized(definitions[name])!=normalized(expected[name]) for name in ('ingress_origins','ingress_origin_slots')) or db.execute('SELECT * FROM ingress_origin_schema').fetchall()!=[(1,format_version)]:raise ValueError('数据库格式未知或不完整，禁止切换组件')
        archive_sql='CREATE TABLE maintenance_completion_archives(id TEXT PRIMARY KEY,actor TEXT NOT NULL,request_key TEXT NOT NULL,parent_task_id TEXT NOT NULL,node_id TEXT NOT NULL,original TEXT NOT NULL,sha256 TEXT NOT NULL,replacement_id TEXT NOT NULL,UNIQUE(actor,request_key))'
        if format_version==10:
            if len(archive)!=1 or archive[0][1]!='table' or normalized(archive[0][2])!=normalized(archive_sql) or db.execute("SELECT 1 FROM sqlite_master WHERE type IN ('trigger','index') AND sql IS NOT NULL AND lower(tbl_name)='maintenance_completion_archives'").fetchone():raise ValueError('原收尾封存结构未知')
        elif archive:raise ValueError('旧格式包含原收尾封存对象')
        if format_version<8 and has_fences:raise ValueError('旧格式包含恢复草案封存记录')
        if format_version not in (7,8,9,10) and approval_objects:raise ValueError('旧格式包含恢复审批账本')
        recovery_marker='CREATE TABLE maintenance_recovery_schema(singleton INTEGER PRIMARY KEY CHECK(singleton=1),version INTEGER NOT NULL CHECK(version=1))'
        recovery_previews='CREATE TABLE maintenance_completion_previews(id TEXT PRIMARY KEY,actor TEXT NOT NULL,parent_task_id TEXT NOT NULL REFERENCES tasks(id),plan TEXT NOT NULL,sha256 TEXT NOT NULL,expires_at REAL NOT NULL)'
        recovery_intents='CREATE TABLE maintenance_completion_intents(id TEXT PRIMARY KEY,actor TEXT NOT NULL,request_key TEXT NOT NULL,preview_id TEXT NOT NULL UNIQUE REFERENCES maintenance_completion_previews(id),parent_task_id TEXT NOT NULL REFERENCES tasks(id),node_id TEXT NOT NULL,payload TEXT NOT NULL,request TEXT NOT NULL,created_at REAL NOT NULL,status TEXT NOT NULL,UNIQUE(actor,request_key),UNIQUE(parent_task_id,node_id))'
        if format_version in (7,8,9,10):
            approval_defs={'mode_recovery_approvals':'CREATE TABLE mode_recovery_approvals(id TEXT PRIMARY KEY,mode_id TEXT NOT NULL,revision INTEGER NOT NULL,payload TEXT NOT NULL,status TEXT NOT NULL,approved_at REAL NOT NULL,FOREIGN KEY(mode_id,revision) REFERENCES mode_revisions(mode_id,revision))','mode_recovery_approval_requests':'CREATE TABLE mode_recovery_approval_requests(actor TEXT NOT NULL,request_key TEXT NOT NULL,operation TEXT NOT NULL,body TEXT NOT NULL,result TEXT NOT NULL,created_at REAL NOT NULL,PRIMARY KEY(actor,request_key))'}
            approval_objects=db.execute("SELECT lower(name),type,sql FROM sqlite_master WHERE lower(name) IN ('mode_recovery_approvals','mode_recovery_approval_requests')").fetchall()
            if len(approval_objects)!=2 or any(name not in approval_defs or kind!='table' or normalized(sql)!=normalized(approval_defs[name]) for name,kind,sql in approval_objects) or db.execute("SELECT 1 FROM sqlite_master WHERE type IN ('trigger','index') AND sql IS NOT NULL AND lower(tbl_name) IN ('mode_recovery_approvals','mode_recovery_approval_requests')").fetchone():raise ValueError('恢复审批账本结构未知或缺失')
        if format_version in (5,6,7,8,9,10):
            if set(recovery_defs)!={'maintenance_recovery_schema','maintenance_completion_previews','maintenance_completion_intents'} or normalized(recovery_defs['maintenance_recovery_schema'])!=normalized(recovery_marker.replace('version=1','version='+('2' if format_version==5 else '3'))) or normalized(recovery_defs['maintenance_completion_previews'])!=normalized(recovery_previews) or normalized(recovery_defs['maintenance_completion_intents'])!=normalized(recovery_intents) or db.execute('SELECT * FROM maintenance_recovery_schema').fetchall()!=[(1,2 if format_version==5 else 3)]:raise ValueError('维护收尾意图格式未知或不完整')
            if db.execute("SELECT 1 FROM maintenance_completion_intents WHERE status NOT IN ('accepted','sending') OR status IS NULL LIMIT 1").fetchone():raise ValueError('维护收尾包含未知意图状态')
            if format_version==5 and db.execute("SELECT 1 FROM maintenance_completion_intents WHERE status!='accepted' LIMIT 1").fetchone():raise ValueError('旧格式包含未知收尾状态')
        elif format_version==4:
            if set(recovery_defs)!={'maintenance_recovery_schema','maintenance_completion_previews'} or normalized(recovery_defs['maintenance_recovery_schema'])!=normalized(recovery_marker) or normalized(recovery_defs['maintenance_completion_previews'])!=normalized(recovery_previews) or db.execute('SELECT * FROM maintenance_recovery_schema').fetchall()!=[(1,1)]:raise ValueError('维护恢复数据库格式未知或不完整')
        elif 'maintenance_recovery_schema' in recovery_defs or 'maintenance_completion_intents' in recovery_defs or 'maintenance_completion_previews' in recovery_defs and (normalized(recovery_defs['maintenance_completion_previews'])!=normalized(recovery_previews) or db.execute('SELECT 1 FROM maintenance_completion_previews LIMIT 1').fetchone()):raise ValueError('旧格式包含未知维护恢复对象或记录')
        if format_version==2:
            tables={row[0] for row in db.execute("SELECT lower(name) FROM sqlite_master WHERE type='table'")}
            if 'ingress_successor_links' in tables and db.execute('SELECT 1 FROM ingress_successor_links LIMIT 1').fetchone() or 'tasks' in tables and db.execute("SELECT 1 FROM tasks WHERE action='migrate_ingress_successor' LIMIT 1").fetchone():raise ValueError('格式2包含继任数据，禁止降级或自动修复')
        groups=set(db.execute('SELECT DISTINCT node_id,generation FROM ingress_origins'))
        slots=db.execute('SELECT s.node_id,s.generation,o.node_id,o.generation FROM ingress_origin_slots s LEFT JOIN ingress_origins o ON o.migration_id=s.migration_id').fetchall()
        if {row[:2] for row in slots}!=groups or any(row[:2]!=row[2:] for row in slots):raise ValueError('数据库格式的当前槽位缺损或关联不符')
        active_sending=format_version in (6,7,8,9,10) and db.execute("SELECT 1 FROM maintenance_completion_intents WHERE status='sending' LIMIT 1").fetchone() is not None
        minimum=(0,68,0) if format_version==10 else (0,65,0) if format_version==9 or active_sending else (0,63,0) if format_version==8 else (0,58,0) if format_version==7 else (0,56,0) if format_version==6 else (0,55,0) if format_version==5 else (0,54,0) if format_version==4 else (0,52,0) if format_version==3 else (0,51,0)
        if not isinstance(version,str) or not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+',version) or tuple(map(int,version.split('.')))<minimum:raise ValueError('数据库已为入口历史格式'+str(format_version)+'，旧组件不兼容；须独立恢复迁移前数据库')


@contextmanager
def replacement_guard(home):
    state=Path(home)/'.local/state/sparkmanager'
    if state.is_symlink():raise ValueError('组件切换状态目录不能为链接')
    state.mkdir(mode=0o700,parents=True,exist_ok=True)
    info=state.stat()
    if info.st_uid!=os.geteuid() or info.st_mode&0o077:raise ValueError('组件切换状态目录必须私有')
    descriptor=os.open(state/'daemon.lock',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    try:
        info=os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_mode&0o077 or info.st_nlink!=1:raise ValueError('组件切换单实例锁身份无效')
        try:fcntl.flock(descriptor,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError as exc:raise ValueError('管理服务仍在运行，拒绝切换组件') from exc
        yield descriptor
    finally:os.close(descriptor)


def verify_started(release, bundle, run):
    request = json.dumps({'version': 1, 'id': 'installation-check', 'method': 'system.capabilities', 'params': {}})
    deadline = time.monotonic() + 8
    while True:
        response = run([sys.executable, '-B', str(release / 'spark_rpc.py')], input=request, capture_output=True, text=True, timeout=10)
        try:
            result = json.loads(response.stdout)
        except ValueError:
            result = {}
        if result.get('ok') is True:
            caps = result.get('result', {})
            if result.get('version') != 1 or result.get('id') != 'installation-check' or caps.get('component_digest') != bundle['digest'] or caps.get('server_version') != bundle['version'] or caps.get('execute_modes') is not False or caps.get('verify_recipe_runtime', False) is not False or caps.get('verify_recipe_model',False) is not False or caps.get('download_models',False) is not False or caps.get('maintenance_transport_enabled',False) is not False or caps.get('ingress_migration',False) is not False:
                raise ValueError('已启动服务的组件身份或保护状态不匹配')
            if caps.get('worker', {}).get('alive') is True:
                return
        if time.monotonic() >= deadline:
            raise RuntimeError('管理服务启动后的 RPC 或工作线程未通过验证')
        time.sleep(.1)


def install_bundle(bundle, home, run=subprocess.run):
    validate_bundle(bundle)
    home = Path(home)
    confirm_control_closed(home)
    confirm_database_compatible(home,bundle['version'])
    base = home / '.local/share/sparkmanager'
    unit = home / '.config/systemd/user/spark-manager.service'
    if base.is_symlink() or unit.is_symlink():
        raise ValueError('组件安装目录或服务文件不能为符号链接')
    if unit.exists():
        if not unit.read_text().startswith(MARKER + '\n'):
            raise ValueError('已有服务不是本应用自有服务，拒绝覆盖')
        status = run(['systemctl', '--user', 'show', 'spark-manager.service', '--property=ActiveState,MainPID'], capture_output=True, text=True, timeout=10)
        values = dict(line.split('=', 1) for line in status.stdout.splitlines() if '=' in line)
        if status.returncode or values.get('ActiveState') not in ('inactive', 'failed') or values.get('MainPID') != '0':
            raise ValueError('管理服务仍在运行或状态未确认，拒绝更换组件')
    with replacement_guard(home) as guard:
        confirm_stopped(home,daemon_locked=True)
        confirm_database_compatible(home,bundle['version'])
        return _install_stopped(bundle,home,run,guard)


def _install_stopped(bundle,home,run,guard):
    base=home/'.local/share/sparkmanager';unit=home/'.config/systemd/user/spark-manager.service'
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    if base.stat().st_uid != os.geteuid() or base.stat().st_mode & 0o077:
        raise ValueError('组件目录必须归当前账号所有且权限为 0700')
    releases = base / 'releases'
    if releases.is_symlink():
        raise ValueError('组件版本目录不能为符号链接')
    releases.mkdir(mode=0o700, exist_ok=True)
    release = releases / (bundle['version'] + '-' + bundle['digest'][:16])
    expected = dict(bundle['files'])
    expected['spark_rpc.py'] = 'from controller.client import main\nmain()\n'
    expected['release.json'] = json.dumps({'version': bundle['version'], 'digest': bundle['digest']}, indent=2)
    if release.exists() or release.is_symlink():
        if release.is_symlink() or any(path.is_symlink() for path in release.rglob('*')):
            raise ValueError('已有组件版本包含符号链接')
        for name, content in expected.items():
            path = release / name
            if not path.is_file() or path.read_text() != content:
                raise ValueError('已有组件版本完整性不符，拒绝重用')
    else:
        release.mkdir(mode=0o700)
        for name, content in expected.items():
            path = release / name
            path.parent.mkdir(mode=0o700, exist_ok=True)
            write_private(path, content)
    current = base / 'current'
    if current.exists() and not current.is_symlink():
        raise ValueError('当前组件入口不是本应用符号链接，拒绝覆盖')
    previous = current.readlink() if current.is_symlink() else None
    if previous is not None and not current.resolve().is_relative_to(releases.resolve()):
        raise ValueError('原组件入口超出本应用版本目录')
    previous_unit = unit.read_text() if unit.exists() else None
    unit.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    unit_content = MARKER + '''
[Unit]
Description=Spark Manager local control service

[Service]
Type=simple
WorkingDirectory=%h/.local/share/sparkmanager/current
ExecStart=/usr/bin/python3 -B -m controller.daemon
UMask=0077
Nice=10
Restart=on-failure
RestartSec=3
TimeoutStopSec=15
NoNewPrivileges=true

[Install]
WantedBy=default.target
'''
    # 只有本应用自身文件参与回退，管理数据库和现有模型配置不覆盖。
    switch_current(base, release.relative_to(base))
    try:
        write_private(unit, unit_content)
        run(['systemd-analyze', '--user', 'verify', str(unit)], check=True, capture_output=True, text=True, timeout=10)
        run(['systemctl', '--user', 'daemon-reload'], check=True, capture_output=True, text=True, timeout=10)
        fcntl.flock(guard,fcntl.LOCK_UN)
        run(['systemctl', '--user', 'enable', '--now', 'spark-manager.service'], check=True, capture_output=True, text=True, timeout=10)
        verify_started(release, bundle, run)
    except Exception as exc:
        fcntl.flock(guard,fcntl.LOCK_UN)
        recovery_errors = []
        try:
            run(['systemctl', '--user', 'stop', 'spark-manager.service'], check=True, capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            recovery_errors.append('未确认新管理服务已停止')
        rollback_state=None
        try:
            if recovery_errors:raise ValueError('新管理服务未确认停止')
            with replacement_guard(home):
                confirm_stopped(home,daemon_locked=True)
                metadata=json.loads((base/previous/'release.json').read_text()) if previous is not None else {}
                if not isinstance(metadata,dict):raise ValueError('原组件版本元数据无效')
                confirm_database_compatible(home,metadata.get('version'))
                rollback_state='原组件入口恢复尚未确认'
                if previous is None:
                    current.unlink(missing_ok=True);rollback_state='已移除本次组件入口'
                else:
                    switch_current(base,previous);rollback_state='已切回原组件入口'
                if previous_unit is None:
                    try:run(['systemctl','--user','disable','spark-manager.service'],check=True,capture_output=True,text=True,timeout=10)
                    except (OSError,subprocess.SubprocessError):recovery_errors.append('未确认新服务自启动已禁用')
                    unit.unlink(missing_ok=True)
                else:write_private(unit,previous_unit)
                try:run(['systemctl','--user','daemon-reload'],check=True,capture_output=True,text=True,timeout=10)
                except (OSError,subprocess.SubprocessError):recovery_errors.append('恢复后的用户服务配置未确认重载')
        except (OSError,ValueError,sqlite3.Error) as compatibility_error:
            try:
                run(['systemctl','--user','disable','spark-manager.service'],check=True,capture_output=True,text=True,timeout=10)
            except (OSError,subprocess.SubprocessError):recovery_errors.append('未确认新服务自启动已禁用')
            if rollback_state is not None:raise RuntimeError('安装未完成；回退未完整完成；'+rollback_state+'，服务文件恢复未确认；数据库保持原样；'+str(compatibility_error)+'；'+'；'.join(recovery_errors)) from exc
            raise RuntimeError('安装未完成；保留新组件入口、服务文件与数据库，未切回旧组件；'+str(compatibility_error)+'；'+'；'.join(recovery_errors)) from exc
        raise RuntimeError('安装未完成，已恢复原组件入口与服务文件；' + '；'.join(recovery_errors)) from exc
    return {'version': bundle['version'], 'digest': bundle['digest'], 'production_execution': False}


def main():
    raw = sys.stdin.buffer.read(4 * 1024 * 1024 + 1)
    if len(raw) > 4 * 1024 * 1024:
        raise ValueError('组件包超限')
    bundle = json.loads(raw); validate_bundle(bundle)
    with installation_lock(Path.home()):
        result = install_bundle(bundle, Path.home())
    print(json.dumps(result))


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(json.dumps({'error': str(exc)}), file=sys.stderr)
        sys.exit(1)
