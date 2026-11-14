"""新入口数据库已提交后，安装失败不能回到不兼容的旧组件。"""
import json
import fcntl
import os
import sqlite3
import subprocess
import unittest
from unittest.mock import patch

from controller.ingress_tasks import IngressStore
import test_install as fixture


class InstallIngressSchemaTests(unittest.TestCase):
    def setUp(self):
        self.f=fixture.InstallTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.home=self.f.home;self.current=self.home/'.local/share/sparkmanager/current'
        self.database=self.home/'.local/state/sparkmanager/control.sqlite'

    def bundle(self,version):
        value=fixture.payload();value['version']=version;return value

    def create_new_database(self):
        IngressStore(self.database)

    def failing_start(self,*,stop_fails=False):
        def run(args,**kwargs):
            if 'enable' in args:self.create_new_database();self.committed=self.database.read_bytes()
            if args[-1].endswith('spark_rpc.py'):
                return subprocess.CompletedProcess(args,0,json.dumps(dict(version=1,id='installation-check',ok=True,result=dict(component_digest='错误组件'))),'')
            if stop_fails and 'stop' in args:raise subprocess.CalledProcessError(1,args)
            return self.f.run_command(args,**kwargs)
        return run

    def test_existing_format2_rejects_old_bundle_before_release_or_service_writes(self):
        self.create_new_database();before=self.database.read_bytes()
        with self.assertRaisesRegex(ValueError,'格式|兼容'):fixture.installer.install_bundle(self.bundle('0.50.0'),self.home,self.f.run_command)
        self.assertEqual(self.database.read_bytes(),before);self.assertEqual(self.f.calls,[])
        self.assertFalse((self.home/'.local/share/sparkmanager').exists())

    def test_failure_after_format_commit_keeps_new_entry_instead_of_old_050(self):
        fixture.installer.install_bundle(self.bundle('0.50.0'),self.home,self.f.run_command);previous=self.current.readlink()
        with self.assertRaisesRegex(RuntimeError,'保留|兼容'):fixture.installer.install_bundle(self.bundle('0.51.0'),self.home,self.failing_start())
        self.assertNotEqual(self.current.readlink(),previous);self.assertTrue(str(self.current.readlink()).startswith('releases/0.51.0-'))
        self.assertEqual(self.database.read_bytes(),self.committed)
        self.assertTrue((self.home/'.config/systemd/user/spark-manager.service').exists())
        self.assertTrue(any('disable' in args for args in self.f.calls))

    def test_first_install_failure_after_format_commit_keeps_recoverable_candidate(self):
        with self.assertRaisesRegex(RuntimeError,'保留|兼容'):fixture.installer.install_bundle(self.bundle('0.51.0'),self.home,self.failing_start())
        self.assertTrue(self.current.exists());self.assertEqual(self.database.read_bytes(),self.committed)

    def test_failure_can_restore_previous_component_when_it_supports_same_format(self):
        self.create_new_database();fixture.installer.install_bundle(self.bundle('0.51.0'),self.home,self.f.run_command)
        previous=self.current.readlink()
        with self.assertRaises(RuntimeError):fixture.installer.install_bundle(self.bundle('0.51.1'),self.home,self.failing_start())
        self.assertEqual(self.current.readlink(),previous);self.assertEqual(self.database.read_bytes(),self.committed)

    def test_unknown_partial_or_future_database_marker_refuses_even_new_bundle(self):
        self.create_new_database()
        with sqlite3.connect(self.database) as db:db.execute('DROP TABLE ingress_origin_schema')
        for sql in ('CREATE TABLE ingress_origin_schema(singleton INTEGER,version INTEGER)',
                    'INSERT INTO ingress_origin_schema VALUES (1,3)'):
            with sqlite3.connect(self.database) as db:db.execute(sql)
            before=self.database.read_bytes()
            with self.subTest(sql=sql),self.assertRaises(ValueError):fixture.installer.install_bundle(self.bundle('0.51.0'),self.home,self.f.run_command)
            self.assertEqual(self.database.read_bytes(),before);self.assertFalse(self.current.exists())

    def test_unconfirmed_stop_cannot_switch_entry_even_when_old_format_is_compatible(self):
        fixture.installer.install_bundle(self.bundle('0.51.0'),self.home,self.f.run_command);previous=self.current.readlink()
        with self.assertRaisesRegex(RuntimeError,'保留|停止'):fixture.installer.install_bundle(self.bundle('0.51.1'),self.home,self.failing_start(stop_fails=True))
        self.assertNotEqual(self.current.readlink(),previous);self.assertEqual(self.database.read_bytes(),self.committed)

    def test_missing_both_metadata_tables_or_modified_ddl_is_unknown_not_legacy(self):
        self.create_new_database()
        for sql in ('ALTER TABLE ingress_origins ADD COLUMN unexpected TEXT','DROP TABLE ingress_origin_slots','DROP TABLE ingress_origin_schema'):
            with sqlite3.connect(self.database) as db:db.execute(sql)
            before=self.database.read_bytes()
            for version in ('0.50.0','0.51.0'):
                with self.subTest(sql=sql,version=version),self.assertRaises(ValueError):fixture.installer.install_bundle(self.bundle(version),self.home,self.f.run_command)
                self.assertEqual(self.database.read_bytes(),before);self.assertFalse(self.current.exists());self.assertEqual(self.f.calls,[])

    def test_format_change_after_initial_check_is_rechecked_under_daemon_barrier(self):
        from test_ingress_schema import LEGACY
        from controller.store import TaskStore
        from controller.ingress_schema import upgrade_locked
        fixture.installer.install_bundle(self.bundle('0.50.0'),self.home,self.f.run_command);previous=self.current.readlink()
        TaskStore(self.database)
        with sqlite3.connect(self.database) as db:db.execute(LEGACY)
        original=fixture.installer.confirm_database_compatible;calls=[]
        def race(home,version):
            original(home,version);calls.append(version)
            if len(calls)==1:
                with (self.database.parent/'daemon.lock').open('a') as lock:
                    os.chmod(lock.name,0o600);upgrade_locked(self.database.parent,lock)
                self.committed=self.database.read_bytes()
        self.f.calls.clear()
        with patch.object(fixture.installer,'confirm_database_compatible',side_effect=race):
            with self.assertRaisesRegex(ValueError,'格式|兼容'):fixture.installer.install_bundle(self.bundle('0.50.0'),self.home,self.f.run_command)
        self.assertEqual(self.current.readlink(),previous);self.assertEqual(self.database.read_bytes(),self.committed)
        self.assertFalse(any('enable' in args or 'daemon-reload' in args for args in self.f.calls))

    def test_component_switch_holds_daemon_lock_but_enable_releases_it(self):
        observed=[]
        def run(args,**kwargs):
            if args[0]=='systemd-analyze' or 'enable' in args:
                with (self.database.parent/'daemon.lock').open('a') as lock:
                    if 'enable' in args:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB);observed.append('released')
                    else:
                        with self.assertRaises(BlockingIOError):fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                        observed.append('held')
            return self.f.run_command(args,**kwargs)
        # 安装互斥仍由CLI持有；daemon屏障只覆盖入口/服务文件切换，不能跨enable造成死锁。
        with fixture.installer.installation_lock(self.home):fixture.installer.install_bundle(self.bundle('0.51.0'),self.home,run)
        self.assertEqual(observed,['held','released'])

    def test_partial_unit_restore_failure_reports_actual_old_entry_not_candidate(self):
        fixture.installer.install_bundle(self.bundle('0.51.0'),self.home,self.f.run_command);previous=self.current.readlink()
        unit=self.home/'.config/systemd/user/spark-manager.service';original=fixture.installer.write_private;writes=[]
        def write(path,content):
            if path==unit:
                writes.append(content)
                if len(writes)==2:raise OSError('夹具：恢复unit磁盘满')
            return original(path,content)
        with patch.object(fixture.installer,'write_private',side_effect=write):
            with self.assertRaisesRegex(RuntimeError,'回退未完整完成.*已切回原组件入口'):fixture.installer.install_bundle(self.bundle('0.51.1'),self.home,self.failing_start())
        self.assertEqual(self.current.readlink(),previous);self.assertEqual(self.database.read_bytes(),self.committed)

    def test_first_install_partial_unit_removal_failure_reports_removed_entry(self):
        unit=self.home/'.config/systemd/user/spark-manager.service';original=type(unit).unlink
        def unlink(path,*args,**kwargs):
            if path==unit:raise OSError('夹具：unit删除失败')
            return original(path,*args,**kwargs)
        def run(args,**kwargs):
            if args[-1].endswith('spark_rpc.py'):return subprocess.CompletedProcess(args,0,json.dumps(dict(ok=True,result=dict(component_digest='错误'))),'')
            return self.f.run_command(args,**kwargs)
        with patch.object(type(unit),'unlink',unlink):
            with self.assertRaisesRegex(RuntimeError,'回退未完整完成.*已移除本次组件入口'):fixture.installer.install_bundle(self.bundle('0.51.0'),self.home,run)
        self.assertFalse(self.current.is_symlink());self.assertTrue(unit.exists())

    def test_unmodified_new_origins_without_both_metadata_tables_still_refuse_old_and_new(self):
        self.create_new_database()
        with sqlite3.connect(self.database) as db:
            db.execute('DROP TABLE ingress_origin_slots');db.execute('DROP TABLE ingress_origin_schema')
        before=self.database.read_bytes()
        for version in ('0.50.0','0.51.0'):
            with self.subTest(version=version),self.assertRaises(ValueError):fixture.installer.install_bundle(self.bundle(version),self.home,self.f.run_command)
            self.assertEqual(self.database.read_bytes(),before);self.assertEqual(self.f.calls,[]);self.assertFalse(self.current.exists())

    def test_new_unfinished_task_prevents_even_format_compatible_rollback(self):
        from controller.store import TaskStore
        fixture.installer.install_bundle(self.bundle('0.51.0'),self.home,self.f.run_command);previous=self.current.readlink();fail=self.failing_start()
        def run(args,**kwargs):
            result=fail(args,**kwargs)
            if 'enable' in args:
                self.accepted=TaskStore(self.database).submit('admin','新受理任务','inspect',{})
                self.committed=self.database.read_bytes()
            return result
        with self.assertRaisesRegex(RuntimeError,'保留.*未切回'):fixture.installer.install_bundle(self.bundle('0.51.1'),self.home,run)
        self.assertNotEqual(self.current.readlink(),previous);self.assertEqual(self.database.read_bytes(),self.committed)
        self.assertEqual(TaskStore(self.database).find('admin','新受理任务'),self.accepted)

    def test_child_history_without_origin_domain_refuses_before_any_installation_write(self):
        from controller.store import TaskStore
        TaskStore(self.database)
        with sqlite3.connect(self.database) as db:db.execute('CREATE TABLE ingress_tasks(task_id TEXT)')
        before=self.database.read_bytes()
        for version in ('0.50.0','0.51.0'):
            with self.subTest(version=version),self.assertRaisesRegex(ValueError,'缺损|残缺'):fixture.installer.install_bundle(self.bundle(version),self.home,self.f.run_command)
            self.assertEqual(self.database.read_bytes(),before);self.assertEqual(self.f.calls,[]);self.assertFalse(self.current.exists())

    def test_uppercase_child_table_and_view_are_independently_rejected(self):
        from controller.store import TaskStore
        for index,sql in enumerate(('CREATE TABLE INGRESS_TASKS(task_id TEXT)','CREATE VIEW INGRESS_RECOVERIES AS SELECT 1 AS id')):
            home=self.home/str(index);database=home/'.local/state/sparkmanager/control.sqlite';TaskStore(database)
            with sqlite3.connect(database) as db:db.execute(sql)
            before=database.read_bytes()
            with self.subTest(sql=sql),self.assertRaisesRegex(ValueError,'缺损|残缺'):fixture.installer.install_bundle(self.bundle('0.51.0'),home,self.f.run_command)
            self.assertEqual(database.read_bytes(),before);self.assertFalse((home/'.local/share/sparkmanager').exists())


if __name__=='__main__':unittest.main()
