"""原电源联锁收尾预览绑定双读、新boot与当前来源，不发节点动作。"""
import copy
import fcntl
import importlib.util
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import test_maintenance_boots as fixture


class CompletionPreviewTests(unittest.TestCase):
    write=fixture.MaintenanceBootTests.write
    description=fixture.MaintenanceBootTests.description
    call=fixture.MaintenanceBootTests.call
    receipt=fixture.MaintenanceBootTests.receipt
    runner=fixture.MaintenanceBootTests.runner
    authority=fixture.MaintenanceBootTests.authority
    perform=fixture.MaintenanceBootTests.perform
    both=fixture.MaintenanceBootTests.both
    locks=fixture.MaintenanceBootTests.locks
    observe=fixture.MaintenanceBootTests.observe
    new_boot=fixture.MaintenanceBootTests.new_boot
    save=fixture.MaintenanceBootTests.save
    def setUp(self):
        fixture.MaintenanceBootTests.setUp(self);self.new_boot();self.report=self.observe();self.save(self.report)
        self.source=dict(control_sha256='a'*64,transport_pin=self.plan['nodes']['worker']['transport_pin'],current_boot=fixture.NEW_BOOT)
        lock_path=self.root/'daemon.lock';lock_path.touch(mode=0o600);self.daemon_lock=lock_path.open('r+');fcntl.flock(self.daemon_lock,fcntl.LOCK_EX|fcntl.LOCK_NB);self.addCleanup(self.daemon_lock.close)
    def preview(self,report=None):
        return self.service.maintenance_store.create_completion_preview(self.task['id'],'worker','uid:501',self.report if report is None else report,self.authority,lambda plan,node:copy.deepcopy(self.source),daemon_lock=self.daemon_lock)
    def preview_count(self):
        with self.service.tasks.connect() as db:
            exists=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='maintenance_completion_previews'").fetchone()
            return db.execute('SELECT count(*) FROM maintenance_completion_previews').fetchone()[0] if exists else 0
    def test_preview_binds_original_intent_and_retains_all_locks(self):
        before=list(self.locks());effects=list(self.power_effects);value=self.preview()
        self.assertEqual(value['parent_task_id'],self.task['id']);self.assertEqual(value['node_id'],'worker');self.assertEqual(value['recovery_boot'],fixture.NEW_BOOT)
        self.assertEqual(value['original_action_id'],self.intent['action_id']);self.assertEqual(value['original_plan_sha256'],self.plan['plan_sha256'])
        self.assertFalse(value['execution_available']);self.assertEqual(self.locks(),before);self.assertEqual(self.power_effects,effects)
        self.assertEqual(self.service.maintenance_store.get_completion_preview('uid:501',value['preview_id']),value)
    def test_forged_or_stale_observation_and_changed_source_are_rejected(self):
        bad=copy.deepcopy(self.report);bad['samples']['worker'][0]['receipt']['task_id']='f'*32
        with self.assertRaises(ValueError):self.preview(bad)
        self.source['current_boot']='bbbbbbbb-1111-4111-8111-111111111111'
        with self.assertRaises(ValueError):self.preview()
        self.source['current_boot']=fixture.NEW_BOOT;self.source['transport_pin']='f'*64
        with self.assertRaises(ValueError):self.preview()
        self.source['transport_pin']=self.plan['nodes']['worker']['transport_pin'];self.now+=31
        with self.assertRaises(ValueError):self.preview()
    def test_revoked_role_wrong_node_and_missing_lock_are_rejected(self):
        self.actor_role='viewer'
        with self.assertRaises(ValueError):self.preview()
        self.actor_role='admin'
        with self.assertRaises(ValueError):self.service.maintenance_store.create_completion_preview(self.task['id'],'head','uid:501',self.report,self.authority,lambda plan,node:self.source,daemon_lock=self.daemon_lock)
        with self.service.tasks.connect(write=True) as db:db.execute('DELETE FROM resource_locks WHERE task_id=? AND resource=?',(self.task['id'],self.plan['impact']['required_locks'][0]))
        with self.assertRaises(ValueError):self.preview()
    def test_authority_revoked_during_last_source_check_does_not_persist(self):
        calls=[]
        def source(plan,node):
            calls.append(node)
            if len(calls)==2:self.actor_role='viewer'
            return copy.deepcopy(self.source)
        with self.assertRaises(ValueError):self.service.maintenance_store.create_completion_preview(self.task['id'],'worker','uid:501',self.report,self.authority,source,daemon_lock=self.daemon_lock)
        self.assertEqual(self.preview_count(),0)
    def test_mutated_shared_source_object_cannot_preserve_old_boot(self):
        calls=[];shared=copy.deepcopy(self.source)
        def source(plan,node):
            calls.append(node)
            if len(calls)==2:shared['current_boot']='bbbbbbbb-1111-4111-8111-111111111111'
            return shared
        with self.assertRaises(ValueError):self.service.maintenance_store.create_completion_preview(self.task['id'],'worker','uid:501',self.report,self.authority,source,daemon_lock=self.daemon_lock)
        self.assertEqual(self.preview_count(),0)
    def test_candidate_atomically_requires_new_format_and_rejects_real_old_component(self):
        from controller.ingress_schema import version
        import test_install as install
        with self.service.tasks.connect() as db:self.assertIn(version(db),(2,3))
        self.preview()
        with self.service.tasks.connect() as db:
            self.assertEqual(version(db),4);self.assertEqual([tuple(row) for row in db.execute('SELECT * FROM maintenance_recovery_schema')],[(1,1)])
        project=Path(__file__).resolve().parents[1]
        old=subprocess.run(['git','show','a55a475:controller/ingress_schema.py'],cwd=project,check=True,capture_output=True,text=True).stdout
        with tempfile.TemporaryDirectory(prefix='maintenance-old-',dir='/private/tmp') as folder:
            root=Path(folder);module=root/'old_schema.py';module.write_text(old)
            spec=importlib.util.spec_from_file_location('controller.old_ingress_schema',module);old_schema=importlib.util.module_from_spec(spec);spec.loader.exec_module(old_schema)
            before=self.service.tasks.path.read_bytes()
            with self.assertRaises(ValueError):old_schema.preflight(self.service.tasks.path)
            self.assertEqual(self.service.tasks.path.read_bytes(),before)
            target=root/'.local/state/sparkmanager/control.sqlite';target.parent.mkdir(parents=True,mode=0o700);shutil.copyfile(self.service.tasks.path,target);os.chmod(target,0o600);before=target.read_bytes()
            with self.assertRaisesRegex(ValueError,'格式|兼容'):install.installer.confirm_database_compatible(root,'0.53.0')
            install.installer.confirm_database_compatible(root,'0.54.0');self.assertEqual(target.read_bytes(),before)
    def test_failed_install_after_format4_does_not_restore_old_component(self):
        import test_install as fixture
        self.preview();install=fixture.InstallTests();install.setUp();self.addCleanup(install.doCleanups)
        old=fixture.payload();old['version']='0.53.0';fixture.installer.install_bundle(old,install.home,install.run_command)
        current=install.home/'.local/share/sparkmanager/current';previous=current.readlink();new=fixture.payload();new['version']='0.54.0'
        def run(args,**kwargs):
            if 'enable' in args:
                target=install.home/'.local/state/sparkmanager/control.sqlite';target.parent.mkdir(mode=0o700,parents=True,exist_ok=True);shutil.copyfile(self.service.tasks.path,target);os.chmod(target,0o600)
            if args[-1].endswith('spark_rpc.py'):return subprocess.CompletedProcess(args,0,'{"ok":true,"result":{"component_digest":"wrong"}}','')
            return install.run_command(args,**kwargs)
        with self.assertRaisesRegex(RuntimeError,'保留.*未切回'):fixture.installer.install_bundle(new,install.home,run)
        self.assertNotEqual(current.readlink(),previous);self.assertTrue(str(current.readlink()).startswith('releases/0.54.0-'))
    def test_format_upgrade_preserves_existing_successor_slot_and_history(self):
        from controller.ingress_schema import require_successor_format,version
        with self.service.tasks.connect(write=True) as db:
            require_successor_format(db)
            for migration in ('a'*32,'b'*32):db.execute('INSERT INTO ingress_origins VALUES (?,?,?,?,?,NULL)',(migration,'fixture-node','fixture-gen','{}',3))
            db.execute('INSERT INTO ingress_origin_slots VALUES (?,?,?)',('fixture-node','fixture-gen','b'*32))
            db.execute('INSERT INTO ingress_successor_links VALUES (?,?,?)',('b'*32,'a'*32,'{}'))
        with self.service.tasks.connect() as db:
            before={name:[tuple(row) for row in db.execute('SELECT * FROM '+name+' ORDER BY 1')] for name in ('ingress_origins','ingress_origin_slots','ingress_successor_links')}
            self.assertEqual(version(db),3)
        self.preview()
        with self.service.tasks.connect(write=True) as db:
            self.assertEqual(version(db),4);require_successor_format(db);self.assertEqual(version(db),4)
            self.assertEqual({name:[tuple(row) for row in db.execute('SELECT * FROM '+name+' ORDER BY 1')] for name in before},before)
    def test_orphan_maintenance_marker_cannot_be_treated_as_empty_database(self):
        from controller.ingress_schema import RECOVERY_MARKER,version
        with sqlite3.connect(':memory:') as db:
            db.execute(RECOVERY_MARKER);db.execute('INSERT INTO maintenance_recovery_schema VALUES (1,1)')
            with self.assertRaises(ValueError):version(db)
    def test_unknown_maintenance_trigger_is_rejected(self):
        from controller.ingress_schema import version
        self.preview()
        with self.service.tasks.connect(write=True) as db:db.execute('CREATE TRIGGER fixture_unknown BEFORE INSERT ON maintenance_completion_previews BEGIN SELECT 1; END')
        with self.service.tasks.connect() as db:
            with self.assertRaises(ValueError):version(db)
    def test_schema_upgrade_requires_the_exact_daemon_lock(self):
        with self.service.tasks.connect() as db:self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='maintenance_completion_previews'").fetchone())
        with self.assertRaises(ValueError):self.service.maintenance_store.create_completion_preview(self.task['id'],'worker','uid:501',self.report,self.authority,lambda plan,node:self.source)
        self.assertEqual(self.preview_count(),0)
        wrong=self.root/'wrong.lock';wrong.touch(mode=0o600)
        with wrong.open('r+') as stream:
            fcntl.flock(stream,fcntl.LOCK_EX|fcntl.LOCK_NB)
            with self.assertRaises(ValueError):self.service.maintenance_store.create_completion_preview(self.task['id'],'worker','uid:501',self.report,self.authority,lambda plan,node:self.source,daemon_lock=stream)
        self.assertEqual(self.preview_count(),0)
    def test_other_process_holding_daemon_lock_prevents_upgrade(self):
        fcntl.flock(self.daemon_lock,fcntl.LOCK_UN)
        code='import fcntl,sys,time\nf=open(sys.argv[1],"r+")\nfcntl.flock(f,fcntl.LOCK_EX)\nprint("locked",flush=True)\ntime.sleep(20)\n'
        process=subprocess.Popen(['python3','-c',code,str(self.root/'daemon.lock')],stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        try:
            self.assertEqual(process.stdout.readline().strip(),'locked')
            with self.assertRaises(ValueError):self.preview()
            self.assertEqual(self.preview_count(),0)
        finally:
            process.terminate();process.communicate(timeout=5);fcntl.flock(self.daemon_lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    def test_failure_after_format_upgrade_rolls_back_marker_and_candidate(self):
        from controller.ingress_schema import require_maintenance_format,version
        with self.service.tasks.connect() as db:before=version(db)
        def fail_after_upgrade(db):
            require_maintenance_format(db);raise RuntimeError('注入候选插入前故障')
        with patch('controller.maintenance_tasks.require_maintenance_format',side_effect=fail_after_upgrade):
            with self.assertRaises(RuntimeError):self.preview()
        with self.service.tasks.connect() as db:
            self.assertEqual(version(db),before)
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE lower(name)='maintenance_recovery_schema'").fetchone())
        self.assertEqual(self.preview_count(),0)
    def test_revocation_or_expiry_during_format_upgrade_rolls_back(self):
        from controller.ingress_schema import require_maintenance_format,version
        for mode in ('role','expiry'):
            with self.subTest(mode=mode):
                with self.service.tasks.connect() as db:before=version(db)
                def changed(db):
                    require_maintenance_format(db)
                    if mode=='role':self.actor_role='viewer'
                    else:self.now+=31
                with patch('controller.maintenance_tasks.require_maintenance_format',side_effect=changed):
                    with self.assertRaises(ValueError):self.preview()
                with self.service.tasks.connect() as db:self.assertEqual(version(db),before)
                self.assertEqual(self.preview_count(),0);self.actor_role='admin'
                if mode=='expiry':self.now-=31
    def test_actual_process_exit_at_each_format_step_preserves_old_database(self):
        from controller.backups import table_summary
        from controller.ingress_schema import version
        project=Path(__file__).resolve().parents[1]
        with self.service.tasks.connect() as db:before=table_summary(db);before_version=version(db)
        stages=('CREATE TABLE maintenance_completion_previews','CREATE TABLE maintenance_recovery_schema','INSERT INTO maintenance_recovery_schema','DROP TABLE ingress_origin_schema','CREATE TABLE ingress_origin_schema','INSERT INTO ingress_origin_schema','INSERT INTO maintenance_completion_previews')
        code='''import os,sqlite3,sys\nsys.path.insert(0,sys.argv[1])\nfrom controller.ingress_schema import require_maintenance_format\ndb=sqlite3.connect(sys.argv[2],isolation_level=None)\ndb.execute("BEGIN EXCLUSIVE")\ndb.set_trace_callback(lambda sql:os._exit(42) if sql.startswith(sys.argv[3]) else None)\nrequire_maintenance_format(db)\ndb.execute("INSERT INTO maintenance_completion_previews VALUES (?,?,?,?,?,?)",("x","actor","parent","{}","digest",1))\ndb.commit()\n'''
        with tempfile.TemporaryDirectory(prefix='maintenance-format-crash-',dir='/private/tmp') as folder:
            for index,stage in enumerate(stages):
                target=Path(folder)/('case-'+str(index)+'.sqlite');shutil.copyfile(self.service.tasks.path,target);os.chmod(target,0o600)
                result=subprocess.run(['python3','-I','-B','-c',code,str(project),str(target),stage],capture_output=True,text=True,timeout=10)
                self.assertEqual(result.returncode,42,(stage,result.stderr))
                with sqlite3.connect(target) as db:
                    self.assertEqual(version(db),before_version,stage);self.assertEqual(table_summary(db),before,stage)
                    self.assertEqual(db.execute('PRAGMA integrity_check').fetchall(),[('ok',)]);self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(),[])


if __name__=='__main__':unittest.main()
