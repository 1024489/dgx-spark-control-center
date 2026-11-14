"""入口历史升级在单实例锁下原子完成，中断不得损失任务和引用。"""
import fcntl
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from controller.backups import table_summary
from controller.store import TaskStore


LEGACY='''CREATE TABLE ingress_origins(migration_id TEXT PRIMARY KEY,node_id TEXT NOT NULL,generation TEXT NOT NULL,
 spec TEXT NOT NULL,last_revision INTEGER NOT NULL,node_plan_sha256 TEXT,UNIQUE(node_id,generation));'''


class IngressSchemaTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='ingress-schema-',dir='/private/tmp');self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.path=self.root/'control.sqlite'
        self.lock=(self.root/'daemon.lock').open('a');os.chmod(self.lock.name,0o600);self.addCleanup(self.lock.close)
        fcntl.flock(self.lock,fcntl.LOCK_EX|fcntl.LOCK_NB)

    def legacy(self):
        store=TaskStore(self.path);task=store.submit('原管理员','原幂等键','migrate_ingress',dict(original=True))
        with store.connect(write=True) as db:
            db.execute(LEGACY)
            db.execute('INSERT INTO ingress_origins VALUES (?,?,?,?,?,?)',('a'*32,'head','generation', '{"原来源":true}',7,None))
            db.execute('CREATE TABLE ingress_tasks(task_id TEXT PRIMARY KEY REFERENCES tasks(id),migration_id TEXT NOT NULL REFERENCES ingress_origins(migration_id))')
            db.execute('INSERT INTO ingress_tasks VALUES (?,?)',(task['id'],'a'*32))
            db.execute('CREATE TABLE saved_reference(origin TEXT REFERENCES ingress_origins(migration_id),bytes BLOB)')
            db.execute('INSERT INTO saved_reference VALUES (?,?)',('a'*32,b'\x00\xff'))
            db.execute('INSERT INTO cancel_requests VALUES (?,?)',(task['id'],123.5))
            db.execute('INSERT INTO resource_locks VALUES (?,?)',('node:head',task['id']))
            db.execute("UPDATE tasks SET status='needs_attention' WHERE id=?",(task['id'],))
        return task

    def summary(self):
        with sqlite3.connect(self.path) as db:return table_summary(db)

    def upgrade(self):
        from controller.ingress_schema import upgrade_locked
        return upgrade_locked(self.root,self.lock)

    def test_upgrade_preserves_every_old_row_reference_cancel_and_lock(self):
        task=self.legacy();before=self.summary();self.upgrade()
        after=self.summary();self.assertEqual({name:after[name] for name in before},before)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT * FROM ingress_origin_slots').fetchall(),[('head','generation','a'*32)])
            self.assertEqual(db.execute('SELECT * FROM ingress_origin_schema').fetchall(),[(1,2)])
            self.assertIn('REFERENCES ingress_origins',db.execute("SELECT sql FROM sqlite_master WHERE name='saved_reference'").fetchone()[0])
            self.assertEqual(db.execute('SELECT status FROM tasks WHERE id=?',(task['id'],)).fetchone()[0],'needs_attention')
            db.execute('INSERT INTO ingress_origins VALUES (?,?,?,?,?,NULL)',('b'*32,'head','generation','{}',7))
        self.upgrade()
        from controller.ingress_tasks import IngressStore
        self.assertEqual(IngressStore(self.path).origin('head','generation')['migration_id'],'a'*32)

    def test_legacy_direct_store_refuses_without_creating_other_schema(self):
        self.legacy();before=self.summary()
        from controller.ingress_tasks import IngressStore
        with self.assertRaisesRegex(ValueError,'离线|升级'):IngressStore(self.path)
        self.assertEqual(self.summary(),before)

    def test_repeat_upgrade_does_not_select_largest_revision_or_repair_missing_slot(self):
        self.legacy();self.upgrade();before=self.summary();self.upgrade();self.assertEqual(self.summary(),before)
        with sqlite3.connect(self.path) as db:db.execute('DELETE FROM ingress_origin_slots')
        before=self.summary()
        with self.assertRaisesRegex(ValueError,'槽位|结构'):self.upgrade()
        self.assertEqual(self.summary(),before)

    def test_unknown_structure_and_leftover_table_are_rejected_unchanged(self):
        self.legacy()
        for statement in ('CREATE TABLE ingress_origins_next(x)','ALTER TABLE ingress_origins ADD COLUMN extra TEXT'):
            with sqlite3.connect(self.path) as db:db.execute(statement)
            before=self.summary()
            with self.subTest(statement=statement),self.assertRaises(ValueError):self.upgrade()
            self.assertEqual(self.summary(),before)
            if statement.startswith('CREATE'):
                with sqlite3.connect(self.path) as db:db.execute('DROP TABLE ingress_origins_next')

    def test_offline_restore_marker_and_unsafe_database_refuse_before_write(self):
        self.legacy();before=self.path.read_bytes();marker=self.root/'RESTORE_OFFLINE.json'
        marker.symlink_to('不存在')
        with self.assertRaisesRegex(ValueError,'离线'):self.upgrade()
        self.assertEqual(self.path.read_bytes(),before);marker.unlink()
        self.path.chmod(0o644)
        with self.assertRaises(ValueError):self.upgrade()
        self.assertEqual(self.path.read_bytes(),before)

    def test_other_instance_cannot_upgrade_while_lock_held(self):
        self.legacy();before=self.path.read_bytes();project=Path(__file__).resolve().parents[1]
        code='import sys\nsys.path.insert(0,'+repr(str(project))+')\nfrom pathlib import Path\nfrom controller.ingress_schema import upgrade_locked\nroot=Path('+repr(str(self.root))+')\nwith (root/"daemon.lock").open("a") as lock: upgrade_locked(root,lock)\n'
        result=subprocess.run([sys.executable,'-I','-B','-c',code],capture_output=True,text=True,timeout=5)
        self.assertNotEqual(result.returncode,0);self.assertIn('单实例',result.stderr);self.assertEqual(self.path.read_bytes(),before)

    def test_actual_process_exit_at_each_rebuild_step_keeps_original_or_complete_schema(self):
        self.legacy();before=self.summary();project=Path(__file__).resolve().parents[1]
        self.lock.close()
        stages=('CREATE TABLE ingress_origins_next','INSERT INTO ingress_origins_next','DROP TABLE ingress_origins',
                'ALTER TABLE ingress_origins_next','CREATE TABLE ingress_origin_slots','INSERT INTO ingress_origin_slots',
                'PRAGMA foreign_keys=ON')
        for stage in stages:
            code='import sys,os\nsys.path.insert(0,'+repr(str(project))+')\nfrom pathlib import Path\nimport controller.ingress_schema as schema\nroot=Path('+repr(str(self.root))+')\noriginal=schema.sqlite3.connect\ndef connect(*args,**kwargs):\n db=original(*args,**kwargs)\n db.set_trace_callback(lambda sql: os._exit(42) if sql.startswith('+repr(stage)+') else None)\n return db\nschema.sqlite3.connect=connect\nwith (root/"daemon.lock").open("a") as lock:schema.upgrade_locked(root,lock)\n'
            result=subprocess.run([sys.executable,'-I','-B','-c',code],capture_output=True,text=True,timeout=8)
            with self.subTest(stage=stage):
                self.assertEqual(result.returncode,42,result.stderr)
                after=self.summary();self.assertEqual({name:after[name] for name in before},before)
                with sqlite3.connect(self.path) as db:
                    names={row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    self.assertNotIn('ingress_origins_next',names)
                    self.assertEqual('ingress_origin_slots' in names,stage=='PRAGMA foreign_keys=ON')
        self.lock=(self.root/'daemon.lock').open('a');self.addCleanup(self.lock.close);self.upgrade()
        self.assertEqual(self.summary()['tasks'],before['tasks'])

    def test_fresh_store_creates_slots_atomically_and_uses_slot_in_all_current_queries(self):
        from controller.ingress_tasks import IngressStore
        store=IngressStore(self.path)
        with store.connect() as db:
            self.assertEqual(db.execute('SELECT * FROM ingress_origin_schema').fetchall()[0][1],2)
            self.assertEqual(db.execute('SELECT * FROM ingress_origin_slots').fetchall(),[])
        # 真实原有任务测试负责首次提交和后续预览；此处核槽位表的关联约束。
        with store.connect(write=True) as db:
            db.execute('INSERT INTO ingress_origins VALUES (?,?,?,?,?,NULL)',('a'*32,'head','generation','{}',0))
            db.execute('INSERT INTO ingress_origin_slots VALUES (?,?,?)',('head','generation','a'*32))
            db.execute('INSERT INTO ingress_origins VALUES (?,?,?,?,?,NULL)',('b'*32,'head','generation','{}',99))
        self.assertEqual(store.origin('head','generation')['migration_id'],'a'*32)

    def test_reserved_view_names_refuse_before_factory_or_base_store_schema_writes(self):
        from controller.daemon import ControllerServer
        from controller.ingress_tasks import IngressStore
        TaskStore(self.path)
        for name in ('ingress_origins','ingress_origin_slots','ingress_origin_schema','ingress_origins_next'):
            with sqlite3.connect(self.path) as db:db.execute('CREATE VIEW '+name+' AS SELECT 1 AS protected')
            before=self.path.read_bytes();calls=[]
            with self.subTest(name=name):
                with self.assertRaises(ValueError):self.upgrade()
                with self.assertRaises(ValueError):IngressStore(self.path)
                self.lock.close()
                with self.assertRaises(ValueError):ControllerServer(self.root,service_factory=lambda:calls.append('unexpected'))
                self.assertFalse(calls);self.assertEqual(self.path.read_bytes(),before)
                self.lock=(self.root/'daemon.lock').open('a');self.addCleanup(self.lock.close)
                with sqlite3.connect(self.path) as db:db.execute('DROP VIEW '+name)

    def test_relative_root_works_for_fresh_and_already_upgraded_real_main(self):
        import signal
        import time
        from controller.daemon import rpc_exchange
        project=Path(__file__).resolve().parents[1]
        code='import sys\nsys.path.insert(0,'+repr(str(project))+')\nfrom controller.daemon import main\nsys.argv=["relative-main","--data-dir","./state"]\nmain()\n'
        for stage in ('fresh','reopen'):
            child=subprocess.Popen([sys.executable,'-I','-B','-c',code],cwd=self.root,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
            try:
                socket=self.root/'state/control.sock';deadline=time.monotonic()+5
                while not socket.exists() and child.poll() is None and time.monotonic()<deadline:time.sleep(.01)
                self.assertTrue(socket.exists(),stage)
                value=rpc_exchange(socket,dict(version=1,id='relative',method='system.capabilities',params={}))
                self.assertTrue(value['ok'])
            finally:
                if child.poll() is None:child.send_signal(signal.SIGTERM)
                try:out,err=child.communicate(timeout=8)
                except subprocess.TimeoutExpired:child.kill();child.communicate(timeout=5);self.fail('相对目录服务未退出')
            self.assertEqual(child.returncode,0,err.decode());self.assertFalse(socket.exists())

    def test_missing_origins_with_old_history_references_is_not_a_fresh_database(self):
        self.legacy()
        with sqlite3.connect(self.path) as db:db.execute('DROP TABLE ingress_origins')
        before=self.path.read_bytes()
        with self.assertRaisesRegex(ValueError,'缺损|残缺'):self.upgrade()
        from controller.ingress_tasks import IngressStore
        with self.assertRaises(ValueError):IngressStore(self.path)
        self.assertEqual(self.path.read_bytes(),before)

    def test_even_empty_or_view_child_object_cannot_initialize_missing_origin_domain(self):
        TaskStore(self.path)
        for sql,drop in (('CREATE TABLE ingress_tasks(task_id TEXT)','DROP TABLE ingress_tasks'),('CREATE VIEW ingress_recovery_previews AS SELECT 1 AS id','DROP VIEW ingress_recovery_previews')):
            with sqlite3.connect(self.path) as db:db.execute(sql)
            before=self.path.read_bytes()
            with self.subTest(sql=sql),self.assertRaisesRegex(ValueError,'缺损|残缺'):self.upgrade()
            self.assertEqual(self.path.read_bytes(),before)
            with sqlite3.connect(self.path) as db:db.execute(drop)

    def test_sqlite_case_insensitive_child_names_cannot_bypass_missing_domain_guard(self):
        TaskStore(self.path)
        for sql,drop in (('CREATE TABLE INGRESS_TASKS(task_id TEXT)','DROP TABLE INGRESS_TASKS'),('CREATE VIEW INGRESS_RECOVERIES AS SELECT 1 AS id','DROP VIEW INGRESS_RECOVERIES')):
            with sqlite3.connect(self.path) as db:db.execute(sql)
            before=self.path.read_bytes()
            try:
                with self.subTest(sql=sql),self.assertRaisesRegex(ValueError,'缺损|残缺'):self.upgrade()
                self.assertEqual(self.path.read_bytes(),before)
            finally:
                with sqlite3.connect(self.path) as db:db.execute(drop)


if __name__=='__main__':unittest.main()
