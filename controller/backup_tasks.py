"""备份和离线恢复核验使用原任务编号；分片放行前持久审计。"""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time
import zipfile

from core.database import canonical
from .backups import ManagementBackup, MAX_DATABASE, MAX_CONFIG, private_read, private_directory, publication_lock
from .store import TaskStore

ACTIONS=frozenset(('create_backup','verify_backup'))
CHUNK_BYTES=65536
SCHEMA='''
CREATE TABLE IF NOT EXISTS backup_artifacts(seq INTEGER PRIMARY KEY AUTOINCREMENT,backup_id TEXT NOT NULL UNIQUE REFERENCES tasks(id),
 receipt TEXT NOT NULL,identity TEXT NOT NULL,created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS backup_access(seq INTEGER PRIMARY KEY AUTOINCREMENT,backup_id TEXT NOT NULL REFERENCES backup_artifacts(backup_id),
 actor TEXT NOT NULL,sha256 TEXT NOT NULL,offset INTEGER NOT NULL,byte_count INTEGER NOT NULL,at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS storage_removals(task_id TEXT PRIMARY KEY REFERENCES tasks(id),backup_id TEXT NOT NULL REFERENCES backup_artifacts(backup_id),
 phase TEXT NOT NULL CHECK(phase IN ('prepared','removed','aborted')),payload TEXT NOT NULL,updated_at REAL NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS storage_active_removal ON storage_removals(backup_id) WHERE phase IN ('prepared','removed');
'''


def check_payload(action,payload):
    if action not in ACTIONS or not isinstance(payload,dict) or set(payload)!= (set() if action=='create_backup' else {'backup_id','sha256'}):raise ValueError('备份任务参数不支持')
    if action=='verify_backup':
        ManagementBackup.identifier(payload['backup_id'])
        if not isinstance(payload['sha256'],str) or re.fullmatch(r'[0-9a-f]{64}',payload['sha256']) is None:raise ValueError('备份摘要无效')


def bounds(limit,before):
    if type(limit) is not int or not 1<=limit<=200 or (before is not None and (type(before) is not int or not 1<=before<=2**63-1)):raise ValueError('备份查询范围无效')


