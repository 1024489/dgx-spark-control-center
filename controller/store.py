"""任务持久化及资源互斥；待核查任务保留锁防止重复破坏性操作。"""
import json
import time
import uuid
from core.database import Database, canonical
from core.modes import SCHEMA as MODE_SCHEMA

SCHEMA = '''
CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY,actor TEXT NOT NULL,idem_key TEXT NOT NULL,
 action TEXT NOT NULL,payload TEXT NOT NULL,status TEXT NOT NULL,created_at REAL NOT NULL,
 UNIQUE(actor,idem_key));
CREATE TABLE IF NOT EXISTS task_events(task_id TEXT NOT NULL REFERENCES tasks(id),seq INTEGER NOT NULL,
 status TEXT NOT NULL,message TEXT NOT NULL,at REAL NOT NULL,PRIMARY KEY(task_id,seq));
CREATE TABLE IF NOT EXISTS resource_locks(resource TEXT PRIMARY KEY,task_id TEXT NOT NULL REFERENCES tasks(id));
CREATE TABLE IF NOT EXISTS task_checkpoints(task_id TEXT NOT NULL REFERENCES tasks(id),name TEXT NOT NULL,
 payload TEXT NOT NULL,PRIMARY KEY(task_id,name));
CREATE TABLE IF NOT EXISTS cancel_requests(task_id TEXT PRIMARY KEY REFERENCES tasks(id),at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS submission_withdrawals(actor TEXT NOT NULL,idem_key TEXT NOT NULL,
 action TEXT NOT NULL,payload TEXT NOT NULL,at REAL NOT NULL,PRIMARY KEY(actor,idem_key));
'''
TRANSITIONS = {
    'queued': {'cancelled', 'failed'},
    'checking': {'running', 'waiting_drain', 'failed', 'needs_attention'},
    'waiting_drain': {'running', 'failed', 'needs_attention', 'rolling_back'},
    'running': {'verifying', 'rolling_back', 'needs_attention'},
    'verifying': {'succeeded', 'rolling_back', 'needs_attention'},
    'rolling_back': {'rolled_back', 'needs_attention'},
    'needs_attention': {'verifying', 'rolling_back'},
}
TERMINAL = {'succeeded', 'cancelled', 'failed', 'rolled_back'}


