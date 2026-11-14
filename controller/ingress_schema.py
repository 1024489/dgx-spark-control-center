"""入口历史格式升级；仅服务持有单实例锁时重建旧唯一表。"""
import fcntl
import os
import re
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

from .backups import table_summary

ORIGINS='''CREATE TABLE ingress_origins(migration_id TEXT PRIMARY KEY,node_id TEXT NOT NULL,generation TEXT NOT NULL,
 spec TEXT NOT NULL,last_revision INTEGER NOT NULL,node_plan_sha256 TEXT)'''
LEGACY=ORIGINS[:-1]+',UNIQUE(node_id,generation))'
SLOTS='''CREATE TABLE ingress_origin_slots(node_id TEXT NOT NULL,generation TEXT NOT NULL,
 migration_id TEXT NOT NULL UNIQUE REFERENCES ingress_origins(migration_id),PRIMARY KEY(node_id,generation))'''
MARKER='''CREATE TABLE ingress_origin_schema(singleton INTEGER PRIMARY KEY CHECK(singleton=1),version INTEGER NOT NULL CHECK(version=2))'''
SUCCESSOR_MARKER=MARKER.replace('version=2','version=3')
MAINTENANCE_MARKER=MARKER.replace('version=2','version=4')
COMPLETION_MARKER=MARKER.replace('version=2','version=5')
SENDING_MARKER=MARKER.replace('version=2','version=6')
APPROVAL_MARKER=MARKER.replace('version=2','version=7')
RECOVERY_FENCE_MARKER=MARKER.replace('version=2','version=8')
PARENT_FENCE_MARKER=MARKER.replace('version=2','version=9')
COMPLETION_ARCHIVE_MARKER=MARKER.replace('version=2','version=10')
RECOVERY_MARKER='''CREATE TABLE maintenance_recovery_schema(singleton INTEGER PRIMARY KEY CHECK(singleton=1),version INTEGER NOT NULL CHECK(version=1))'''
RECOVERY_INTENT_MARKER=RECOVERY_MARKER.replace('version=1','version=2')
RECOVERY_SENDING_MARKER=RECOVERY_MARKER.replace('version=1','version=3')
COMPLETION_PREVIEWS='''CREATE TABLE maintenance_completion_previews(
id TEXT PRIMARY KEY,actor TEXT NOT NULL,parent_task_id TEXT NOT NULL REFERENCES tasks(id),
plan TEXT NOT NULL,sha256 TEXT NOT NULL,expires_at REAL NOT NULL)'''
COMPLETION_INTENTS='''CREATE TABLE maintenance_completion_intents(
id TEXT PRIMARY KEY,actor TEXT NOT NULL,request_key TEXT NOT NULL,preview_id TEXT NOT NULL UNIQUE REFERENCES maintenance_completion_previews(id),
parent_task_id TEXT NOT NULL REFERENCES tasks(id),node_id TEXT NOT NULL,payload TEXT NOT NULL,request TEXT NOT NULL,
created_at REAL NOT NULL,status TEXT NOT NULL,UNIQUE(actor,request_key),UNIQUE(parent_task_id,node_id))'''
COMPLETION_ARCHIVE='''CREATE TABLE maintenance_completion_archives(
id TEXT PRIMARY KEY,actor TEXT NOT NULL,request_key TEXT NOT NULL,parent_task_id TEXT NOT NULL,node_id TEXT NOT NULL,
original TEXT NOT NULL,sha256 TEXT NOT NULL,replacement_id TEXT NOT NULL,UNIQUE(actor,request_key))'''


def has_completion_archive(db):
    row=db.execute("SELECT type FROM sqlite_master WHERE lower(name)='maintenance_completion_archives'").fetchone()
    if row is not None and row[0]!='table':raise ValueError('原收尾封存名称被未知对象占用')
    if row is None:
        marker=db.execute("SELECT type,sql FROM sqlite_master WHERE lower(name)='ingress_origin_schema'").fetchone()
        if marker is not None and (marker[0]!='table' or normalized(marker[1])==normalized(COMPLETION_ARCHIVE_MARKER) or db.execute('SELECT 1 FROM ingress_origin_schema WHERE version=10').fetchone()):raise ValueError('原收尾封存表缺失')
    return row is not None


