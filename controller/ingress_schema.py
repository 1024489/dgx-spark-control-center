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


def normalized(sql):
    return re.sub(r'[\s"`\[\];]','',sql.lower().replace('IF NOT EXISTS'.lower(),''))


def version(db):
    expected={'ingress_origins':ORIGINS,'ingress_origin_slots':SLOTS,'ingress_origin_schema':MARKER}
    objects=db.execute("SELECT name,type,sql FROM sqlite_master WHERE name IN ('ingress_origins','ingress_origins_next','ingress_origin_slots','ingress_origin_schema')").fetchall()
    if any(row[1]!='table' for row in objects):raise ValueError('入口数据库保留名称被未知对象占用')
    definitions={row[0]:row[2] for row in objects}
    if not definitions:
        if db.execute("SELECT 1 FROM sqlite_master WHERE substr(lower(name),1,8)='ingress_'").fetchone():raise ValueError('入口历史子对象仍在而主记录缺损，禁止初始化空库')
        return 0
    if 'ingress_origins_next' in definitions:raise ValueError('入口升级存在未知临时表，保持原现场')
    if db.execute("SELECT 1 FROM sqlite_master WHERE type IN ('trigger','index') AND sql IS NOT NULL AND tbl_name IN ('ingress_origins','ingress_origin_slots','ingress_origin_schema')").fetchone():raise ValueError('入口表结构存在未知索引或触发器')
    if set(definitions)=={'ingress_origins'} and normalized(definitions['ingress_origins'])==normalized(LEGACY):return 1
    if set(definitions)!=set(expected):raise ValueError('入口数据库结构未知，禁止自动修复或降级')
    marker=normalized(definitions['ingress_origin_schema']);format_version=2 if marker==normalized(MARKER) else 3 if marker==normalized(SUCCESSOR_MARKER) else None
    if format_version is None or any(normalized(definitions[name])!=normalized(expected[name]) for name in ('ingress_origins','ingress_origin_slots')):raise ValueError('入口数据库结构未知，禁止自动修复或降级')
    if [tuple(row) for row in db.execute('SELECT * FROM ingress_origin_schema')]!=[(1,format_version)]:raise ValueError('入口数据库格式标记不符')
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
    elif current!=3:raise ValueError('继任任务需要已完成的入口格式升级')


def private_database(path):
    info=path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_nlink!=1 or info.st_mode&0o077:raise ValueError('入口升级数据库必须为当前账号私有普通文件')


def preflight(path):
    path=Path(path)
    if not path.exists() and not path.is_symlink():return
    private_database(path)
    with closing(sqlite3.connect(path.absolute().as_uri()+'?mode=ro',uri=True)) as db:
        db.execute('BEGIN')
        if version(db)==1:raise ValueError('旧入口数据库需在服务单实例锁下离线升级')


def initialize(db):
    current=version(db)
    if current==1:raise ValueError('旧入口数据库需在服务单实例锁下离线升级')
    if current==0:
        for sql in (ORIGINS,SLOTS,MARKER):db.execute(sql)
        db.execute('INSERT INTO ingress_origin_schema VALUES (1,2)')


def upgrade_locked(root,lock):
    root=Path(root)
    if (root/'RESTORE_OFFLINE.json').exists() or (root/'RESTORE_OFFLINE.json').is_symlink():raise ValueError('离线恢复目录禁止升级及启动协调服务')
    info=os.fstat(lock.fileno());named=(root/'daemon.lock').lstat()
    if not stat.S_ISREG(info.st_mode) or (info.st_dev,info.st_ino)!=(named.st_dev,named.st_ino) or info.st_uid!=os.geteuid() or info.st_nlink!=1 or info.st_mode&0o077:raise ValueError('入口升级单实例锁身份无效')
    try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BlockingIOError as exc:raise ValueError('入口升级未取得单实例锁') from exc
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
            elif current in (2,3):table_summary(db)
            db.commit()
        except BaseException:
            if db.in_transaction:db.rollback()
            raise
        finally:db.execute('PRAGMA foreign_keys=ON')
