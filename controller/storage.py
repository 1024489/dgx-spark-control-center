"""受管备份容量与精确清理；中断只恢复原文件或补记已发生结果。"""
import hashlib
import json
import math
import os
import re
import stat
import time

from core.database import canonical
from .backup_tasks import BackupStore, bounds
from .backups import MAX_DATABASE, MAX_CONFIG, private_directory, publication_lock
from .store import TERMINAL

ACTION='cleanup_backup'
MAX_ARCHIVE=MAX_DATABASE+8*MAX_CONFIG


def check_payload(payload):
    if not isinstance(payload,dict) or set(payload)!={'backup_id','sha256','plan_sha256','checked_at'}:raise ValueError('清理请求字段无效')
    if not isinstance(payload['backup_id'],str) or not re.fullmatch(r'[0-9a-f]{32}',payload['backup_id']):raise ValueError('备份编号无效')
    for key in ['sha256','plan_sha256']:
        if not isinstance(payload[key],str) or not re.fullmatch(r'[0-9a-f]{64}',payload[key]):raise ValueError('清理摘要无效')
    if type(payload['checked_at']) not in (int,float) or not math.isfinite(payload['checked_at']):raise ValueError('清理预览时间无效')


def identity(info):return [info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns]


class ArchiveDirectory:
    def __init__(self,root):self.root=root;self.path=root/'backups';self.fd=None
    def __enter__(self):
        private_directory(self.root);private_directory(self.path)
        self.fd=os.open(self.path,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW);self.anchor=os.fstat(self.fd)
        return self
    def __exit__(self,*args):os.close(self.fd)
    def guard(self):
        private_directory(self.root);private_directory(self.path);named=self.path.lstat()
        if (named.st_dev,named.st_ino)!=(self.anchor.st_dev,self.anchor.st_ino):raise ValueError('备份目录在清理期间变化')
    def exists(self,name):
        try:os.stat(name,dir_fd=self.fd,follow_symlinks=False);return True
        except FileNotFoundError:return False
    def inspect(self,name,expected_sha,expected_identity=None):
        self.guard();fd=os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=self.fd)
        try:
            before=os.fstat(fd)
            if not stat.S_ISREG(before.st_mode) or before.st_uid!=os.geteuid() or before.st_nlink!=1 or before.st_mode&0o077 or not 0<before.st_size<=MAX_ARCHIVE:raise ValueError('受管备份文件身份或大小无效')
            if expected_identity is not None and identity(before)!=expected_identity:raise ValueError('原备份文件身份已变化')
            digest=hashlib.sha256();count=0;started=time.monotonic()
            while True:
                if time.monotonic()-started>30:raise ValueError('清理文件核对超过时间预算')
                data=os.read(fd,65536)
                if not data:break
                count+=len(data)
                if count>MAX_ARCHIVE:raise ValueError('清理文件读取超限')
                digest.update(data)
            after=os.fstat(fd);named=os.stat(name,dir_fd=self.fd,follow_symlinks=False)
            if count!=before.st_size or identity(before)!=identity(after) or identity(after)!=identity(named) or after.st_nlink!=1 or digest.hexdigest()!=expected_sha:raise ValueError('清理文件摘要或读取期间身份不符')
            return identity(after)
        finally:os.close(fd)
    def verify_named(self,name,expected):
        self.guard();info=os.stat(name,dir_fd=self.fd,follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_nlink!=1 or info.st_mode&0o077 or identity(info)!=expected:raise ValueError('执行前原文件已变化')
    def sync(self):os.fsync(self.fd)


class StorageStore(BackupStore):
    @staticmethod
    def require_locks(db,task_id):
        locks={r['resource'] for r in db.execute('SELECT resource FROM resource_locks WHERE task_id=?',(task_id,))}
        owner=db.execute("SELECT task_id FROM resource_locks WHERE resource='controller:backups'").fetchone()
        if locks!={'controller:backups'} or owner is None or owner['task_id']!=task_id:raise ValueError('清理资源锁与原任务范围不符')
    def check_locks(self,task_id):
        with self.connect() as db:self.require_locks(db,task_id)
    def record(self,backup_id):
        with self.connect() as db:
            row=db.execute("SELECT b.*,t.actor FROM backup_artifacts b JOIN tasks t ON t.id=b.backup_id WHERE b.backup_id=? AND t.status='succeeded'",(backup_id,)).fetchone()
            if row is None:raise ValueError('没有已登记的成功备份')
            artifact=self.artifact(row);expected=json.loads(row['identity'])
            if artifact['backup_id']!=backup_id or type(artifact['bytes']) is not int or not 0<artifact['bytes']<=MAX_ARCHIVE or not re.fullmatch(r'[0-9a-f]{64}',artifact['sha256']) or not isinstance(expected,list) or len(expected)!=5:raise ValueError('备份登记元数据无效')
            return artifact,expected
    @staticmethod
    def references(db,backup_id,now,excluding=None):
        refs=[]
        for row in db.execute("SELECT id,payload,status FROM tasks WHERE action='verify_backup'"):
            if row['status'] not in TERMINAL and json.loads(row['payload']).get('backup_id')==backup_id:refs.append(dict(kind='verification_task',task_id=row['id'],status=row['status']))
        lock=db.execute("SELECT task_id FROM resource_locks WHERE resource='controller:backups'").fetchone()
        if lock and lock['task_id']!=excluding:refs.append(dict(kind='backup_operation',task_id=lock['task_id']))
        last=db.execute('SELECT MAX(at) FROM backup_access WHERE backup_id=?',(backup_id,)).fetchone()[0]
        if last is not None and now-last<120:refs.append(dict(kind='recent_download',protected_until=last+120))
        return sorted(refs,key=canonical)
    @staticmethod
    def latest(db):
        row=db.execute("SELECT b.backup_id FROM backup_artifacts b JOIN tasks t ON t.id=b.backup_id WHERE t.status='succeeded' AND NOT EXISTS(SELECT 1 FROM storage_removals r WHERE r.backup_id=b.backup_id AND r.phase IN ('prepared','removed')) ORDER BY b.seq DESC LIMIT 1").fetchone()
        return row['backup_id'] if row else None
    def intent(self,task_id):
        with self.connect() as db:
            row=db.execute('SELECT * FROM storage_removals WHERE task_id=?',(task_id,)).fetchone()
            return dict(row,payload=json.loads(row['payload'])) if row else None
    def prepare(self,task_id,plan,authority):
        with self.connect(write=True) as db:
            task=db.execute('SELECT * FROM tasks WHERE id=?',(task_id,)).fetchone()
            if task is None or task['action']!=ACTION or task['status']!='checking':raise ValueError('清理任务不在检查阶段')
            if db.execute('SELECT 1 FROM cancel_requests WHERE task_id=?',(task_id,)).fetchone():
                db.execute("UPDATE tasks SET status='cancelled' WHERE id=?",(task_id,));self._event(db,task_id,'cancelled','清理开始前取消，原文件保持');db.execute("DELETE FROM resource_locks WHERE resource='controller:backups' AND task_id=?",(task_id,));return False
            if self.references(db,plan['backup_id'],time.time(),task_id) or self.latest(db)!=plan['retained_backup_id']:raise ValueError('清理引用或保留备份已变化')
            self.require_locks(db,task_id)
            current=authority(task['actor'])
            if current['role']!='admin' or current['read_only'] or not 0<=time.time()-plan['checked_at']<=120:raise ValueError('清理权限或确认期限已变化')
            db.execute('INSERT INTO storage_removals VALUES (?,?,?,?,?)',(task_id,plan['backup_id'],'prepared',canonical(plan),time.time()))
            db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(task_id,'storage_intent',canonical(plan)))
            db.execute("UPDATE tasks SET status='running' WHERE id=?",(task_id,));self._event(db,task_id,'running','原清理意图已持久保存，进入不可取消阶段')
            return True
    def finish(self,task_id,recovered=False):
        with self.connect(write=True) as db:
            row=db.execute('SELECT * FROM storage_removals WHERE task_id=?',(task_id,)).fetchone()
            if row is None or row['phase']!='prepared':return
            self.require_locks(db,task_id)
            plan=json.loads(row['payload']);report=dict(backup_id=plan['backup_id'],sha256=plan['sha256'],removed_bytes=plan['bytes'],device_operations=False,reconciled=recovered,state='removed')
            db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(task_id,'storage_cleanup',canonical(report)))
            db.execute("UPDATE storage_removals SET phase='removed',updated_at=? WHERE task_id=?",(time.time(),task_id))
            db.execute("UPDATE tasks SET status='verifying' WHERE id=?",(task_id,));self._event(db,task_id,'verifying','原归档及暂存文件均不存在，清理结果已核对')
            db.execute("UPDATE tasks SET status='succeeded' WHERE id=?",(task_id,));self._event(db,task_id,'succeeded','已清理原归档，保留历史记录；不等同于物理磁盘即时释放')
            db.execute("DELETE FROM resource_locks WHERE resource='controller:backups' AND task_id=?",(task_id,))
    def abort(self,task_id,new_identity=None):
        with self.connect(write=True) as db:
            intent=db.execute('SELECT * FROM storage_removals WHERE task_id=?',(task_id,)).fetchone()
            if intent and intent['phase']!='prepared':return
            self.require_locks(db,task_id)
            if intent:
                db.execute("UPDATE storage_removals SET phase='aborted',updated_at=? WHERE task_id=?",(time.time(),task_id))
                if new_identity is not None:db.execute('UPDATE backup_artifacts SET identity=? WHERE backup_id=?',(canonical(new_identity),intent['backup_id']))
            task=db.execute('SELECT action,status FROM tasks WHERE id=?',(task_id,)).fetchone()
            if task and task['action']==ACTION and task['status'] not in TERMINAL:
                db.execute("UPDATE tasks SET status='failed' WHERE id=?",(task_id,));self._event(db,task_id,'failed','清理未完成，原备份已保持或恢复；不会自动再次删除')
                db.execute("DELETE FROM resource_locks WHERE resource='controller:backups' AND task_id=?",(task_id,))
    def attention(self,task_id):
        with self.connect(write=True) as db:
            db.execute("UPDATE tasks SET status='needs_attention' WHERE id=? AND action=?",(task_id,ACTION));self._event(db,task_id,'needs_attention','清理对象身份或恢复状态未知，保留锁及原产物等待核查')