def normalized(sql):
    return re.sub(r'[\s"`\[\];]','',sql.lower().replace('IF NOT EXISTS'.lower(),''))


def version(db):
    checkpoint=db.execute("SELECT type FROM sqlite_master WHERE lower(name)='task_checkpoints'").fetchone()
    if checkpoint is not None and checkpoint[0]!='table':raise ValueError('任务检查点名称被未知对象占用')
    has_fences=checkpoint is not None and db.execute("SELECT 1 FROM task_checkpoints WHERE substr(name,1,33)='maintenance-recovery-draft:fence:' LIMIT 1").fetchone() is not None
    expected={'ingress_origins':ORIGINS,'ingress_origin_slots':SLOTS,'ingress_origin_schema':MARKER}
    objects=db.execute("SELECT lower(name),type,sql FROM sqlite_master WHERE lower(name) IN ('ingress_origins','ingress_origins_next','ingress_origin_slots','ingress_origin_schema')").fetchall()
    recovery=db.execute("SELECT lower(name),type,sql FROM sqlite_master WHERE lower(name) IN ('maintenance_recovery_schema','maintenance_completion_previews','maintenance_completion_intents')").fetchall()
    archive=db.execute("SELECT lower(name),type,sql FROM sqlite_master WHERE lower(name)='maintenance_completion_archives'").fetchall()
    approval_objects=db.execute("SELECT lower(name),type,sql FROM sqlite_master WHERE lower(name) IN ('mode_recovery_approvals','mode_recovery_approval_requests')").fetchall()
    if any(row[1]!='table' for row in recovery):raise ValueError('维护恢复数据库名称被未知对象占用')
    recovery_defs={row[0]:row[2] for row in recovery}
    if any(row[1]!='table' for row in objects):raise ValueError('入口数据库保留名称被未知对象占用')
    definitions={row[0]:row[2] for row in objects}
    if not definitions:
        if has_fences:raise ValueError('旧格式包含恢复草案封存记录')
        if recovery or archive or approval_objects or db.execute("SELECT 1 FROM sqlite_master WHERE substr(lower(name),1,8)='ingress_'").fetchone():raise ValueError('入口或维护恢复子对象仍在而主记录缺损，禁止初始化空库')
        return 0
    if 'ingress_origins_next' in definitions:raise ValueError('入口升级存在未知临时表，保持原现场')
    if db.execute("SELECT 1 FROM sqlite_master WHERE type IN ('trigger','index') AND sql IS NOT NULL AND lower(tbl_name) IN ('ingress_origins','ingress_origin_slots','ingress_origin_schema','maintenance_recovery_schema','maintenance_completion_previews','maintenance_completion_intents')").fetchone():raise ValueError('入口或维护恢复表存在未知索引或触发器')
    if set(definitions)=={'ingress_origins'} and normalized(definitions['ingress_origins'])==normalized(LEGACY):
        if has_fences:raise ValueError('旧格式包含恢复草案封存记录')
        if recovery or archive or approval_objects:raise ValueError('旧入口格式包含维护恢复对象')
        return 1
    if set(definitions)!=set(expected):raise ValueError('入口数据库结构未知，禁止自动修复或降级')
    marker=normalized(definitions['ingress_origin_schema']);format_version=2 if marker==normalized(MARKER) else 3 if marker==normalized(SUCCESSOR_MARKER) else 4 if marker==normalized(MAINTENANCE_MARKER) else 5 if marker==normalized(COMPLETION_MARKER) else 6 if marker==normalized(SENDING_MARKER) else 7 if marker==normalized(APPROVAL_MARKER) else 8 if marker==normalized(RECOVERY_FENCE_MARKER) else 9 if marker==normalized(PARENT_FENCE_MARKER) else 10 if marker==normalized(COMPLETION_ARCHIVE_MARKER) else None
    if format_version is None or any(normalized(definitions[name])!=normalized(expected[name]) for name in ('ingress_origins','ingress_origin_slots')):raise ValueError('入口数据库结构未知，禁止自动修复或降级')
    if format_version==10:
        if len(archive)!=1 or archive[0][1]!='table' or normalized(archive[0][2])!=normalized(COMPLETION_ARCHIVE) or db.execute("SELECT 1 FROM sqlite_master WHERE type IN ('trigger','index') AND sql IS NOT NULL AND lower(tbl_name)='maintenance_completion_archives'").fetchone():raise ValueError('原收尾封存结构未知')
    elif archive:raise ValueError('旧格式包含原收尾封存对象')
    if format_version<8 and has_fences:raise ValueError('旧格式包含恢复草案封存记录')
    if [tuple(row) for row in db.execute('SELECT * FROM ingress_origin_schema')]!=[(1,format_version)]:raise ValueError('入口数据库格式标记不符')
    if format_version not in (7,8,9,10) and approval_objects:raise ValueError('旧格式包含恢复审批账本')
    effective=format_version
    if format_version in (7,8,9,10):
        from core.modes import ModeRecoveryApprovals
        if not ModeRecoveryApprovals.schema(db):raise ValueError('恢复审批账本缺失')
        effective=6
    if effective in (5,6):
        if set(recovery_defs)!={'maintenance_recovery_schema','maintenance_completion_previews','maintenance_completion_intents'} or normalized(recovery_defs['maintenance_recovery_schema'])!=normalized(RECOVERY_INTENT_MARKER if effective==5 else RECOVERY_SENDING_MARKER) or normalized(recovery_defs['maintenance_completion_previews'])!=normalized(COMPLETION_PREVIEWS) or normalized(recovery_defs['maintenance_completion_intents'])!=normalized(COMPLETION_INTENTS) or [tuple(row) for row in db.execute('SELECT * FROM maintenance_recovery_schema')]!=[(1,2 if effective==5 else 3)]:raise ValueError('维护收尾意图格式未知或不完整')
        if db.execute("SELECT 1 FROM maintenance_completion_intents WHERE status NOT IN ('accepted','sending') OR status IS NULL LIMIT 1").fetchone():raise ValueError('维护收尾包含未知意图状态')
        if effective==5 and db.execute("SELECT 1 FROM maintenance_completion_intents WHERE status!='accepted' LIMIT 1").fetchone():raise ValueError('旧格式包含未知收尾状态')
    elif effective==4:
        if set(recovery_defs)!={'maintenance_recovery_schema','maintenance_completion_previews'} or normalized(recovery_defs['maintenance_recovery_schema'])!=normalized(RECOVERY_MARKER) or normalized(recovery_defs['maintenance_completion_previews'])!=normalized(COMPLETION_PREVIEWS) or [tuple(row) for row in db.execute('SELECT * FROM maintenance_recovery_schema')]!=[(1,1)]:raise ValueError('维护恢复数据库格式未知或不完整')
    elif 'maintenance_recovery_schema' in recovery_defs or 'maintenance_completion_intents' in recovery_defs or 'maintenance_completion_previews' in recovery_defs and (normalized(recovery_defs['maintenance_completion_previews'])!=normalized(COMPLETION_PREVIEWS) or db.execute('SELECT 1 FROM maintenance_completion_previews LIMIT 1').fetchone()):raise ValueError('旧格式包含未知维护恢复对象或记录')
    if format_version==2:
        tables={row[0] for row in db.execute("SELECT lower(name) FROM sqlite_master WHERE type='table'")}
        if 'ingress_successor_links' in tables and db.execute('SELECT 1 FROM ingress_successor_links LIMIT 1').fetchone() or 'tasks' in tables and db.execute("SELECT 1 FROM tasks WHERE action='migrate_ingress_successor' LIMIT 1").fetchone():raise ValueError('格式2包含继任数据，禁止降级或自动修复')
    groups={tuple(row) for row in db.execute('SELECT DISTINCT node_id,generation FROM ingress_origins')}
    slots=[tuple(row) for row in db.execute('SELECT s.node_id,s.generation,s.migration_id,o.node_id,o.generation FROM ingress_origin_slots s LEFT JOIN ingress_origins o ON o.migration_id=s.migration_id')]
    if {row[:2] for row in slots}!=groups or any(row[:2]!=row[3:] for row in slots):raise ValueError('入口当前槽位缺损或关联范围不符，禁止猜测恢复')
    return format_version


