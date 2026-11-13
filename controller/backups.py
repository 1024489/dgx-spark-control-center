"""私有管理状态备份；恢复只生成禁止执行的离线核验目录。"""
import hashlib
import fcntl
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
import time
import zipfile
from contextlib import closing, contextmanager

from core.database import canonical

MAX_DATABASE = 1024*1024*1024
MAX_CONFIG = 2*1024*1024
CONFIGURATION = {'configuration/fleet.json':'fleet.json', 'configuration/control.json':'control.json',
                 'configuration/known_hosts':'ssh/known_hosts'}


def private_directory(path):
    info=path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid!=os.geteuid() or info.st_mode&0o077:
        raise ValueError('备份目录必须私有且归当前用户所有')


def private_read(path, maximum):
    if path.is_symlink(): raise ValueError('备份文件不能为符号链接')
    descriptor=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    try:
        before=os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_uid!=os.geteuid() or before.st_nlink!=1 or before.st_mode&0o077 or before.st_size>maximum:
            raise ValueError('备份文件身份、权限或大小无效')
        data=bytearray()
        while len(data)<=maximum:
            chunk=os.read(descriptor,min(65536,maximum+1-len(data)))
            if not chunk:break
            data.extend(chunk)
        after=os.fstat(descriptor)
        identity=lambda s:(s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns)
        if len(data)>maximum or identity(before)!=identity(after) or identity(after)!=identity(path.lstat()): raise ValueError('读取期间备份文件发生变化')
        return bytes(data),identity(after)
    finally:os.close(descriptor)


def write_new(path,data):
    fd=os.open(path,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,'wb') as stream:stream.write(data);stream.flush();os.fsync(stream.fileno())


def sync_directory(path):
    fd=os.open(path,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:os.fsync(fd)
    finally:os.close(fd)


def sync_file(path):
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW)
    try:
        info=os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or info.st_uid!=os.geteuid():raise ValueError('备份文件身份无效')
        os.fsync(fd)
    finally:os.close(fd)