class StorageJobs:
    def __init__(self,store):self.store=store;self.root=store.path.parent
    def state(self,artifact,expected):
        with self.store.connect() as db:row=db.execute("SELECT phase FROM storage_removals WHERE backup_id=? AND phase IN ('prepared','removed')",(artifact['backup_id'],)).fetchone()
        if row:return 'cleaning' if row['phase']=='prepared' else 'removed'
        try:
            path=self.root/'backups'/(artifact['backup_id']+'.sparkbackup');private_directory(self.root);private_directory(path.parent);info=path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_nlink!=1 or info.st_mode&0o077 or identity(info)!=expected:return 'changed'
            return 'available'
        except FileNotFoundError:return 'missing'
    def listing(self,limit=100,before=None):
        bounds(limit,before)
        with self.store.connect() as db:rows=db.execute('SELECT backup_id,seq FROM backup_artifacts WHERE (? IS NULL OR seq<?) ORDER BY seq DESC LIMIT ?',(before,before,limit+1)).fetchall()
        items=[]
        for row in rows[:limit]:
            a,i=self.store.record(row['backup_id']);items.append(dict(backup_id=a['backup_id'],seq=a['seq'],bytes=a['bytes'],sha256=a['sha256'],created_at=a['manifest']['created_at'],state=self.state(a,i)))
        return dict(schema_version=1,items=items,next_before=items[-1]['seq'] if len(rows)>limit else None)
    def summary(self):
        private_directory(self.root);v=os.statvfs(self.root);total=0;count=0;cursor=None
        while count<10000:
            page=self.listing(200,cursor)
            for item in page['items']:
                if item['state']=='available':total+=item['bytes']
            count+=len(page['items']);cursor=page['next_before']
            if cursor is None:break
        return dict(schema_version=1,scope='controller_managed_backups',filesystem=dict(total_bytes=v.f_blocks*v.f_frsize,free_bytes=v.f_bavail*v.f_frsize),registered_backups=count,available_backup_bytes=total,complete=cursor is None,uncovered=['model_weights','docker_images','node_logs','node_caches','offline_restore_copies'])
    def preview(self,backup_id,sha256,excluding=None):
        check_payload(dict(backup_id=backup_id,sha256=sha256,plan_sha256='0'*64,checked_at=0))
        a,expected=self.store.record(backup_id);now=time.time();reasons=[];file_identity=None;directory_identity=None;retained=None
        with self.store.connect() as db:
            refs=self.store.references(db,backup_id,now,excluding);latest=self.store.latest(db)
        state=self.state(a,expected)
        if a['sha256']!=sha256:reasons.append('digest_mismatch')
        if state!='available':reasons.append(state)
        if latest==backup_id or latest is None:reasons.append('latest_backup')
        else:
            try:
                other,other_identity=self.store.record(latest)
                if self.state(other,other_identity)!='available':raise ValueError('保留备份不可用')
                with ArchiveDirectory(self.root) as directory:
                    retained=dict(backup_id=latest,sha256=other['sha256'],file_identity=directory.inspect(latest+'.sparkbackup',other['sha256'],other_identity))
            except (OSError,ValueError):reasons.append('retained_backup_unconfirmed')
        if refs:reasons.append('referenced')
        if state=='available':
            try:
                with ArchiveDirectory(self.root) as directory:
                    file_identity=directory.inspect(backup_id+'.sparkbackup',sha256,expected);directory_identity=[directory.anchor.st_dev,directory.anchor.st_ino]
            except (OSError,ValueError):reasons.append('file_unconfirmed')
        fixed=dict(schema_version=1,backup_id=backup_id,sha256=sha256,bytes=a['bytes'],file_identity=file_identity,directory_identity=directory_identity,retained_backup_id=latest,retained_backup=retained,references=refs,reasons=sorted(set(reasons)))
        return dict(fixed,eligible=not reasons,plan_sha256=hashlib.sha256(canonical(fixed).encode()).hexdigest(),checked_at=now)
    def check_submit(self,payload):
        check_payload(payload);plan=self.preview(payload['backup_id'],payload['sha256'])
        if not plan['eligible'] or plan['plan_sha256']!=payload['plan_sha256'] or not 0<=time.time()-payload['checked_at']<=120:raise ValueError('清理预览已变化、被引用或超过确认期限')
    def settle(self,task_id):
        intent=self.store.intent(task_id)
        if intent is None and self.store.get(task_id)['status'] in TERMINAL:return
        if intent is None:
            try:self.store.abort(task_id)
            except ValueError:self.store.attention(task_id)
            return
        if intent['phase']!='prepared':return
        plan=intent['payload'];name=plan['backup_id']+'.sparkbackup';stage='.retiring-'+task_id+'.sparkbackup'
        try:
            self.store.check_locks(task_id)
            with ArchiveDirectory(self.root) as directory,publication_lock(directory.path):
                if [directory.anchor.st_dev,directory.anchor.st_ino]!=plan['directory_identity']:raise ValueError('原备份目录已变化')
                original=directory.exists(name);staged=directory.exists(stage)
                if original and not staged:
                    actual=directory.inspect(name,plan['sha256'])
                    if actual[:4]!=plan['file_identity'][:4]:raise ValueError('原备份身份不符')
                    directory.sync();self.store.abort(task_id,actual)
                elif staged and not original:
                    actual=directory.inspect(stage,plan['sha256'])
                    if actual[:4]!=plan['file_identity'][:4]:raise ValueError('原暂存身份不符')
                    directory.guard();os.rename(stage,name,src_dir_fd=directory.fd,dst_dir_fd=directory.fd);directory.sync()
                    self.store.abort(task_id,directory.inspect(name,plan['sha256']))
                elif not original and not staged:directory.sync();self.store.finish(task_id,True)
                else:raise ValueError('原文件和暂存同时存在，不能推定恢复')
        except (OSError,ValueError):self.store.attention(task_id)
    def reconcile(self):
        with self.store.connect() as db:ids=[row['id'] for row in db.execute("SELECT id FROM tasks WHERE action=? AND status NOT IN ('succeeded','failed','cancelled','rolled_back')",(ACTION,))]
        for task_id in ids:
            if self.store.get(task_id)['status']!='queued':self.settle(task_id)
    def run(self,task_id,authority):
        task=self.store.get(task_id)
        if task['status']=='cancelled':return
        check_payload(task['payload']);self.store.claim(task_id,['controller:backups'])
        try:
            current=authority(task['actor'])
            if current['role']!='admin' or current['read_only']:raise ValueError('清理执行权限已变化')
            payload=task['payload'];plan=self.preview(payload['backup_id'],payload['sha256'],task_id)
            if not plan['eligible'] or plan['plan_sha256']!=payload['plan_sha256']:raise ValueError('执行时清理预览或引用已变化')
            plan['checked_at']=payload['checked_at']
            name=plan['backup_id']+'.sparkbackup';stage='.retiring-'+task_id+'.sparkbackup'
            with ArchiveDirectory(self.root) as directory,publication_lock(directory.path):
                if not self.store.prepare(task_id,plan,authority):return
                directory.verify_named(name,plan['file_identity'])
                if directory.exists(stage):raise ValueError('清理暂存已存在，不能覆盖')
                self.store.check_locks(task_id)
                current=authority(task['actor'])
                if current['role']!='admin' or current['read_only'] or not 0<=time.time()-payload['checked_at']<=120:raise ValueError('最后清理确认已过期或权限变化')
                directory.verify_named(plan['retained_backup_id']+'.sparkbackup',plan['retained_backup']['file_identity'])
                directory.verify_named(name,plan['file_identity']);os.rename(name,stage,src_dir_fd=directory.fd,dst_dir_fd=directory.fd);directory.sync()
                actual=directory.inspect(stage,plan['sha256'])
                if actual[:4]!=plan['file_identity'][:4]:raise ValueError('清理暂存不属于原文件')
                self.store.check_locks(task_id)
                current=authority(task['actor'])
                if current['role']!='admin' or current['read_only'] or not 0<=time.time()-payload['checked_at']<=120:raise ValueError('删除前清理权限或确认过期')
                directory.verify_named(plan['retained_backup_id']+'.sparkbackup',plan['retained_backup']['file_identity'])
                directory.verify_named(stage,actual);os.unlink(stage,dir_fd=directory.fd);directory.sync();self.store.finish(task_id)
        except (OSError,ValueError):self.settle(task_id)