def require_successor_format(db):
    current=version(db)
    if current==2:
        db.execute('DROP TABLE ingress_origin_schema')
        db.execute(SUCCESSOR_MARKER)
        db.execute('INSERT INTO ingress_origin_schema VALUES (1,3)')
    elif current not in (3,4,5,6,7,8,9,10):raise ValueError('继任任务需要已完成的入口格式升级')


def require_maintenance_format(db):
    current=version(db)
    if current==0:initialize(db);current=2
    if current in (2,3):
        existing=db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='maintenance_completion_previews'").fetchone()
        if existing is not None:
            if normalized(existing[0])!=normalized(COMPLETION_PREVIEWS) or db.execute('SELECT 1 FROM maintenance_completion_previews LIMIT 1').fetchone():raise ValueError('旧维护候选表无法安全升级')
        else:db.execute(COMPLETION_PREVIEWS)
        db.execute(RECOVERY_MARKER);db.execute('INSERT INTO maintenance_recovery_schema VALUES (1,1)')
        db.execute('DROP TABLE ingress_origin_schema');db.execute(MAINTENANCE_MARKER);db.execute('INSERT INTO ingress_origin_schema VALUES (1,4)')
    elif current not in (4,5,6,7,8,9,10):raise ValueError('维护恢复需要已完成的数据库升级')
    if version(db) not in (4,5,6,7,8,9,10):raise ValueError('维护恢复数据库格式校验失败')


