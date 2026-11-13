"""私有任务目录内的下载提交意图、前缀恢复与完整内容发布；不接管已有目录。"""
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import time

from core.database import canonical
from core.downloads import download_hosts, validate_download_manifest
from .download_network import MAX_BLOCK, strong_etag
from .download_worker import decode_reply
from .storage_inventory import open_directory, pair

RATE=64*1024*1024
TABLES={
    'metadata':'CREATE TABLE metadata (name TEXT PRIMARY KEY, value TEXT)',
    'directories':'CREATE TABLE directories (path TEXT PRIMARY KEY, identity TEXT NOT NULL)',
    'files':'CREATE TABLE files (idx INTEGER PRIMARY KEY, identity TEXT NOT NULL, committed INTEGER NOT NULL, etag TEXT, resumable INTEGER NOT NULL, intent TEXT)',
    'chunks':'CREATE TABLE chunks (idx INTEGER NOT NULL, offset INTEGER NOT NULL, size INTEGER NOT NULL, sha256 TEXT NOT NULL, PRIMARY KEY(idx,offset))',
}


def identity(info):return [info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns]


def private(fd,*,directory=False,device=None):
    info=os.fstat(fd)
    if not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)) or info.st_uid!=os.geteuid() or info.st_mode&0o077 or (not directory and info.st_nlink!=1) or (device is not None and info.st_dev!=device):raise ValueError('下载目录或文件身份、权限、链接或设备无效')
    return info