class BackupStore(TaskStore):
    def __init__(self,path):
        super().__init__(path)
        with self.connect() as db:db.executescript(SCHEMA)

    @staticmethod
    def artifact(row):
        return dict(json.loads(row['receipt']),seq=row['seq'],owner=row['actor'])

    def get_artifact(self,backup_id):
        ManagementBackup.identifier(backup_id)
        with self.connect() as db:
            row=db.execute("SELECT b.*,t.actor FROM backup_artifacts b JOIN tasks t ON b.backup_id=t.id WHERE b.backup_id=? AND t.status='succeeded' AND t.action='create_backup' AND NOT EXISTS(SELECT 1 FROM storage_removals r WHERE r.backup_id=b.backup_id AND r.phase IN ('prepared','removed'))",(backup_id,)).fetchone()
            if row is None:raise ValueError('备份尚未完成或未登记')
            return self.artifact(row),json.loads(row['identity'])

    def listing(self,limit=100,before=None):
        bounds(limit,before)
        with self.connect() as db:
            rows=db.execute("SELECT b.*,t.actor FROM backup_artifacts b JOIN tasks t ON b.backup_id=t.id WHERE t.status='succeeded' AND NOT EXISTS(SELECT 1 FROM storage_removals r WHERE r.backup_id=b.backup_id AND r.phase IN ('prepared','removed')) AND (? IS NULL OR b.seq<?) ORDER BY b.seq DESC LIMIT ?",(before,before,limit+1)).fetchall()
        items=[self.artifact(row) for row in rows[:limit]]
        return {'schema_version':1,'items':items,'next_before':items[-1]['seq'] if len(rows)>limit else None}

    def start(self,task_id,authority):
        with self.connect(write=True) as db:
            task=db.execute('SELECT * FROM tasks WHERE id=?',(task_id,)).fetchone()
            if task is None or task['action'] not in ACTIONS or task['status']!='checking':raise ValueError('备份任务不在检查阶段')
            cancelled=db.execute('SELECT 1 FROM cancel_requests WHERE task_id=?',(task_id,)).fetchone()
            current=authority(task['actor'])
            status='cancelled' if cancelled else 'failed' if current['role']!='admin' or current['read_only'] else 'running'
            db.execute('UPDATE tasks SET status=? WHERE id=?',(status,task_id));self._event(db,task_id,status,'备份任务开始' if status=='running' else '备份未执行：已取消或当前权限不可用')
            if status!='running':db.execute("DELETE FROM resource_locks WHERE task_id=? AND resource='controller:backups'",(task_id,))
            return status=='running'

    def finish(self,task_id,name,report,identity=None):
        with self.connect(write=True) as db:
            task=db.execute('SELECT * FROM tasks WHERE id=?',(task_id,)).fetchone()
            if task is None or task['action'] not in ACTIONS or task['status']!='verifying':raise ValueError('备份任务尚未核验')
            if task['action']=='create_backup':
                db.execute('INSERT INTO backup_artifacts(backup_id,receipt,identity,created_at) VALUES (?,?,?,?)',(task_id,canonical(report),canonical(identity),time.time()))
                row=db.execute('SELECT b.*,t.actor FROM backup_artifacts b JOIN tasks t ON b.backup_id=t.id WHERE backup_id=?',(task_id,)).fetchone()
                report={'operation':'create_backup','artifact':self.artifact(row)}
            db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(task_id,name,canonical(report)))
            db.execute("UPDATE tasks SET status='succeeded' WHERE id=?",(task_id,));self._event(db,task_id,'succeeded','备份归档或离线核验已完成；未恢复运行服务')
            db.execute("DELETE FROM resource_locks WHERE task_id=? AND resource='controller:backups'",(task_id,))

    def fail(self,task_id):
        with self.connect(write=True) as db:
            task=db.execute('SELECT action,status FROM tasks WHERE id=?',(task_id,)).fetchone()
            if task and task['action'] in ACTIONS and task['status'] in ('checking','running','verifying'):
                db.execute("UPDATE tasks SET status='failed' WHERE id=?",(task_id,));self._event(db,task_id,'failed','备份任务未完成，未发布成功结果；保留私有产物以供核对')
                db.execute("DELETE FROM resource_locks WHERE task_id=? AND resource='controller:backups'",(task_id,))

    def reconcile(self):
        with self.connect(write=True) as db:
            rows=db.execute("SELECT id FROM tasks WHERE action IN ('create_backup','verify_backup') AND status='needs_attention'").fetchall()
            for row in rows:
                locks={r['resource'] for r in db.execute('SELECT resource FROM resource_locks WHERE task_id=?',(row['id'],))}
                if locks!={'controller:backups'}:continue
                db.execute('DELETE FROM resource_locks WHERE task_id=?',(row['id'],));db.execute("UPDATE tasks SET status='queued' WHERE id=?",(row['id'],));self._event(db,row['id'],'queued','恢复同编号备份或离线核验，不执行设备动作')

    def record_access(self,actor,artifact,offset,count):
        with self.connect(write=True) as db:
            db.execute('INSERT INTO backup_access(backup_id,actor,sha256,offset,byte_count,at) VALUES (?,?,?,?,?,?)',(artifact['backup_id'],actor,artifact['sha256'],offset,count,time.time()))

    def access(self,limit=100,before=None):
        bounds(limit,before)
        with self.connect() as db:rows=db.execute('SELECT * FROM backup_access WHERE (? IS NULL OR seq<?) ORDER BY seq DESC LIMIT ?',(before,before,limit+1)).fetchall()
        items=[dict(row) for row in rows[:limit]]
        return {'schema_version':1,'items':items,'next_before':items[-1]['seq'] if len(rows)>limit else None}