@contextmanager
def publication_lock(directory,shared=False):
    fd=os.open(directory/'.publication.lock',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    try:
        info=os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or info.st_uid!=os.geteuid() or info.st_mode&0o077:raise ValueError('备份发布锁身份无效')
        fcntl.flock(fd,fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
        yield
    finally:os.close(fd)


def table_summary(db):
    if db.execute('PRAGMA integrity_check').fetchone()[0]!='ok' or db.execute('PRAGMA foreign_key_check').fetchall(): raise ValueError('备份数据库完整性或外键未通过')
    result={}
    for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"):
        quoted='"'+name.replace('"','""')+'"'
        rows=[]
        for row in db.execute('SELECT * FROM '+quoted):
            values=[{'blob_hex':value.hex()} if isinstance(value,bytes) else value for value in row]
            rows.append(hashlib.sha256(canonical(values).encode()).hexdigest())
        result[name]={'rows':len(rows),'sha256':hashlib.sha256(canonical(sorted(rows)).encode()).hexdigest()}
    return result


class ManagementBackup:
    def __init__(self,root,source_component=None):
        original=Path(root)
        if original.is_symlink():raise ValueError('备份根目录不能为链接')
        self.root=original.resolve(strict=True);private_directory(self.root)
        self.source_component=self.component(source_component)

    @staticmethod
    def component(value):
        if value is None:return None
        if (not isinstance(value,dict) or set(value)!={'version','digest'} or not isinstance(value['version'],str)
                or re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+',value['version']) is None
                or (value['digest'] is not None and (not isinstance(value['digest'],str) or re.fullmatch(r'[0-9a-f]{64}',value['digest']) is None))):raise ValueError('源组件版本或摘要无效')
        return dict(value)

    @staticmethod
    def identifier(value):
        if not isinstance(value,str) or re.fullmatch(r'[0-9a-f]{32}',value) is None:raise ValueError('备份编号无效')
        return value

    def directory(self):
        private_directory(self.root);directory=self.root/'backups'
        if directory.is_symlink():raise ValueError('备份目录不能为链接')
        directory.mkdir(mode=0o700,exist_ok=True);private_directory(directory);sync_directory(self.root);return directory

    def configuration(self):
        result={}
        for name,relative in CONFIGURATION.items():
            path=self.root/relative
            if path.is_symlink():raise ValueError('配置文件不能为链接')
            if path.exists():
                if relative.startswith('ssh/'):
                    private_directory(self.root/'ssh')
                result[name]=private_read(path,MAX_CONFIG)
        return result

    def create(self,backup_id):
        backup_id=self.identifier(backup_id);directory=self.directory();destination=directory/(backup_id+'.sparkbackup')
        if destination.exists() or destination.is_symlink():
            receipt=self.inspect(backup_id);sync_file(destination);sync_directory(directory);return receipt
        configuration=self.configuration();source=self.root/'control.sqlite'
        if source.is_symlink():raise ValueError('数据库不能为链接')
        info=source.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or info.st_uid!=os.geteuid() or info.st_mode&0o077 or info.st_size>MAX_DATABASE:raise ValueError('数据库文件身份、权限或大小无效')
        with tempfile.TemporaryDirectory(prefix='.backup-',dir=directory) as temporary:
            stage=Path(temporary);snapshot=stage/'control.sqlite';write_new(snapshot,b'')
            started=time.monotonic()
            page_size=0
            def progress(status,remaining,total):
                if time.monotonic()-started>30:raise TimeoutError('数据库备份超过时间预算')
                if total*page_size>MAX_DATABASE or snapshot.stat().st_size>MAX_DATABASE:raise ValueError('备份数据库超过大小限制')
            with closing(sqlite3.connect(source.as_uri()+'?mode=rw',uri=True,timeout=5)) as db, closing(sqlite3.connect(snapshot)) as target:
                # 允许SQLite建立WAL侧文件，SQL层仍禁止写入；不能用immutable忽略活动WAL。
                db.execute('PRAGMA query_only=ON');db.execute('BEGIN');db.execute('SELECT COUNT(*) FROM sqlite_master').fetchone()
                page_size=db.execute('PRAGMA page_size').fetchone()[0]
                if db.execute('PRAGMA page_count').fetchone()[0]*page_size>MAX_DATABASE:raise ValueError('备份数据库超过大小限制')
                db.backup(target,pages=256,progress=progress,sleep=.05)
                if snapshot.stat().st_size>MAX_DATABASE:raise ValueError('备份数据库超过大小限制')
                target.execute('PRAGMA journal_mode=DELETE');target.commit();summary=table_summary(target)
            after=source.lstat()
            if (info.st_dev,info.st_ino)!=(after.st_dev,after.st_ino) or stat.S_ISLNK(after.st_mode):raise ValueError('备份期间数据库身份变化')
            if self.configuration()!=configuration:raise ValueError('备份期间外部配置发生变化')
            files={'control.sqlite':snapshot.read_bytes(),**{name:item[0] for name,item in configuration.items()}}
            if len(files['control.sqlite'])>MAX_DATABASE:raise ValueError('备份数据库超过大小限制')
            manifest={'format_version':1,'backup_id':backup_id,'created_at':time.time(),'backup_component_version':'0.25.0','source_component':self.source_component,'credentials_included':False,
                      'files':{name:{'bytes':len(data),'sha256':hashlib.sha256(data).hexdigest()} for name,data in files.items()},'tables':summary}
            package=stage/'archive';write_new(package,b'')
            with zipfile.ZipFile(package,'w',compression=zipfile.ZIP_STORED) as archive:
                archive.writestr('manifest.json',canonical(manifest).encode())
                for name,data in files.items():archive.writestr(name,data)
            with package.open('rb') as stream:os.fsync(stream.fileno())
            # 固定发布锁内重核已有对象，再单步改名；中断不留下双硬链接归档。
            with publication_lock(directory):
                if destination.exists() or destination.is_symlink():
                    receipt=self.inspect(backup_id);sync_file(destination);sync_directory(directory);return receipt
                os.rename(package,destination);sync_directory(directory)
        return self.inspect(backup_id)

    def inspect(self,backup_id,expected_sha256=None):
        backup_id=self.identifier(backup_id)
        if expected_sha256 is not None and (not isinstance(expected_sha256,str) or re.fullmatch(r'[0-9a-f]{64}',expected_sha256) is None):raise ValueError('备份摘要无效')
        package=self.directory()/(backup_id+'.sparkbackup');data,_=private_read(package,MAX_DATABASE+8*MAX_CONFIG)
        digest=hashlib.sha256(data).hexdigest()
        if expected_sha256 is not None and digest!=expected_sha256:raise ValueError('备份文件摘要不符')
        import io
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names=archive.namelist();infos=archive.infolist()
            allowed={'manifest.json','control.sqlite',*CONFIGURATION}
            if len(names)!=len(set(names)) or not {'manifest.json','control.sqlite'}<=set(names) or not set(names)<=allowed:
                raise ValueError('备份成员不完整、重复或包含未知路径')
            if any(i.compress_type!=zipfile.ZIP_STORED or i.flag_bits&1 or i.file_size>(MAX_DATABASE if i.filename=='control.sqlite' else MAX_CONFIG) for i in infos):raise ValueError('备份成员大小或编码不支持')
            manifest=json.loads(archive.read('manifest.json'))
            if not isinstance(manifest,dict) or set(manifest)!={'format_version','backup_id','created_at','backup_component_version','source_component','credentials_included','files','tables'} or manifest['format_version']!=1 or manifest['backup_id']!=backup_id or manifest['credentials_included'] is not False:
                raise ValueError('备份清单版本或身份不符')
            self.component(manifest['source_component'])
            if type(manifest['created_at']) not in (int,float) or not math.isfinite(manifest['created_at']) or manifest['created_at']<0 or not isinstance(manifest['files'],dict) or set(manifest['files'])!=set(names)-{'manifest.json'}:raise ValueError('备份清单字段无效')
            for name in manifest['files']:
                content=archive.read(name)
                if manifest['files'][name]!={'bytes':len(content),'sha256':hashlib.sha256(content).hexdigest()}:raise ValueError('备份成员摘要不符')
        return {'backup_id':backup_id,'sha256':digest,'bytes':len(data),'credentials_included':False,'contains_private_configuration':True,'manifest':manifest}

    def confirm_existing(self,backup_id,expected_sha256):
        receipt=self.inspect(backup_id,expected_sha256)
        directory=self.directory();sync_file(directory/(backup_id+'.sparkbackup'));sync_directory(directory)
        return receipt

    def restore(self,backup_id,expected_sha256,target):
        target=Path(target)
        if not target.is_absolute():raise ValueError('恢复目标必须为绝对路径')
        receipt=self.inspect(backup_id,expected_sha256)
        private_directory(target.parent)
        if target.exists() or target.is_symlink():raise ValueError('恢复目录已存在，不能覆盖')
        target.mkdir(mode=0o700)
        marker={'format_version':1,'backup_id':backup_id,'sha256':expected_sha256,'execution_allowed':False}
        write_new(target/'RESTORE_OFFLINE.json',canonical(marker).encode());sync_directory(target)
        # 原配置只存档，不安装到可执行入口；旧任务、锁和编号原样保留。
        package=self.directory()/(backup_id+'.sparkbackup')
        data,_=private_read(package,MAX_DATABASE+8*MAX_CONFIG)
        if hashlib.sha256(data).hexdigest()!=expected_sha256:raise ValueError('恢复前备份发生变化')
        import io
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for name in receipt['manifest']['files']:
                destination=target/'control.sqlite' if name=='control.sqlite' else target/'original-configuration'/Path(name).name
                if destination.parent!=target:destination.parent.mkdir(mode=0o700,exist_ok=True)
                write_new(destination,archive.read(name))
        return self.verify_restore(backup_id,expected_sha256,target)

    def verify_restore(self,backup_id,expected_sha256,target):
        target=Path(target)
        if not target.is_absolute():raise ValueError('恢复目标必须为绝对路径')
        private_directory(target);receipt=self.inspect(backup_id,expected_sha256)
        directories={target:(target.lstat().st_dev,target.lstat().st_ino)}
        marker,marker_identity=private_read(target/'RESTORE_OFFLINE.json',4096)
        identities={target/'RESTORE_OFFLINE.json':marker_identity}
        if json.loads(marker)!={'format_version':1,'backup_id':backup_id,'sha256':expected_sha256,'execution_allowed':False}:raise ValueError('原离线恢复标记不符')
        configuration={Path(name).name for name in receipt['manifest']['files'] if name!='control.sqlite'}
        allowed={'control.sqlite','RESTORE_OFFLINE.json','restore-report.json'}|({'original-configuration'} if configuration else set())
        if not {p.name for p in target.iterdir()}<=allowed:raise ValueError('离线恢复目录包含未知文件')
        if configuration:
            folder=target/'original-configuration';private_directory(folder)
            directories[folder]=(folder.lstat().st_dev,folder.lstat().st_ino)
            if {p.name for p in folder.iterdir()}!=configuration:raise ValueError('离线配置成员不完整')
        for name,expected in receipt['manifest']['files'].items():
            path=target/'control.sqlite' if name=='control.sqlite' else target/'original-configuration'/Path(name).name
            data,identity=private_read(path,MAX_DATABASE if name=='control.sqlite' else MAX_CONFIG)
            identities[path]=identity
            if {'bytes':len(data),'sha256':hashlib.sha256(data).hexdigest()}!=expected:raise ValueError('离线恢复成员摘要不符')
        with closing(sqlite3.connect((target/'control.sqlite').as_uri()+'?mode=ro',uri=True)) as db:
            db.execute('PRAGMA query_only=ON');db.execute('BEGIN');summary=table_summary(db)
        if summary!=receipt['manifest']['tables']:raise ValueError('恢复数据库行摘要与原备份不符')
        report={'verified':True,'tables':summary,'services_restored':False};path=target/'restore-report.json'
        if path.exists() or path.is_symlink():
            data,identity=private_read(path,MAX_CONFIG)
            if json.loads(data)!=report:raise ValueError('原离线恢复报告不一致')
            identities[path]=identity
        else:
            write_new(path,canonical(report).encode());identities[path]=private_read(path,MAX_CONFIG)[1]
        sync_file(target/'RESTORE_OFFLINE.json')
        for name in receipt['manifest']['files']:
            sync_file(target/'control.sqlite' if name=='control.sqlite' else target/'original-configuration'/Path(name).name)
        sync_file(path)
        if (target/'original-configuration').exists():sync_directory(target/'original-configuration')
        sync_directory(target);sync_directory(target.parent)
        for folder,identity in directories.items():
            private_directory(folder);info=folder.lstat()
            if (info.st_dev,info.st_ino)!=identity:raise ValueError('离线恢复目录在核验期间发生变化')
        if {p.name for p in target.iterdir()}!=allowed:raise ValueError('离线恢复目录成员在核验期间发生变化')
        if configuration and {p.name for p in (target/'original-configuration').iterdir()}!=configuration:raise ValueError('离线配置成员在核验期间发生变化')
        for path,identity in identities.items():
            info=path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_nlink!=1 or info.st_mode&0o077 or (info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns)!=identity:raise ValueError('离线恢复文件在核验期间发生变化')
        return {'verified':True,'backup_id':backup_id,'sha256':expected_sha256,'tables':summary,'services_restored':False}