def require_completion_intent_format(db):
    current=version(db)
    if current==4:
        db.execute(COMPLETION_INTENTS)
        db.execute('DROP TABLE maintenance_recovery_schema');db.execute(RECOVERY_INTENT_MARKER);db.execute('INSERT INTO maintenance_recovery_schema VALUES (1,2)')
        db.execute('DROP TABLE ingress_origin_schema');db.execute(COMPLETION_MARKER);db.execute('INSERT INTO ingress_origin_schema VALUES (1,5)')
    elif current not in (5,6,7,8,9,10):raise ValueError('原收尾候选格式未就绪')
    if version(db) not in (5,6,7,8,9,10):raise ValueError('维护收尾意图格式校验失败')


def require_completion_sending_format(db):
    current=version(db)
    if current==5:
        db.execute('DROP TABLE maintenance_recovery_schema');db.execute(RECOVERY_SENDING_MARKER);db.execute('INSERT INTO maintenance_recovery_schema VALUES (1,3)')
        db.execute('DROP TABLE ingress_origin_schema');db.execute(SENDING_MARKER);db.execute('INSERT INTO ingress_origin_schema VALUES (1,6)')
    elif current not in (6,7,8,9,10):raise ValueError('原收尾意图格式未就绪')
    if version(db) not in (6,7,8,9,10):raise ValueError('维护收尾发送格式校验失败')


def require_approval_format(db):
    """在单一事务内建立审批账本和旧组件无法接管的格式标记。"""
    from core.modes import ModeRecoveryApprovals
    current=version(db)
    if current==0:initialize(db);current=2
    if current in (2,3,4,5,6):
        require_maintenance_format(db);require_completion_intent_format(db);require_completion_sending_format(db)
        ModeRecoveryApprovals.schema(db,create=True)
        db.execute('DROP TABLE ingress_origin_schema');db.execute(APPROVAL_MARKER);db.execute('INSERT INTO ingress_origin_schema VALUES (1,7)')
    elif current not in (7,8,9,10):raise ValueError('恢复审批数据库格式未就绪')
    if version(db) not in (7,8,9,10):raise ValueError('恢复审批格式校验失败')


def require_recovery_fence_format(db):
    require_approval_format(db)
    if version(db)==7:
        db.execute('DROP TABLE ingress_origin_schema');db.execute(RECOVERY_FENCE_MARKER);db.execute('INSERT INTO ingress_origin_schema VALUES (1,8)')
    if version(db) not in (8,9,10):raise ValueError('恢复草案封存格式校验失败')


def require_completion_parent_fence_format(db):
    """在收尾领取事务中使旧组件不能忽略父任务保护。"""
    require_recovery_fence_format(db)
    if version(db)==8:
        db.execute('DROP TABLE ingress_origin_schema');db.execute(PARENT_FENCE_MARKER);db.execute('INSERT INTO ingress_origin_schema VALUES (1,9)')
    if version(db) not in (9,10):raise ValueError('收尾父任务保护格式校验失败')


