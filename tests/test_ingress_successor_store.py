"""协调端只接受自身持久命令所确认的当前无备份前驱。"""
import copy
import unittest
import test_ingress_recovery_jobs as fixture


class SuccessorStoreTests(unittest.TestCase):
    def setUp(self):
        self.f=fixture.IngressRecoveryJobTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.f.primary(False);self.f.request('rollback');self.f.jobs.run_recovery(self.f.ticket['id'])
        self.store=self.f.store;self.spec=self.f.f.spec;self.identity=self.f.f.plan['migration_id']
        self.fence=self.f.f.f.transport.fence(self.spec,self.identity)

    def check(self,value):
        with self.store.connect() as db:
            origin=self.store.current_origin(db,self.spec['node_id'],self.spec['generation'])
            return self.store.validate_successor_fence(db,origin,value)

    def test_exact_persisted_rollback_fence_matches_current_closed_origin(self):
        self.assertEqual(self.check(self.fence),self.fence['predecessor'])
        self.assertEqual(self.store.get(self.f.f.task['id'])['status'],'cancelled')

    def test_wrong_fence_or_unknown_command_cannot_be_adopted(self):
        for key,value in (('node_id','other'),('scope','other'),('revoked_without_plan',False)):
            changed=copy.deepcopy(self.fence);changed[key]=value
            with self.subTest(key=key),self.assertRaises(ValueError):self.check(changed)
        changed=copy.deepcopy(self.fence);changed['command']['command_key']='f'*32
        with self.assertRaises(ValueError):self.check(changed)

    def test_stale_revision_and_known_backup_are_rejected(self):
        with self.store.connect(write=True) as db:db.execute('UPDATE ingress_origins SET last_revision=last_revision+1 WHERE migration_id=?',(self.identity,))
        with self.assertRaises(ValueError):self.check(self.fence)
        with self.store.connect(write=True) as db:db.execute('UPDATE ingress_origins SET last_revision=last_revision-1,node_plan_sha256=? WHERE migration_id=?',('e'*64,self.identity))
        with self.assertRaises(ValueError):self.check(self.fence)

    def test_new_source_is_bound_to_current_control_and_checked_for_freshness(self):
        self.f.f.f.m.boot='22222222-2222-4222-8222-222222222222'
        fresh=self.f.f.f.spec()
        with self.store.connect() as db:
            origin=self.store.current_origin(db,self.spec['node_id'],self.spec['generation'])
            predecessor=self.store.validate_successor_fence(db,origin,self.fence)
            self.store.validate_successor_source(origin,fresh,self.f.f.now[0],predecessor)
            for key,value in (('transport_pin','f'*64),('control_sha256','f'*64)):
                changed=copy.deepcopy(fresh);changed[key]=value
                with self.subTest(key=key),self.assertRaises(ValueError):self.store.validate_successor_source(origin,changed,self.f.f.now[0],predecessor)
            with self.assertRaises(ValueError):self.store.validate_successor_source(origin,fresh,self.f.f.now[0]+500,predecessor)

    def test_successor_preview_is_durable_and_does_not_change_original_slot(self):
        self.f.f.f.m.boot='22222222-2222-4222-8222-222222222222';fresh=self.f.f.f.spec()
        before=self.store.origin(self.spec['node_id'],self.spec['generation'])
        plan=self.store.create_successor_preview('admin',fresh,self.fence,self.f.f.authority)
        self.assertEqual(plan['schema_version'],2);self.assertNotEqual(plan['migration_id'],self.identity)
        self.assertEqual(plan['predecessor'],self.fence['predecessor']);self.assertEqual(plan['spec'],fresh)
        self.assertEqual(self.store.get_preview('admin',plan['preview_id']),plan)
        self.assertEqual(self.store.origin(self.spec['node_id'],self.spec['generation']),before)
        with self.assertRaises(ValueError):self.store.get_preview('other',plan['preview_id'])
        with self.assertRaises(ValueError):self.store.submit_migration('admin','successor',{k:plan[k] for k in ('preview_id','plan_sha256','control_generation')},self.f.f.authority)

    def test_successor_preview_rejects_stale_source_and_wrong_fence_without_creating_preview(self):
        self.f.f.f.m.boot='22222222-2222-4222-8222-222222222222';fresh=self.f.f.f.spec()
        with self.store.connect() as db:before=db.execute('SELECT COUNT(*) FROM ingress_previews').fetchone()[0]
        bad=copy.deepcopy(self.fence);bad['command']['command_key']='f'*32
        with self.assertRaises(ValueError):self.store.create_successor_preview('admin',fresh,bad,self.f.f.authority)
        self.f.f.now[0]+=500
        with self.assertRaises(ValueError):self.store.create_successor_preview('admin',fresh,self.fence,self.f.f.authority)
        with self.store.connect() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM ingress_previews').fetchone()[0],before)

    def test_successor_submission_saves_separate_task_and_link_without_switching_slot(self):
        self.f.f.f.m.boot='22222222-2222-4222-8222-222222222222';fresh=self.f.f.f.spec()
        plan=self.store.create_successor_preview('admin',fresh,self.fence,self.f.f.authority);payload={k:plan[k] for k in ('preview_id','plan_sha256','control_generation')}
        task=self.store.submit_successor('admin','successor',payload,self.fence,self.f.f.authority)
        self.assertEqual(task['id'],plan['migration_id']);self.assertEqual(task['status'],'queued')
        self.assertEqual(self.store.submit_successor('admin','successor',payload,self.fence,self.f.f.authority),task)
        self.assertEqual(self.store.origin(self.spec['node_id'],self.spec['generation'])['migration_id'],self.identity)
        with self.store.connect() as db:
            link=db.execute('SELECT predecessor_id,predecessor FROM ingress_successor_links WHERE migration_id=?',(task['id'],)).fetchone()
            self.assertEqual(link['predecessor_id'],self.identity)
            import json
            self.assertEqual(json.loads(link['predecessor']),plan['predecessor'])
            self.assertEqual(self.store.task_plan(db,task['id'])[1],plan)
            self.assertEqual([tuple(row) for row in db.execute('SELECT * FROM ingress_origin_schema')],[(1,3)])
        with self.assertRaises(ValueError):self.store.claim_migration(task['id'],self.f.f.authority)
        self.assertEqual(self.store.get(task['id'])['status'],'queued')
        self.store.request_cancel(task['id'],'admin',self.f.f.authority)
        self.assertEqual(self.store.get(task['id'])['status'],'cancelled');self.assertEqual(self.store.origin(self.spec['node_id'],self.spec['generation'])['migration_id'],self.identity)

    def test_successor_submission_rejects_changed_fence_without_new_task(self):
        self.f.f.f.m.boot='22222222-2222-4222-8222-222222222222';fresh=self.f.f.f.spec()
        plan=self.store.create_successor_preview('admin',fresh,self.fence,self.f.f.authority);payload={k:plan[k] for k in ('preview_id','plan_sha256','control_generation')}
        bad=copy.deepcopy(self.fence);bad['predecessor']['ledger_sha256']='f'*64
        with self.assertRaises(ValueError):self.store.submit_successor('admin','successor',payload,bad,self.f.f.authority)
        self.assertIsNone(self.store.find('admin','successor'));self.assertEqual(self.store.origin(self.spec['node_id'],self.spec['generation'])['migration_id'],self.identity)

    def test_reserved_successor_task_is_hidden_from_viewers_and_skipped_by_general_worker(self):
        import tempfile,threading,time
        from pathlib import Path
        from controller.rpc import RPCService,Principal
        from controller.daemon import ControllerServer
        self.f.f.f.m.boot='22222222-2222-4222-8222-222222222222';fresh=self.f.f.f.spec()
        plan=self.store.create_successor_preview('admin',fresh,self.fence,self.f.f.authority);payload={k:plan[k] for k in ('preview_id','plan_sha256','control_generation')}
        task=self.store.submit_successor('admin','successor',payload,self.fence,self.f.f.authority)
        with tempfile.TemporaryDirectory(prefix='successor-rpc-',dir='/private/tmp') as folder:
            service=RPCService(folder);service.tasks=self.store;service.ingress_store=self.store
            viewer=Principal('other','viewer')
            listing=service.handle(dict(version=1,id='list',method='tasks.list',params={}),viewer)
            self.assertTrue(listing['ok']);self.assertNotIn(task['id'],[value['id'] for value in listing['result']])
            detail=service.handle(dict(version=1,id='get',method='tasks.get',params=dict(task_id=task['id'])),viewer)
            self.assertFalse(detail['ok'])
            server=ControllerServer(Path(folder),service=service);thread=threading.Thread(target=server.serve_forever);thread.start()
            try:
                time.sleep(.7);self.assertEqual(self.store.get(task['id'])['status'],'queued')
            finally:server.shutdown();thread.join(4)
            service.role_lookup=lambda identity:'admin';service.ingress_authority=lambda actor:self.f.f.authority(actor)
            result=service.handle(dict(version=1,id='cancel',method='tasks.cancel',params=dict(task_id=task['id'])),Principal('admin','admin'))
            self.assertTrue(result['ok'],result);self.assertEqual(result['result']['status'],'cancelled')
            with self.store.connect() as db:self.assertIsNotNone(db.execute('SELECT 1 FROM cancel_requests WHERE task_id=?',(task['id'],)).fetchone())

    def test_format3_rejects_real_old_schema_and_old_install_without_touching_database(self):
        import importlib.util,os,shutil,subprocess,tempfile
        from pathlib import Path
        import test_install as installer_fixture
        self.f.f.f.m.boot='22222222-2222-4222-8222-222222222222';fresh=self.f.f.f.spec()
        plan=self.store.create_successor_preview('admin',fresh,self.fence,self.f.f.authority);payload={k:plan[k] for k in ('preview_id','plan_sha256','control_generation')}
        task=self.store.submit_successor('admin','successor',payload,self.fence,self.f.f.authority)
        project=Path(__file__).resolve().parents[1]
        old=subprocess.run(['git','show','4b34155:controller/ingress_schema.py'],cwd=project,check=True,capture_output=True,text=True).stdout
        with tempfile.TemporaryDirectory(prefix='successor-old-',dir='/private/tmp') as folder:
            root=Path(folder);module_path=root/'old_schema.py';module_path.write_text(old)
            module_spec=importlib.util.spec_from_file_location('controller.old_ingress_schema',module_path);module=importlib.util.module_from_spec(module_spec);module_spec.loader.exec_module(module)
            before=self.store.path.read_bytes()
            with self.assertRaises(ValueError):module.preflight(self.store.path)
            self.assertEqual(self.store.path.read_bytes(),before)
            target=root/'.local/state/sparkmanager/control.sqlite';target.parent.mkdir(parents=True,mode=0o700);shutil.copyfile(self.store.path,target);os.chmod(target,0o600)
            before=target.read_bytes()
            with self.assertRaisesRegex(ValueError,'格式|兼容'):installer_fixture.installer.confirm_database_compatible(root,'0.51.0')
            installer_fixture.installer.confirm_database_compatible(root,'0.52.0')
            self.assertEqual(target.read_bytes(),before);self.assertEqual(self.store.get(task['id'])['status'],'queued')

    def test_failed_link_insert_rolls_back_marker_and_entire_successor_task(self):
        import sqlite3
        self.f.f.f.m.boot='22222222-2222-4222-8222-222222222222';fresh=self.f.f.f.spec()
        plan=self.store.create_successor_preview('admin',fresh,self.fence,self.f.f.authority);payload={k:plan[k] for k in ('preview_id','plan_sha256','control_generation')}
        with self.store.connect(write=True) as db:db.execute("CREATE TRIGGER fixture_link_failure BEFORE INSERT ON ingress_successor_links BEGIN SELECT RAISE(ABORT,'fixture'); END")
        with self.assertRaises(sqlite3.IntegrityError):self.store.submit_successor('admin','successor',payload,self.fence,self.f.f.authority)
        with self.store.connect() as db:
            self.assertEqual([tuple(row) for row in db.execute('SELECT * FROM ingress_origin_schema')],[(1,2)])
            self.assertIsNone(db.execute('SELECT 1 FROM ingress_origins WHERE migration_id=?',(plan['migration_id'],)).fetchone())
            self.assertIsNone(db.execute('SELECT task_id FROM ingress_previews WHERE id=?',(plan['preview_id'],)).fetchone()[0])
        self.assertIsNone(self.store.find('admin','successor'));self.assertEqual(self.store.origin(self.spec['node_id'],self.spec['generation'])['migration_id'],self.identity)

    def test_install_failure_after_format3_commit_does_not_restore_051(self):
        import os,shutil,subprocess,tempfile
        from pathlib import Path
        import test_install as fixture
        self.f.f.f.m.boot='22222222-2222-4222-8222-222222222222';fresh=self.f.f.f.spec()
        plan=self.store.create_successor_preview('admin',fresh,self.fence,self.f.f.authority);payload={k:plan[k] for k in ('preview_id','plan_sha256','control_generation')}
        task=self.store.submit_successor('admin','successor',payload,self.fence,self.f.f.authority);self.store.request_cancel(task['id'],'admin',self.f.f.authority)
        f=fixture.InstallTests();f.setUp();self.addCleanup(f.doCleanups)
        old=fixture.payload();old['version']='0.51.0';fixture.installer.install_bundle(old,f.home,f.run_command)
        current=f.home/'.local/share/sparkmanager/current';previous=current.readlink();new=fixture.payload();new['version']='0.52.0'
        def run(args,**kwargs):
            if 'enable' in args:
                path=f.home/'.local/state/sparkmanager/control.sqlite';path.parent.mkdir(mode=0o700,parents=True,exist_ok=True);shutil.copyfile(self.store.path,path);os.chmod(path,0o600)
            if args[-1].endswith('spark_rpc.py'):return subprocess.CompletedProcess(args,0,'{"ok":true,"result":{"component_digest":"wrong"}}','')
            return f.run_command(args,**kwargs)
        with self.assertRaisesRegex(RuntimeError,'保留.*未切回'):fixture.installer.install_bundle(new,f.home,run)
        self.assertNotEqual(current.readlink(),previous);self.assertTrue(str(current.readlink()).startswith('releases/0.52.0-'))

    def test_format2_marker_with_existing_successor_data_is_corrupt_not_downgradeable(self):
        import os,shutil,tempfile
        from pathlib import Path
        from controller.ingress_schema import MARKER,version
        import test_install as fixture
        self.f.f.f.m.boot='22222222-2222-4222-8222-222222222222';fresh=self.f.f.f.spec()
        plan=self.store.create_successor_preview('admin',fresh,self.fence,self.f.f.authority);payload={k:plan[k] for k in ('preview_id','plan_sha256','control_generation')}
        task=self.store.submit_successor('admin','successor',payload,self.fence,self.f.f.authority)
        with self.store.connect(write=True,exclusive=True) as db:
            db.execute('DROP TABLE ingress_origin_schema');db.execute(MARKER);db.execute('INSERT INTO ingress_origin_schema VALUES (1,2)')
        before=self.store.path.read_bytes()
        with self.store.connect() as db:
            with self.assertRaises(ValueError):version(db)
        with tempfile.TemporaryDirectory(prefix='successor-corrupt-',dir='/private/tmp') as folder:
            root=Path(folder);target=root/'.local/state/sparkmanager/control.sqlite';target.parent.mkdir(parents=True,mode=0o700);shutil.copyfile(self.store.path,target);os.chmod(target,0o600)
            with self.assertRaises(ValueError):fixture.installer.confirm_database_compatible(root,'0.51.0')
        self.assertEqual(self.store.path.read_bytes(),before);self.assertEqual(self.store.get(task['id'])['status'],'queued')

    def test_uppercase_successor_tables_do_not_bypass_format2_corruption_check(self):
        import os,shutil,tempfile
        from pathlib import Path
        from controller.ingress_schema import MARKER,version
        import test_install as fixture
        self.f.f.f.m.boot='22222222-2222-4222-8222-222222222222';fresh=self.f.f.f.spec()
        plan=self.store.create_successor_preview('admin',fresh,self.fence,self.f.f.authority);payload={k:plan[k] for k in ('preview_id','plan_sha256','control_generation')}
        self.store.submit_successor('admin','successor',payload,self.fence,self.f.f.authority)
        with self.store.connect(write=True,exclusive=True) as db:
            for name in ('tasks','ingress_successor_links'):
                db.execute('ALTER TABLE '+name+' RENAME TO case_temporary');db.execute('ALTER TABLE case_temporary RENAME TO '+name.upper())
            db.execute('DROP TABLE ingress_origin_schema');db.execute(MARKER);db.execute('INSERT INTO ingress_origin_schema VALUES (1,2)')
        before=self.store.path.read_bytes()
        with self.store.connect() as db:
            with self.assertRaises(ValueError):version(db)
        with tempfile.TemporaryDirectory(prefix='successor-case-',dir='/private/tmp') as folder:
            root=Path(folder);target=root/'.local/state/sparkmanager/control.sqlite';target.parent.mkdir(parents=True,mode=0o700);shutil.copyfile(self.store.path,target);os.chmod(target,0o600)
            with self.assertRaises(ValueError):fixture.installer.confirm_database_compatible(root,'0.51.0')
        self.assertEqual(self.store.path.read_bytes(),before)


if __name__=='__main__':unittest.main()