class DownloadStaging:
    def __init__(self,*,spec,task_id,manifest,allowed_hosts,binding,create=False,block_size=MAX_BLOCK,rate=RATE,guard=None,checkpoint=None):
        if not isinstance(spec,dict) or set(spec)!={'path','identity'} or not isinstance(spec['path'],str) or not spec['path'].startswith('/') or str(Path(spec['path']))!=spec['path'] or '..' in Path(spec['path']).parts or not isinstance(spec['identity'],dict) or set(spec['identity'])!={'device','inode'} or any(type(v) is not int or v<0 for v in spec['identity'].values()):raise ValueError('下载根需要明确登记路径与身份')
        if not isinstance(task_id,str) or not re.fullmatch(r'[0-9a-f]{32}',task_id) or type(create) is not bool or type(block_size) is not int or not 1<=block_size<=MAX_BLOCK or type(rate) not in (int,float) or not math.isfinite(rate) or not 0<=rate<=RATE:raise ValueError('下载任务、分段或速率预算无效')
        if not isinstance(binding,dict) or set(binding)!={'node_id','generation','registry_sha256','actor_key_sha256'} or any(not isinstance(binding[k],str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}',binding[k]) for k in ('node_id','generation')) or any(not isinstance(binding[k],str) or not re.fullmatch(r'[0-9a-f]{64}',binding[k]) for k in ('registry_sha256','actor_key_sha256')):raise ValueError('下载任务缺少原节点、代际、目录与认证身份')
        if (guard is not None and not callable(guard)) or (checkpoint is not None and not callable(checkpoint)):raise ValueError('下载内部守卫无效')
        self.hosts=download_hosts(allowed_hosts);self.manifest=validate_download_manifest(manifest,allowed_hosts=self.hosts)
        self.spec=json.loads(canonical(spec));self.binding=json.loads(canonical(binding));self.task_id=task_id;self.create=create;self.block_size=block_size;self.rate=rate
        self.policy_guard=guard;self.checkpoint=checkpoint;self.root=Path(spec['path']);self.name='download-'+task_id;self.path=self.root/self.name
        self.rootfd=self.lockfd=self.jobfd=self.payloadfd=None;self.db=None;self.verified={};self.directories={}

    def __enter__(self):
        try:
            if self.policy_guard is not None and self.policy_guard() is not True:raise ValueError('下载尚未获得写入权限')
            self.rootfd=open_directory(self.spec['path']);info=private(self.rootfd,directory=True)
            if pair(info)!=self.spec['identity']:raise ValueError('下载根目录身份已变化')
            self.lockfd=os.open('.download.lock',os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW|os.O_NONBLOCK,0o600,dir_fd=self.rootfd)
            self.lockpair=pair(private(self.lockfd,device=info.st_dev))
            try:fcntl.flock(self.lockfd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError as error:raise ValueError('下载根已有持有者') from error
            self.check()
            if self.create:os.mkdir(self.name,0o700,dir_fd=self.rootfd);os.fsync(self.rootfd)
            self.jobfd=os.open(self.name,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=self.rootfd);self.jobpair=pair(private(self.jobfd,directory=True,device=info.st_dev))
            if self.create:os.mkdir('payload',0o700,dir_fd=self.jobfd);os.fsync(self.jobfd)
            self.payloadfd=os.open('payload',os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=self.jobfd);self.payloadpair=pair(private(self.payloadfd,directory=True,device=info.st_dev))
            flags=os.O_RDWR|os.O_NOFOLLOW|os.O_NONBLOCK|(os.O_CREAT|os.O_EXCL if self.create else 0)
            descriptor=os.open('state.sqlite',flags,0o600,dir_fd=self.jobfd)
            try:self.dbpair=pair(private(descriptor,device=info.st_dev))
            finally:os.close(descriptor)
            self.check()
            self.db=sqlite3.connect((self.path/'state.sqlite').as_uri()+'?mode=rw',uri=True,timeout=2);self.db.row_factory=sqlite3.Row
            self.db.execute('PRAGMA trusted_schema=OFF');self.db.execute('PRAGMA journal_mode=DELETE');self.db.execute('PRAGMA synchronous=FULL');self.db.execute('PRAGMA temp_store=MEMORY')
            expected=canonical(dict(version=1,task_id=self.task_id,root=self.spec,job_identity=self.jobpair,payload_identity=self.payloadpair,journal_identity=self.dbpair,binding=self.binding,allowed_hosts=self.hosts,block_size=self.block_size,manifest=self.manifest))
            if self.create:self._initialize(expected)
            schema={row['name']:row['sql'] for row in self.db.execute("SELECT name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")}
            if schema!=TABLES or self.db.execute('PRAGMA user_version').fetchone()[0]!=1:raise ValueError('下载原记录格式不支持')
            metadata=dict(self.db.execute('SELECT name,value FROM metadata'))
            if set(metadata)!={'request','published'} or metadata['request']!=expected:raise ValueError('下载原请求或目录身份已变化')
            self.directories={row['path']:json.loads(row['identity']) for row in self.db.execute('SELECT * FROM directories')}
            if set(self.directories)!=self._directory_names() or self.directories['']!=self.payloadpair:raise ValueError('下载目录登记与完整清单不符')
            if [row[0] for row in self.db.execute('SELECT idx FROM files ORDER BY idx')]!=list(range(len(self.files))):raise ValueError('下载文件记录与完整清单不符')
            self.check();return self
        except BaseException:self.__exit__(None,None,None);raise

    def __exit__(self,*args):
        if self.db is not None:self.db.close();self.db=None
        for name in ('payloadfd','jobfd','lockfd','rootfd'):
            fd=getattr(self,name)
            if fd is not None:os.close(fd);setattr(self,name,None)

    @property
    def files(self):return self.manifest['document']['files']

    def check(self):
        if self.policy_guard is not None and self.policy_guard() is not True:raise ValueError('下载权限、取消状态或节点代际已变化')
        current=open_directory(self.spec['path'])
        try:
            if pair(private(current,directory=True))!=self.spec['identity'] or pair(private(self.rootfd,directory=True))!=self.spec['identity']:raise ValueError('下载根路径已变化')
        finally:os.close(current)
        checks=[(self.rootfd,'.download.lock',self.lockpair,False)]
        if self.jobfd is not None:checks.extend([(self.rootfd,self.name,self.jobpair,True),(self.jobfd,'payload',self.payloadpair,True)])
        if hasattr(self,'dbpair'):checks.append((self.jobfd,'state.sqlite',self.dbpair,False))
        for parent,name,expected,directory in checks:
            fd=os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK|(os.O_DIRECTORY if directory else 0),dir_fd=parent)
            try:
                if pair(private(fd,directory=directory,device=self.spec['identity']['device']))!=expected:raise ValueError('下载路径身份发生变化')
            finally:os.close(fd)
        if self.jobfd is not None:
            for name in ('state.sqlite-journal','state.sqlite-wal','state.sqlite-shm'):
                try:info=os.stat(name,dir_fd=self.jobfd,follow_symlinks=False)
                except FileNotFoundError:continue
                if name!='state.sqlite-journal' or not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_nlink!=1 or info.st_mode&0o077 or info.st_dev!=self.spec['identity']['device']:raise ValueError('下载SQLite侧文件身份无效')

    def _directory_names(self):
        result={''}
        for file in self.files:
            result.update(str(parent) for parent in Path(file['path']).parents if str(parent)!='.')
        return result

    def _parent(self,path):
        parent=os.dup(self.payloadfd);relative=[]
        try:
            for part in Path(path).parts[:-1]:
                relative.append(part);key='/'.join(relative)
                child=os.open(part,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=parent)
                try:
                    if pair(private(child,directory=True,device=self.spec['identity']['device']))!=self.directories[key]:raise ValueError('下载子目录身份已变化')
                except BaseException:os.close(child);raise
                os.close(parent);parent=child
            return parent
        except BaseException:os.close(parent);raise

    def _initialize(self,expected):
        self.directories={'':self.payloadpair}
        for name in sorted(self._directory_names()-{''},key=lambda value:(len(Path(value).parts),value)):
            # 新目录的父级已建立；目录本身只能由本次创建。
            parent=self._parent(name)
            try:
                os.mkdir(Path(name).name,0o700,dir_fd=parent);fd=os.open(Path(name).name,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=parent)
                try:self.directories[name]=pair(private(fd,directory=True,device=self.spec['identity']['device']));os.fsync(fd)
                finally:os.close(fd)
                os.fsync(parent)
            finally:os.close(parent)
        for statement in TABLES.values():self.db.execute(statement)
        self.db.execute('PRAGMA user_version=1')
        with self.db:
            self.db.executemany('INSERT INTO metadata VALUES (?,?)',[('request',expected),('published',None)])
            self.db.executemany('INSERT INTO directories VALUES (?,?)',[(name,canonical(value)) for name,value in self.directories.items()])
            for index,file in enumerate(self.files):
                parent=self._parent(file['path'])
                try:
                    fd=os.open(Path(file['path']).name,os.O_RDWR|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=parent)
                    try:info=private(fd,device=self.spec['identity']['device']);os.fsync(fd)
                    finally:os.close(fd)
                    os.fsync(parent)
                finally:os.close(parent)
                self.db.execute('INSERT INTO files VALUES (?,?,0,NULL,0,NULL)',(index,canonical(identity(info))))
        os.fsync(self.jobfd);os.fsync(self.payloadfd)

    def _row(self,index):
        if type(index) is not int or not 0<=index<len(self.files):raise ValueError('下载文件序号无效')
        value=dict(self.db.execute('SELECT * FROM files WHERE idx=?',(index,)).fetchone());value['identity']=json.loads(value['identity']);value['intent']=json.loads(value['intent']) if value['intent'] is not None else None
        committed=value['committed'];saved=value['identity'];intent=value['intent'];wanted=min(self.block_size,self.files[index]['size']-committed)
        if type(committed) is not int or not 0<=committed<=self.files[index]['size'] or not isinstance(saved,list) or len(saved)!=5 or any(type(v) is not int or v<0 for v in saved) or saved[2]!=committed or value['resumable'] not in (0,1) or (value['etag'] is not None and not strong_etag(value['etag'])) or (0<committed<self.files[index]['size'] and (not value['resumable'] or value['etag'] is None)):raise ValueError('下载原提交偏移或验证器无效')
        if intent is not None and (not isinstance(intent,dict) or set(intent)!={'offset','length','sha256'} or type(intent['offset']) is not int or intent['offset']!=committed or type(intent['length']) is not int or intent['length']!=wanted or wanted<=0 or not isinstance(intent['sha256'],str) or not re.fullmatch(r'[0-9a-f]{64}',intent['sha256'])):raise ValueError('下载原提交意图无效')
        return value

    def _open_file(self,index,row):
        parent=self._parent(self.files[index]['path'])
        try:fd=os.open(Path(self.files[index]['path']).name,os.O_RDWR|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=parent)
        finally:os.close(parent)
        try:
            info=private(fd,device=self.spec['identity']['device'])
            if identity(info)[:2]!=row['identity'][:2] or info.st_size>self.files[index]['size']:raise ValueError('下载部分文件身份或长度已变化')
            return fd,info
        except BaseException:os.close(fd);raise

    def _same_file(self,index,fd,expected):
        self.check();parent=self._parent(self.files[index]['path'])
        try:
            observed=os.stat(Path(self.files[index]['path']).name,dir_fd=parent,follow_symlinks=False)
            if identity(private(fd,device=self.spec['identity']['device']))!=expected or identity(observed)!=expected or observed.st_nlink!=1 or observed.st_mode&0o077 or observed.st_uid!=os.geteuid():raise ValueError('下载文件在操作期间变化')
        finally:os.close(parent)

    def _point(self,phase):
        if self.checkpoint is not None:self.checkpoint(phase)

    def _pace(self,count,started):
        if self.rate:
            delay=count/self.rate-(time.monotonic()-started)
            if delay>0:time.sleep(delay)

    def recover_file(self,index):
        self.check();row=self._row(index);fd,before=self._open_file(index,row);committed=row['committed'];intent=row['intent'];self.verified.pop(index,None)
        try:
            if (intent is None and identity(before)!=row['identity']) or before.st_size<committed or (intent is not None and before.st_size>committed+intent['length']):raise ValueError('部分文件没有匹配的原提交意图，不能按长度续传或裁尾')
            offset=0;started=time.monotonic()
            for chunk in self.db.execute('SELECT * FROM chunks WHERE idx=? ORDER BY offset',(index,)):
                self.check();size=chunk['size'];digest=hashlib.sha256()
                if chunk['offset']!=offset or type(size) is not int or size!=min(self.block_size,committed-offset) or size<=0:raise ValueError('下载已提交分段记录不连续')
                read=0
                while read<size:
                    data=os.pread(fd,min(65536,size-read),offset+read)
                    if not data:raise ValueError('下载已提交前缀截断')
                    digest.update(data);read+=len(data)
                if digest.hexdigest()!=chunk['sha256']:raise ValueError('下载已提交前缀摘要变化，保留原文件')
                offset+=size;self._pace(offset,started)
            if offset!=committed:raise ValueError('下载分段记录未覆盖完整已提交前缀')
            self._same_file(index,fd,identity(before))
            if intent is not None:
                os.ftruncate(fd,committed);os.fsync(fd);after=identity(os.fstat(fd));self._same_file(index,fd,after)
                with self.db:self.db.execute('UPDATE files SET identity=?,intent=NULL WHERE idx=?',(canonical(after),index))
            else:after=identity(before)
            self.verified[index]=after;return dict(file_index=index,committed_bytes=committed,etag=row['etag'],resume_supported=bool(row['resumable']))
        finally:os.close(fd)

    def append(self,index,reply):
        self.check();row=self._row(index);file=self.files[index];offset=row['committed'];wanted=min(self.block_size,file['size']-offset)
        if self.db.execute("SELECT value FROM metadata WHERE name='published'").fetchone()[0] is not None or row['intent'] is not None or index not in self.verified or wanted<=0:raise ValueError('下载必须先核对原前缀，已发布文件不能追加')
        if not isinstance(reply,dict) or set(reply)!={'data','offset','total_size','source_host','etag','resume_supported'} or not isinstance(reply['data'],bytes) or len(reply['data'])!=wanted:raise ValueError('下载分段回执格式或长度无效')
        header={key:value for key,value in reply.items() if key!='data'}
        result=decode_reply(canonical(header).encode()+b'\n'+reply['data'],dict(offset=offset,total_size=file['size'],length=wanted,allowed_hosts=self.hosts,etag=row['etag']))
        if offset+wanted<file['size'] and not result['resume_supported']:raise ValueError('来源不支持强验证分段，保留空文件或原前缀')
        fd,before=self._open_file(index,row)
        try:
            if identity(before)!=self.verified[index] or identity(before)!=row['identity']:raise ValueError('下载已核对前缀在追加前变化')
            self._same_file(index,fd,identity(before));self.verified.pop(index,None)
            digest=hashlib.sha256(result['data']).hexdigest();intent=dict(offset=offset,length=wanted,sha256=digest)
            with self.db:self.db.execute('UPDATE files SET intent=? WHERE idx=?',(canonical(intent),index))
            self._point('intent_synced');self._same_file(index,fd,identity(before));written=0
            while written<wanted:
                count=os.pwrite(fd,result['data'][written:],offset+written)
                if count<=0:raise OSError('下载写入未推进')
                written+=count
            os.fsync(fd);after=identity(os.fstat(fd));self._point('data_synced');self._same_file(index,fd,after)
            if after[2]!=offset+wanted:raise ValueError('下载写入后长度不符')
            with self.db:
                self.db.execute('INSERT INTO chunks VALUES (?,?,?,?)',(index,offset,wanted,digest))
                self.db.execute('UPDATE files SET identity=?,committed=?,etag=?,resumable=?,intent=NULL WHERE idx=?',(canonical(after),offset+wanted,result['etag'],int(result['resume_supported']),index))
            self._point('committed');self.check();self.verified[index]=after
            return dict(file_index=index,committed_bytes=offset+wanted,etag=result['etag'],resume_supported=result['resume_supported'])
        finally:os.close(fd)

    def progress(self):
        self.check();rows=[self._row(index) for index in range(len(self.files))]
        published=self.db.execute("SELECT value FROM metadata WHERE name='published'").fetchone()[0] is not None
        if published:
            receipt=json.loads(self.db.execute("SELECT value FROM metadata WHERE name='published'").fetchone()[0])
            for index,row in enumerate(rows):
                fd,info=self._open_file(index,row)
                try:self._same_file(index,fd,row['identity'])
                finally:os.close(fd)
            self._check_directories(receipt['directories'])
        return dict(task_id=self.task_id,manifest_sha256=self.manifest['manifest_sha256'],total_bytes=self.manifest['total_bytes'],committed_bytes=sum(row['committed'] for row in rows),published=published)

    def _payload_members(self):
        expected={file['path'] for file in self.files}|(set(self.directories)-{''});seen=set();snapshots={}
        def walk(fd,prefix):
            before=identity(private(fd,directory=True,device=self.spec['identity']['device']))
            with os.scandir(fd) as entries:
                for entry in entries:
                    name=prefix+entry.name
                    if name not in expected or name in seen:raise ValueError('下载内容含清单之外的成员')
                    seen.add(name);info=entry.stat(follow_symlinks=False)
                    if name in self.directories:
                        child=os.open(entry.name,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fd)
                        try:
                            if pair(private(child,directory=True,device=self.spec['identity']['device']))!=self.directories[name]:raise ValueError('下载目录身份变化')
                            walk(child,name+'/')
                        finally:os.close(child)
                    elif not stat.S_ISREG(info.st_mode):raise ValueError('下载内容含链接或特殊文件')
            if identity(private(fd,directory=True,device=self.spec['identity']['device']))!=before:raise ValueError('下载目录在成员扫描期间变化')
            snapshots[prefix[:-1] if prefix else '']=before
        walk(self.payloadfd,'')
        if seen!=expected:raise ValueError('下载内容缺少清单成员')
        return snapshots

    def _check_directories(self,snapshots):
        if not isinstance(snapshots,dict) or set(snapshots)!=set(self.directories):raise ValueError('下载目录快照不完整')
        for name,expected in snapshots.items():
            fd=self._parent(name+'/member' if name else 'member')
            try:
                if identity(private(fd,directory=True,device=self.spec['identity']['device']))!=expected:raise ValueError('下载目录成员或身份在发布期间变化')
            finally:os.close(fd)

    def _publication_guard(self,members,snapshots):
        self.check()
        for index,member in enumerate(members):
            fd,_=self._open_file(index,self._row(index))
            try:self._same_file(index,fd,member['identity'])
            finally:os.close(fd)
        self.check();self._check_directories(snapshots)

    def publish(self):
        self.check();self._payload_members();members=[]
        for index,file in enumerate(self.files):
            row=self._row(index)
            if row['committed']!=file['size'] or row['intent'] is not None:raise ValueError('下载尚未完整提交')
            fd,before=self._open_file(index,row)
            try:
                self._same_file(index,fd,row['identity']);digest=hashlib.sha256();count=0;started=time.monotonic()
                while count<file['size']:
                    self.check();data=os.pread(fd,min(MAX_BLOCK,file['size']-count),count)
                    if not data:raise ValueError('下载最终文件截断')
                    digest.update(data);count+=len(data);self._pace(count,started)
                self._same_file(index,fd,row['identity'])
                if digest.hexdigest()!=file['sha256']:raise ValueError('下载最终SHA-256与完整清单不符')
                members.append(dict(path=file['path'],size=file['size'],sha256=file['sha256'],identity=row['identity']))
            finally:os.close(fd)
        snapshots=self._payload_members()
        receipt=dict(schema_version=1,task_id=self.task_id,manifest_sha256=self.manifest['manifest_sha256'],source_revision=self.manifest['document']['source_revision'],payload_path=str(self.path/'payload'),total_bytes=self.manifest['total_bytes'],files=members,directories=snapshots,download_verified=True,deployable=False)
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            self._publication_guard(members,snapshots)
            prior=self.db.execute("SELECT value FROM metadata WHERE name='published'").fetchone()[0]
            if prior is not None and prior!=canonical(receipt):raise ValueError('下载原发布回执已变化')
            self.db.execute("UPDATE metadata SET value=? WHERE name='published'",(canonical(receipt),))
        try:
            self._point('published');self._publication_guard(members,snapshots)
        except BaseException:
            # 提交可能等待外部读锁；确认失败时撤回本次候选，文件保持原样。
            if prior is None:
                with self.db:self.db.execute("UPDATE metadata SET value=NULL WHERE name='published'")
            raise
        return receipt