def require_completion_archive_format(db):
    """封存前升级格式，禁止旧组件忽略原请求历史。"""
    require_completion_parent_fence_format(db)
    if version(db)==9:
        db.execute(COMPLETION_ARCHIVE)
        db.execute('DROP TABLE ingress_origin_schema');db.execute(COMPLETION_ARCHIVE_MARKER);db.execute('INSERT INTO ingress_origin_schema VALUES (1,10)')
    if version(db)!=10:raise ValueError('原收尾封存格式校验失败')


def private_database(path):
    info=path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_nlink!=1 or info.st_mode&0o077:raise ValueError('入口升级数据库必须为当前账号私有普通文件')


def preflight(path):
    path=Path(path)
    if not path.exists() and not path.is_symlink():return
    private_database(path)
    with closing(sqlite3.connect(path.absolute().as_uri()+'?mode=ro',uri=True)) as db:
        db.execute('BEGIN')
        current=version(db)
        if current==1:raise ValueError('旧入口数据库需在服务单实例锁下离线升级')
        if current in (6,7,8) and db.execute("SELECT 1 FROM maintenance_completion_intents WHERE status='sending' LIMIT 1").fetchone():raise ValueError('原收尾发送记录须在服务单实例锁下升级')


def initialize(db):
    current=version(db)
    if current==1:raise ValueError('旧入口数据库需在服务单实例锁下离线升级')
    if current==0:
        for sql in (ORIGINS,SLOTS,MARKER):db.execute(sql)
        db.execute('INSERT INTO ingress_origin_schema VALUES (1,2)')


def require_daemon_lock(root,lock):
    root=Path(root)
    try:info=os.fstat(lock.fileno());named=(root/'daemon.lock').lstat()
    except (AttributeError,OSError,ValueError) as exc:raise ValueError('入口升级需要原服务单实例锁') from exc
    if not stat.S_ISREG(info.st_mode) or (info.st_dev,info.st_ino)!=(named.st_dev,named.st_ino) or info.st_uid!=os.geteuid() or info.st_nlink!=1 or info.st_mode&0o077:raise ValueError('入口升级单实例锁身份无效')
    try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BlockingIOError as exc:raise ValueError('入口升级未取得单实例锁') from exc


def upgrade_locked(root,lock):
    root=Path(root)
    if (root/'RESTORE_OFFLINE.json').exists() or (root/'RESTORE_OFFLINE.json').is_symlink():raise ValueError('离线恢复目录禁止升级及启动协调服务')
    require_daemon_lock(root,lock)
    path=root/'control.sqlite'
    if not path.exists() and not path.is_symlink():return
    private_database(path)
    with closing(sqlite3.connect(path,isolation_level=None,timeout=5)) as db:
        db.execute('PRAGMA foreign_keys=OFF')
        try:
            db.execute('BEGIN EXCLUSIVE')
            current=version(db)
            if current==1:
                before=table_summary(db)
                db.execute(ORIGINS.replace('ingress_origins','ingress_origins_next',1))
                db.execute('INSERT INTO ingress_origins_next SELECT migration_id,node_id,generation,spec,last_revision,node_plan_sha256 FROM ingress_origins')
                db.execute('DROP TABLE ingress_origins')
                db.execute('ALTER TABLE ingress_origins_next RENAME TO ingress_origins')
                db.execute(SLOTS);db.execute(MARKER)
                db.execute('INSERT INTO ingress_origin_slots SELECT node_id,generation,migration_id FROM ingress_origins')
                db.execute('INSERT INTO ingress_origin_schema VALUES (1,2)')
                after=table_summary(db)
                if {name:after.get(name) for name in before}!=before or version(db)!=2:raise ValueError('入口升级未保持原行及历史引用')
            elif current in (2,3,4,5,6,7,8,9):
                before=table_summary(db)
                if current in (6,7,8) and db.execute("SELECT 1 FROM maintenance_completion_intents WHERE status='sending' LIMIT 1").fetchone():
                    require_completion_parent_fence_format(db)
                    after=table_summary(db)
                    if any(after.get(name)!=summary for name,summary in before.items() if name.lower()!='ingress_origin_schema') or version(db)!=9:raise ValueError('收尾父任务升级未保持原数据')
            db.commit()
        except BaseException:
            if db.in_transaction:db.rollback()
            raise
        finally:db.execute('PRAGMA foreign_keys=ON')