class BackupJobs:
    def __init__(self,store,component):
        self.store=store;self.root=store.path.parent;self.engine=ManagementBackup(self.root,source_component=component)

    def published(self,task_id):
        path=self.root/'backups'/(self.engine.identifier(task_id)+'.sparkbackup')
        try:return self.engine.inspect(task_id) if path.exists() or path.is_symlink() else None
        except zipfile.BadZipFile as exc:raise ValueError('原预约归档ZIP损坏，不能补记') from exc

    def run(self,task_id,authority,*,before_effect=None,published=None):
        task=self.store.get(task_id)
        if task['status']=='cancelled':return
        check_payload(task['action'],task['payload'])
        self.store.claim(task_id,['controller:backups'])
        try:
            if not self.store.start(task_id,authority):return
            current=authority(task['actor'])
            if current['role']!='admin' or current['read_only']:raise ValueError('备份开始前权限已变化')
            if before_effect is not None:before_effect()
            if task['action']=='create_backup':
                receipt=self.engine.confirm_existing(task_id,published['sha256']) if published is not None else self.engine.create(task_id)
                data,identity=private_read(self.root/'backups'/(task_id+'.sparkbackup'),MAX_DATABASE+8*MAX_CONFIG)
                if len(data)!=receipt['bytes'] or hashlib.sha256(data).hexdigest()!=receipt['sha256']:raise ValueError('备份登记前归档发生变化')
                self.store.transition(task_id,'verifying','归档完整性和文件身份已核对')
                self.store.finish(task_id,'backup',receipt,list(identity))
            else:
                payload=task['payload'];artifact,_=self.store.get_artifact(payload['backup_id'])
                if artifact['sha256']!=payload['sha256']:raise ValueError('备份已变化')
                parent=self.root/'restore-checks'
                if parent.is_symlink():raise ValueError('隔离恢复目录不能为链接')
                parent.mkdir(mode=0o700,exist_ok=True);private_directory(parent);target=parent/task_id
                report=self.engine.verify_restore(payload['backup_id'],payload['sha256'],target) if target.exists() or target.is_symlink() else self.engine.restore(payload['backup_id'],payload['sha256'],target)
                self.store.transition(task_id,'verifying','隔离恢复数据库和配置逐项核对完成')
                self.store.finish(task_id,'backup_verification',dict(report,restore_id=task_id))
        except Exception:
            self.store.fail(task_id)
            raise

    def chunk(self,actor,backup_id,sha256,offset,length):
        directory=self.root/'backups';private_directory(self.root);private_directory(directory)
        with publication_lock(directory,shared=True):return self._chunk(actor,backup_id,sha256,offset,length)

    def _chunk(self,actor,backup_id,sha256,offset,length):
        artifact,identity=self.store.get_artifact(backup_id)
        if sha256!=artifact['sha256'] or type(offset) is not int or not 0<=offset<=artifact['bytes'] or type(length) is not int or not 1<=length<=CHUNK_BYTES:raise ValueError('备份摘要或分片范围无效')
        directory=self.root/'backups';private_directory(self.root);private_directory(directory)
        path=directory/(backup_id+'.sparkbackup');fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        def checked():
            info=os.fstat(fd);current=[info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns]
            named=path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_nlink!=1 or info.st_mode&0o077 or current!=identity or (named.st_dev,named.st_ino)!=(info.st_dev,info.st_ino):raise ValueError('原备份文件身份已变化')
        try:
            checked();data=os.pread(fd,min(length,artifact['bytes']-offset),offset);checked()
            if len(data)!=min(length,artifact['bytes']-offset):raise ValueError('备份分片读取不完整')
            self.store.record_access(actor,artifact,offset,len(data));checked()
            return {'backup_id':backup_id,'sha256':sha256,'offset':offset,'bytes':len(data),'total_bytes':artifact['bytes'],'eof':offset+len(data)==artifact['bytes'],'data_base64':base64.b64encode(data).decode(),'chunk_sha256':hashlib.sha256(data).hexdigest()}
        finally:os.close(fd)