class TaskStore(Database):
    def __init__(self, path):
        super().__init__(path, MODE_SCHEMA + SCHEMA)

    @staticmethod
    def _event(db, task_id, status, message):
        seq = db.execute('SELECT COALESCE(MAX(seq),0)+1 FROM task_events WHERE task_id=?', (task_id,)).fetchone()[0]
        db.execute('INSERT INTO task_events VALUES (?,?,?,?,?)', (task_id, seq, status, message, time.time()))

    @staticmethod
    def reject_recovery_key(db, actor, key):
        # 早期独立TaskStore尚未创建运行时表；正式任务写入与恢复共享编号空间。
        from .ingress_schema import has_completion_archive
        if has_completion_archive(db) and db.execute('SELECT 1 FROM maintenance_completion_archives WHERE actor=? AND request_key=?',(actor,key)).fetchone():raise ValueError('幂等键已被封存的原收尾使用')
        for table in ('runtime_recovery_requests','model_recovery_requests','maintenance_completion_intents'):
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(table,)).fetchone() and db.execute('SELECT 1 FROM '+table+' WHERE actor=? AND request_key=?',(actor,key)).fetchone():raise ValueError('幂等键已被原隔离恢复请求使用')

    def submit(self, actor, key, action, payload):
        if not all(isinstance(v, str) and 0 < len(v) <= 200 for v in (actor, key, action)):
            raise ValueError('任务身份、幂等键或动作无效')
        encoded = canonical(payload)
        with self.connect(write=True) as db:
            self.reject_recovery_key(db, actor, key)
            prior = db.execute('SELECT * FROM tasks WHERE actor=? AND idem_key=?', (actor, key)).fetchone()
            if prior:
                if prior['action'] != action or prior['payload'] != encoded:
                    raise ValueError('幂等键已被不同请求使用')
                task_id = prior['id']
            else:
                blocked = db.execute('SELECT action,payload FROM submission_withdrawals WHERE actor=? AND idem_key=?', (actor, key)).fetchone()
                if blocked is not None:
                    if blocked['action'] != action or blocked['payload'] != encoded: raise ValueError('幂等键已被不同请求使用')
                    raise ValueError('本次提交已撤销，请重新检查后创建新请求')
                task_id = uuid.uuid4().hex
                if action=='verify_backup' and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='storage_removals'").fetchone():
                    if db.execute("SELECT 1 FROM storage_removals WHERE backup_id=? AND phase IN ('prepared','removed')",(payload.get('backup_id'),)).fetchone():raise ValueError('原备份正在清理或已经移除，核验未受理')
                if action == 'apply_mode':
                    if not isinstance(payload, dict) or type(payload.get('revision')) is not int:
                        raise ValueError('模式修订参数无效')
                    mode_id, revision = payload.get('mode_id'), payload['revision']
                    if not db.execute('SELECT 1 FROM mode_revisions WHERE mode_id=? AND revision=?',
                                      (mode_id, revision)).fetchone():
                        raise ValueError('模式修订不存在，任务未受理')
                    db.execute('INSERT INTO mode_refs VALUES (?,?,?,?)',
                               (mode_id, revision, 'task', task_id))
                db.execute('INSERT INTO tasks VALUES (?,?,?,?,?,?,?)', (task_id, actor, key, action, encoded, 'queued', time.time()))
                self._event(db, task_id, 'queued', '任务已持久受理')
        return self.get(task_id)

    def get(self, task_id):
        with self.connect() as db:
            row = db.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
            if row is None:
                raise ValueError('任务不存在')
            result = dict(row); result['payload'] = json.loads(result['payload'])
            return result

    def find(self, actor, key):
        with self.connect() as db:
            row = db.execute('SELECT * FROM tasks WHERE actor=? AND idem_key=?', (actor, key)).fetchone()
            if row is None: return None
            result = dict(row); result['payload'] = json.loads(result['payload'])
            return result

    def withdraw(self, actor, key, action, payload, *, before_write=None):
        if not all(isinstance(value, str) and 0 < len(value) <= 200 for value in (actor, key, action)):
            raise ValueError('请求身份、幂等键或动作无效')
        encoded = canonical(payload)
        with self.connect(write=True,exclusive=before_write is not None) as db:
            if before_write is not None:before_write()
            self.reject_recovery_key(db, actor, key)
            task = db.execute('SELECT * FROM tasks WHERE actor=? AND idem_key=?', (actor, key)).fetchone()
            if task is not None:
                if task['action'] != action or task['payload'] != encoded: raise ValueError('幂等键已被不同请求使用')
                result = dict(task); result['payload'] = json.loads(result['payload'])
                return {'withdrawn': False, 'task': result}
            prior = db.execute('SELECT action,payload FROM submission_withdrawals WHERE actor=? AND idem_key=?', (actor, key)).fetchone()
            if prior is not None:
                if prior['action'] != action or prior['payload'] != encoded: raise ValueError('幂等键已被不同请求使用')
            else:
                db.execute('INSERT INTO submission_withdrawals VALUES (?,?,?,?,?)', (actor, key, action, encoded, time.time()))
            return {'withdrawn': True, 'task': None}

    def list(self, limit=100, status=None, after=None, *, summary=False, exclude_actions=()):
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError('任务条数超出范围')
        if not isinstance(exclude_actions,(tuple,list)) or len(exclude_actions)>32 or any(not isinstance(action,str) for action in exclude_actions):raise ValueError('任务可见动作范围无效')
        visibility=' AND action NOT IN ('+','.join('?' for action in exclude_actions)+')' if exclude_actions else ''
        with self.connect() as db:
            if status is None:
                rows = db.execute('SELECT id FROM tasks WHERE 1=1'+visibility+' ORDER BY created_at DESC,id DESC LIMIT ?', (*exclude_actions,limit)).fetchall()
            elif after is None:
                rows = db.execute('SELECT id FROM tasks WHERE status=?'+visibility+' ORDER BY created_at,id LIMIT ?', (status,*exclude_actions,limit)).fetchall()
            else:
                rows = db.execute('SELECT id FROM tasks WHERE status=? AND (created_at,id)>(?,?)'+visibility+' ORDER BY created_at,id LIMIT ?',
                                  (status,after[0],after[1],*exclude_actions,limit)).fetchall()
        result=[]
        for row in rows:
            task=self.get(row['id'])
            if summary and task['action']=='download_model' and isinstance(task['payload'],dict):
                manifest=task['payload'].pop('manifest',None)
                if isinstance(manifest,dict):task['payload']['manifest_summary']={'source_revision':manifest.get('source_revision'),'file_count':len(manifest['files']) if isinstance(manifest.get('files'),list) else None}
            result.append(task)
        return result

    def events(self, task_id, after=0):
        with self.connect() as db:
            return [dict(row) for row in db.execute('SELECT seq,status,message,at FROM task_events WHERE task_id=? AND seq>? ORDER BY seq', (task_id, after))]

    def claim(self, task_id, resources):
        if not resources or not all(isinstance(r, str) and r for r in resources):
            raise ValueError('资源锁不能为空')
        with self.connect(write=True) as db:
            row = db.execute('SELECT status FROM tasks WHERE id=?', (task_id,)).fetchone()
            if row is None or row['status'] != 'queued':
                raise ValueError('任务不在可执行状态')
            for resource in sorted(set(resources)):
                if db.execute('SELECT 1 FROM resource_locks WHERE resource=?', (resource,)).fetchone():
                    raise ValueError('资源操作冲突：' + resource)
            db.executemany('INSERT INTO resource_locks VALUES (?,?)', [(r, task_id) for r in sorted(set(resources))])
            db.execute('UPDATE tasks SET status=? WHERE id=?', ('checking', task_id))
            self._event(db, task_id, 'checking', '已取得资源锁，开始检查')

    @staticmethod
    def require_completion_settled(db,task_id):
        """原收尾发送结果未确认时，保留父任务状态和资源锁。"""
        table=db.execute("SELECT type FROM sqlite_master WHERE lower(name)='maintenance_completion_intents'").fetchone()
        if table is None:return
        if table['type']!='table':raise ValueError('原收尾意图数据格式无效')
        from .power_transport import REFERENCES, checked_completion
        if db.execute("SELECT 1 FROM maintenance_completion_intents WHERE parent_task_id=? AND (status NOT IN ('accepted','sending') OR status IS NULL) LIMIT 1",(task_id,)).fetchone():raise ValueError('原电源收尾状态未知，保留维护任务与资源锁')
        for row in db.execute("SELECT id,node_id,request FROM maintenance_completion_intents WHERE parent_task_id=? AND status='sending'",(task_id,)):
            marker=db.execute('SELECT payload FROM task_checkpoints WHERE task_id=? AND name=?',(task_id,'maintenance-completion:'+row['node_id'])).fetchone()
            original=db.execute('SELECT payload FROM task_checkpoints WHERE task_id=? AND name=?',(task_id,'maintenance-intent:'+row['node_id'])).fetchone()
            try:
                if marker is None or original is None:raise ValueError('收尾回执或原电源意图缺失')
                request=json.loads(row['request']);params=request['params'];initial=json.loads(original['payload'])['request']['params']
                if not isinstance(request,dict) or set(request)!={'version','id','method','params'} or type(request['version']) is not int or request['version']!=1 or request['id']!=row['id'] or request['method']!='power.complete' or not isinstance(params,dict) or set(params)!=REFERENCES|{'recovery_id','recovery_boot'} or params.get('recovery_id')!=row['id'] or params.get('task_id')!=task_id or params.get('node_id')!=row['node_id']:raise ValueError('原收尾请求身份不符')
                checked_completion(json.loads(marker['payload']),initial,params)
            except (ValueError,TypeError,KeyError,AttributeError) as error:
                raise ValueError('原电源收尾结果待确认，保留维护任务与资源锁') from error

    def transition(self, task_id, status, message):
        with self.connect(write=True) as db:
            self.require_completion_settled(db,task_id)
            row = db.execute('SELECT status FROM tasks WHERE id=?', (task_id,)).fetchone()
            if row is None or status not in TRANSITIONS.get(row['status'], set()):
                raise ValueError('不允许的任务状态迁移')
            db.execute('UPDATE tasks SET status=? WHERE id=?', (status, task_id))
            self._event(db, task_id, status, message)
            if status in TERMINAL:
                db.execute('DELETE FROM resource_locks WHERE task_id=?', (task_id,))

    def progress(self, task_id, message):
        with self.connect(write=True) as db:
            row = db.execute('SELECT status FROM tasks WHERE id=?', (task_id,)).fetchone()
            if row is None or row['status'] not in ('checking', 'waiting_drain', 'running', 'verifying', 'rolling_back'):
                raise ValueError('任务不在可记录执行进度的阶段')
            self._event(db, task_id, row['status'], message)

    def reconcile_interrupted(self):
        with self.connect(write=True) as db:
            rows = db.execute("SELECT id,action FROM tasks WHERE status IN ('checking','waiting_drain','running','verifying','rolling_back') OR (action IN ('inspect','assess_recipe') AND status='needs_attention')").fetchall()
            for row in rows:
                if row['action'] in ('inspect','assess_recipe'):
                    db.execute("UPDATE tasks SET status='failed' WHERE id=?", (row['id'],))
                    db.execute('DELETE FROM resource_locks WHERE task_id=?', (row['id'],))
                    self._event(db, row['id'], 'failed', '只读诊断中断，未重新执行，可新建诊断任务')
                else:
                    db.execute("UPDATE tasks SET status='needs_attention' WHERE id=?", (row['id'],))
                    self._event(db, row['id'], 'needs_attention', '协调服务中断，需要核对实际状态；未重新执行')
            return [row['id'] for row in rows]

    def fail_inspection(self, task_id):
        with self.connect(write=True) as db:
            row = db.execute('SELECT action,status FROM tasks WHERE id=?', (task_id,)).fetchone()
            if row is None or row['action'] not in ('inspect','assess_recipe') or row['status'] not in ('checking', 'running', 'verifying', 'needs_attention'):
                raise ValueError('只允许结束已停止的只读诊断任务')
            db.execute("UPDATE tasks SET status='failed' WHERE id=?", (task_id,))
            db.execute('DELETE FROM resource_locks WHERE task_id=?', (task_id,))
            self._event(db, task_id, 'failed', '只读诊断未完成，无设备变更，可重新提交')

    def mark_unfinished_write(self, task_id):
        with self.connect(write=True) as db:
            row = db.execute('SELECT action,status FROM tasks WHERE id=?', (task_id,)).fetchone()
            if row is not None and row['action'] in ('verify_recipe_runtime','verify_recipe_model') and row['status']=='queued':
                db.execute("UPDATE tasks SET status='failed' WHERE id=?",(task_id,)); self._event(db,task_id,'failed','隔离工作线程未能开始，未发送节点动作')
            elif row is not None and row['action'] in ('apply_mode','verify_recipe_runtime','verify_recipe_model') and row['status'] in ('checking', 'waiting_drain', 'running', 'verifying', 'rolling_back'):
                db.execute("UPDATE tasks SET status='needs_attention' WHERE id=?", (task_id,))
                self._event(db, task_id, 'needs_attention', '写入工作线程异常停止，保留锁和回执，需要核对实际状态；未重新执行')

    def checkpoint(self, task_id, name, payload):
        with self.connect(write=True) as db:
            db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)', (task_id, name, canonical(payload)))

    def record_node_intent(self, task_id, action_id, request):
        with self.connect(write=True) as db:
            task = db.execute('SELECT action,status FROM tasks WHERE id=?', (task_id,)).fetchone()
            lock = db.execute('SELECT task_id FROM resource_locks WHERE resource=?', ('entry:managed',)).fetchone()
            if task is None or task['action'] != 'apply_mode' or task['status'] not in ('waiting_drain', 'running', 'verifying', 'rolling_back') or lock is None or lock['task_id'] != task_id:
                raise ValueError('节点动作必须属于持有入口锁的活动模式任务')
            if request.get('params', {}).get('task_id') != task_id or request['params'].get('action_id') != action_id:
                raise ValueError('节点动作意图与任务不匹配')
            db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)', (task_id, 'node-intent:' + action_id, canonical(request)))

    def checkpoints(self, task_id, *, exclude_prefix=None):
        with self.connect() as db:
            if exclude_prefix is None:
                rows=db.execute('SELECT name,payload FROM task_checkpoints WHERE task_id=?', (task_id,))
            else:
                rows=db.execute('SELECT name,payload FROM task_checkpoints WHERE task_id=? AND substr(name,1,?)!=?', (task_id,len(exclude_prefix),exclude_prefix))
            return {row['name']:json.loads(row['payload']) for row in rows}

    def fail_if_queued(self, task_id, message):
        with self.connect(write=True) as db:
            if db.execute("UPDATE tasks SET status='failed' WHERE id=? AND status='queued'", (task_id,)).rowcount:
                self._event(db, task_id, 'failed', message)
                return True
            return False

    def request_cancel(self, task_id):
        with self.connect(write=True) as db:
            row = db.execute('SELECT action,status FROM tasks WHERE id=?', (task_id,)).fetchone()
            file_check = row is not None and row['action'] == 'verify_model_files'
            assessment = row is not None and row['action'] == 'assess_recipe'
            allowed = ('queued', 'checking', 'waiting_drain') + (('running', 'verifying', 'needs_attention') if file_check or assessment else ())
            if row is None or row['status'] not in allowed:
                raise ValueError('当前阶段不能取消')
            if row['status'] == 'queued':
                db.execute("UPDATE tasks SET status='cancelled' WHERE id=?", (task_id,))
                self._event(db, task_id, 'cancelled', '执行前取消')
            else:
                db.execute('INSERT OR IGNORE INTO cancel_requests VALUES (?,?)', (task_id, time.time()))
                self._event(db, task_id, row['status'], '已请求取消，等待当前节点证据读取结束' if assessment else '已请求取消，等待当前文件读取结束' if file_check else '已请求取消，等待入口恢复后完成')

    def begin_running(self, task_id):
        with self.connect(write=True) as db:
            row = db.execute('SELECT status FROM tasks WHERE id=?', (task_id,)).fetchone()
            if row is None or row['status'] != 'waiting_drain':
                raise ValueError('任务不在排空阶段')
            if db.execute('SELECT 1 FROM cancel_requests WHERE task_id=?', (task_id,)).fetchone():
                return False
            db.execute("UPDATE tasks SET status='running' WHERE id=?", (task_id,))
            self._event(db, task_id, 'running', '任务已排空，按依赖执行变更')
            return True

    def cancel_requested(self, task_id):
        with self.connect() as db:
            return db.execute('SELECT 1 FROM cancel_requests WHERE task_id=?', (task_id,)).fetchone() is not None

    def finish_cancel(self, task_id):
        """仅由持锁执行器在入口恢复成功的安全点调用。"""
        with self.connect(write=True) as db:
            row = db.execute('SELECT status FROM tasks WHERE id=?', (task_id,)).fetchone()
            if row is None or row['status'] not in ('checking', 'waiting_drain', 'rolling_back'):
                raise ValueError('任务不能完成取消')
            if not db.execute('SELECT 1 FROM cancel_requests WHERE task_id=?', (task_id,)).fetchone():
                raise ValueError('任务没有取消请求')
            db.execute("UPDATE tasks SET status='cancelled' WHERE id=?", (task_id,))
            db.execute('DELETE FROM resource_locks WHERE task_id=?', (task_id,))
            self._event(db, task_id, 'cancelled', '入口已恢复，任务安全取消')
