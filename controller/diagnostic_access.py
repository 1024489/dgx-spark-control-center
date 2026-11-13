"""诊断结果交付前持久记账；不复制原结果、文件路径或凭据。"""
import hashlib
import json
import math
import time

from core.database import Database, canonical


SCHEMA = '''
CREATE TABLE IF NOT EXISTS diagnostic_access(
 seq INTEGER PRIMARY KEY AUTOINCREMENT,actor TEXT NOT NULL,role TEXT NOT NULL,
 operation TEXT NOT NULL,task_id TEXT NOT NULL REFERENCES tasks(id),at REAL NOT NULL,
 content_sha256 TEXT NOT NULL);
'''


class DiagnosticAccessStore(Database):
    def __init__(self, path):
        super().__init__(path, SCHEMA)

    def release_result(self, actor, role, task_id):
        if not isinstance(actor, str) or not 1 <= len(actor) <= 200 or any(ord(c) < 32 for c in actor):
            raise ValueError('诊断访问身份无效')
        if role not in ('admin', 'operator', 'viewer'):
            raise ValueError('诊断访问角色无效')
        at = time.time()
        if not math.isfinite(at) or not 0 <= at <= 253402300799:
            raise ValueError('诊断访问时间无效')
        # 同一事务读取原结果并记账，提交失败时不向调用者交付结果。
        with self.connect(write=True) as db:
            task = db.execute('SELECT action FROM tasks WHERE id=?', (task_id,)).fetchone()
            if task is None or task['action'] != 'inspect':
                raise ValueError('原任务不是诊断采集')
            result = {row['name']: json.loads(row['payload']) for row in db.execute(
                'SELECT name,payload FROM task_checkpoints WHERE task_id=?', (task_id,))}
            content = hashlib.sha256(canonical(result).encode()).hexdigest()
            db.execute('INSERT INTO diagnostic_access(actor,role,operation,task_id,at,content_sha256) VALUES (?,?,?,?,?,?)',
                       (actor, role, 'result_read', task_id, at, content))
        return result

    def list(self, limit=100, before=None):
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError('诊断审计条数超出范围')
        if before is not None and (type(before) is not int or not 1 <= before <= 2 ** 63 - 1):
            raise ValueError('诊断审计游标无效')
        with self.connect() as db:
            if before is None:
                rows = db.execute('SELECT * FROM diagnostic_access ORDER BY seq DESC LIMIT ?', (limit + 1,)).fetchall()
            else:
                rows = db.execute('SELECT * FROM diagnostic_access WHERE seq<? ORDER BY seq DESC LIMIT ?',
                                  (before, limit + 1)).fetchall()
        items = [dict(row) for row in rows[:limit]]
        return {'schema_version': 1, 'items': items,
                'next_before': items[-1]['seq'] if len(rows) > limit else None}
