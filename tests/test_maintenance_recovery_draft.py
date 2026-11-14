"""维护恢复选择应绑定原任务和实时预检查，不能触发执行。"""
import unittest
import test_maintenance_recovery_modes as fixture


class RecoveryDraftTests(unittest.TestCase):
    write=fixture.RecoveryModeCandidatesTests.write
    description=fixture.RecoveryModeCandidatesTests.description
    call=fixture.RecoveryModeCandidatesTests.call
    receipt=fixture.RecoveryModeCandidatesTests.receipt
    runner=fixture.RecoveryModeCandidatesTests.runner
    authority=fixture.RecoveryModeCandidatesTests.authority
    perform=fixture.RecoveryModeCandidatesTests.perform
    both=fixture.RecoveryModeCandidatesTests.both
    locks=fixture.RecoveryModeCandidatesTests.locks
    add_mode=fixture.RecoveryModeCandidatesTests.add_mode
    def setUp(self):
        from contextlib import nullcontext
        fixture.RecoveryModeCandidatesTests.setUp(self);self.service.recovery_draft_guard=nullcontext
        self.service.maintenance_store.daemon_lock=self.daemon_lock
    def draft(self,choice,role='admin',key=None):
        import uuid
        return self.call('maintenance.recovery.draft',dict(task_id=self.task['id'],choice=choice,key=key or uuid.uuid4().hex),role=role)
    def test_same_key_replays_original_after_disconnect_and_rejects_changed_choice(self):
        from unittest.mock import patch
        first=self.draft(dict(policy='manual'),key='request-1');self.assertTrue(first['ok'],first)
        with patch.object(self.service.fleet,'collect',side_effect=AssertionError('重放不应重新采样')):
            retry=self.draft(dict(policy='manual'),key='request-1')
        self.assertTrue(retry['ok'],retry);self.assertEqual(retry['result'],first['result'])
        found=self.call('maintenance.recovery.draft.find',dict(task_id=self.task['id'],key='request-1'))
        self.assertTrue(found['ok'],found);self.assertEqual(found['result']['draft'],first['result'])
        bad=dict(policy='approved_mode',mode_id='wrong',revision=1,approval_id='a'*32,mode_sha256='b'*64)
        self.assertFalse(self.draft(bad,key='request-1')['ok'])
        records=self.service.tasks.checkpoints(self.task['id'])
        self.assertEqual(sum(name.startswith('maintenance-recovery-draft:') for name in records),1)

    def test_expected_actor_is_bound_atomically_before_find_or_write(self):
        from controller.rpc import Principal
        request=dict(version=1,id='identity',method='maintenance.recovery.draft',params=dict(task_id=self.task['id'],choice=dict(policy='manual'),key='actor-bound',expected_actor='uid:501'))
        result=self.service.handle(request,Principal('uid:other','admin'))
        self.assertFalse(result['ok'])
        self.assertFalse(any(name.startswith('maintenance-recovery-draft:') for name in self.service.tasks.checkpoints(self.task['id'])))
        result=self.service.handle(request,Principal('uid:501','admin'))
        self.assertTrue(result['ok'],result);self.assertEqual(result['result']['actor'],'uid:501')

    def test_withdraw_fences_late_draft_without_erasing_existing_history(self):
        params=dict(task_id=self.task['id'],key='withdrawn',expected_actor='uid:501')
        result=self.call('maintenance.recovery.draft.withdraw',params)
        self.assertTrue(result['ok'],result);self.assertEqual(result['result'],dict(task_id=self.task['id'],key='withdrawn',actor='uid:501',withdrawn=True,draft=None))
        from controller.ingress_schema import version
        with self.service.tasks.connect() as db:self.assertEqual(version(db),8)
        self.assertEqual(self.call('maintenance.recovery.draft.withdraw',params)['result'],result['result'])
        self.assertFalse(self.draft(dict(policy='manual'),key='withdrawn')['ok'])
        first=self.draft(dict(policy='manual'),key='already-saved')['result']
        params['key']='already-saved';existing=self.call('maintenance.recovery.draft.withdraw',params)
        self.assertTrue(existing['ok'],existing);self.assertEqual(existing['result'],dict(task_id=self.task['id'],key='already-saved',actor='uid:501',withdrawn=False,draft=first))

    def test_withdraw_rejects_other_identity_and_read_only(self):
        from controller.rpc import Principal
        params=dict(task_id=self.task['id'],key='wrong-identity',expected_actor='uid:501')
        request=dict(version=1,id='withdraw',method='maintenance.recovery.draft.withdraw',params=params)
        self.assertFalse(self.service.handle(request,Principal('uid:other','admin'))['ok'])
        self.service.read_only=True;self.assertFalse(self.call('maintenance.recovery.draft.withdraw',params)['ok'])

    def test_withdraw_and_draft_race_has_only_one_outcome(self):
        from concurrent.futures import ThreadPoolExecutor
        params=dict(task_id=self.task['id'],key='racing-withdraw',expected_actor='uid:501')
        with ThreadPoolExecutor(max_workers=2) as pool:
            a=pool.submit(self.draft,dict(policy='manual'),key='racing-withdraw')
            b=pool.submit(self.call,'maintenance.recovery.draft.withdraw',params)
            draft,withdraw=a.result(),b.result()
        self.assertTrue(withdraw['ok'],withdraw)
        if withdraw['result']['withdrawn']:
            self.assertFalse(draft['ok']);self.assertFalse(self.draft(dict(policy='manual'),key='racing-withdraw')['ok'])
        else:
            self.assertTrue(draft['ok'],draft);self.assertEqual(withdraw['result']['draft'],draft['result'])

    def test_withdraw_guard_failure_rolls_back_fence(self):
        from contextlib import contextmanager
        @contextmanager
        def guard():
            def check():raise ValueError('模拟保护锁失效')
            yield check
        self.service.recovery_draft_guard=guard
        params=dict(task_id=self.task['id'],key='failed-fence',expected_actor='uid:501')
        self.assertFalse(self.call('maintenance.recovery.draft.withdraw',params)['ok'])
        self.assertFalse(any(name.startswith('maintenance-recovery-draft:fence:') for name in self.service.tasks.checkpoints(self.task['id'])))

    def test_withdraw_cannot_upgrade_without_daemon_lock(self):
        self.service.maintenance_store.daemon_lock=None
        result=self.call('maintenance.recovery.draft.withdraw',dict(task_id=self.task['id'],key='no-lock',expected_actor='uid:501'))
        self.assertFalse(result['ok'])
        self.assertFalse(any(name.startswith('maintenance-recovery-draft:fence:') for name in self.service.tasks.checkpoints(self.task['id'])))

    def test_fence_format_blocks_previous_component_and_old_install(self):
        import importlib.util, os, shutil, subprocess, tempfile
        from pathlib import Path
        import test_install as install
        result=self.call('maintenance.recovery.draft.withdraw',dict(task_id=self.task['id'],key='downgrade',expected_actor='uid:501'))
        self.assertTrue(result['ok'],result)
        with tempfile.TemporaryDirectory(prefix='draft-fence-old-',dir='/private/tmp') as folder:
            root=Path(folder);old=subprocess.run(['git','show','4486f35:controller/ingress_schema.py'],check=True,capture_output=True,text=True).stdout
            module=root/'old_schema.py';module.write_text(old)
            spec=importlib.util.spec_from_file_location('controller.old_draft_schema',module);previous=importlib.util.module_from_spec(spec);spec.loader.exec_module(previous)
            with self.assertRaises(ValueError):previous.preflight(self.service.tasks.path)
            target=root/'.local/state/sparkmanager/control.sqlite';target.parent.mkdir(parents=True,mode=0o700);shutil.copyfile(self.service.tasks.path,target);os.chmod(target,0o600)
            with self.assertRaises(ValueError):install.installer.confirm_database_compatible(root,'0.62.0')
            install.installer.confirm_database_compatible(root,'0.63.0')
            from controller.ingress_schema import APPROVAL_MARKER, preflight
            import sqlite3
            with sqlite3.connect(target) as db:
                db.execute('DROP TABLE ingress_origin_schema');db.execute(APPROVAL_MARKER);db.execute('INSERT INTO ingress_origin_schema VALUES (1,7)')
            with self.assertRaises(ValueError):preflight(target)
            with self.assertRaises(ValueError):install.installer.confirm_database_compatible(root,'0.62.0')
            with sqlite3.connect(target) as db:db.execute('ALTER TABLE task_checkpoints RENAME TO TASK_CHECKPOINTS_UPPER');db.execute('ALTER TABLE TASK_CHECKPOINTS_UPPER RENAME TO TASK_CHECKPOINTS')
            with self.assertRaises(ValueError):preflight(target)
            with self.assertRaises(ValueError):install.installer.confirm_database_compatible(root,'0.62.0')

    def test_same_key_rejects_boolean_and_float_revision_replays(self):
        mode=self.add_mode('类型核对',approved=True);approval=self.service.recovery_mode_approvals.active(mode['id'],1)
        choice=dict(policy='approved_mode',mode_id=mode['id'],revision=1,approval_id=approval['approval_id'],mode_sha256=approval['mode_sha256'])
        first=self.draft(choice,key='type-bound');self.assertTrue(first['ok'],first)
        for revision in (True,1.0):
            self.assertFalse(self.draft(dict(choice,revision=revision),key='type-bound')['ok'])
        self.assertEqual(self.call('maintenance.recovery.draft.find',dict(task_id=self.task['id'],key='type-bound'))['result']['draft'],first['result'])

    def test_same_actor_key_cannot_be_reused_for_another_parent(self):
        self.draft(dict(policy='manual'),key='bound');other='f'*32
        with self.service.tasks.connect(write=True) as db:
            row=dict(db.execute('SELECT * FROM tasks WHERE id=?',(self.task['id'],)).fetchone());row['id']=other;row['idem_key']='other-parent'
            db.execute('INSERT INTO tasks VALUES (?,?,?,?,?,?,?)',tuple(row[k] for k in ('id','actor','idem_key','action','payload','status','created_at')))
            plan=db.execute("SELECT payload FROM task_checkpoints WHERE task_id=? AND name='maintenance-plan'",(self.task['id'],)).fetchone()[0]
            db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(other,'maintenance-plan',plan))
        value=self.call('maintenance.recovery.draft.find',dict(task_id=other,key='bound'))
        self.assertFalse(value['ok'])
    def test_forced_digest_collision_never_adopts_different_key(self):
        from unittest.mock import patch
        from controller.power_transport import fingerprint
        first=self.draft(dict(policy='manual'),key='real')['result']
        def collide(value):
            if isinstance(value,dict) and set(value)=={'actor','key'}:return first['draft_id']+'0'*32
            return fingerprint(value)
        with patch('controller.maintenance_tasks.fingerprint',side_effect=collide):
            self.assertFalse(self.call('maintenance.recovery.draft.find',dict(task_id=self.task['id'],key='different'))['ok'])
    def test_legacy_draft_without_request_key_stays_readable_by_id(self):
        import copy
        from core.database import canonical
        from controller.power_transport import fingerprint
        old=copy.deepcopy(self.draft(dict(policy='manual'),key='new')['result']);old['draft_id']='e'*32;old.pop('request_key');old.pop('draft_sha256');old['draft_sha256']=fingerprint(old)
        with self.service.tasks.connect(write=True) as db:db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(self.task['id'],'maintenance-recovery-draft:'+old['draft_id'],canonical(old)))
        read=self.call('maintenance.recovery.draft.get',dict(task_id=self.task['id'],draft_id=old['draft_id']))
        self.assertTrue(read['ok'],read);self.assertEqual(read['result'],old)
        self.assertIsNone(self.call('maintenance.recovery.draft.find',dict(task_id=self.task['id'],key='unknown'))['result']['draft'])

    def test_retry_recovers_concurrent_commit_when_preflight_fails(self):
        from contextlib import nullcontext
        from unittest.mock import patch
        original=self.service.dispatch;created=[]
        def dispatch(method,params,principal):
            if method=='maintenance.recovery.preflight':
                preflight=original(method,params,principal)
                created.append(self.service.maintenance_store.create_recovery_draft(self.task['id'],'uid:501',dict(policy='manual'),preflight,self.service.maintenance_authority,lambda plan,checked:None,guard=nullcontext,key='race'))
                raise ValueError('模拟并发请求在采样后失效')
            return original(method,params,principal)
        with patch.object(self.service,'dispatch',side_effect=dispatch):value=self.draft(dict(policy='manual'),key='race')
        self.assertTrue(value['ok'],value);self.assertEqual(value['result'],created[0])
        self.assertEqual(sum(name.startswith('maintenance-recovery-draft:') for name in self.service.tasks.checkpoints(self.task['id'])),1)

    def test_parallel_same_key_saves_one_original_draft(self):
        from concurrent.futures import ThreadPoolExecutor
        from contextlib import nullcontext
        preflight=self.call('maintenance.recovery.preflight',dict(task_id=self.task['id'],version=2))['result']
        def create(_):
            return self.service.maintenance_store.create_recovery_draft(self.task['id'],'uid:501',dict(policy='manual'),preflight,self.service.maintenance_authority,lambda plan,checked:None,guard=nullcontext,key='parallel-key')
        with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(create,range(2)))
        self.assertEqual(results[0],results[1])
        self.assertEqual(sum(name.startswith('maintenance-recovery-draft:') for name in self.service.tasks.checkpoints(self.task['id'])),1)
    def test_find_is_identity_scoped_and_available_readonly(self):
        from controller.rpc import Principal
        first=self.draft(dict(policy='manual'),key='lookup')['result'];self.service.read_only=True
        found=self.call('maintenance.recovery.draft.find',dict(task_id=self.task['id'],key='lookup'))
        self.assertTrue(found['ok'],found);self.assertEqual(found['result']['draft'],first)
        request=dict(version=1,id='other',method='maintenance.recovery.draft.find',params=dict(task_id=self.task['id'],key='lookup'))
        other=self.service.handle(request,Principal('uid:other','admin'));self.assertTrue(other['ok']);self.assertIsNone(other['result']['draft'])

    def test_manual_draft_is_bound_and_read_back_without_device_action(self):
        locks=list(self.locks());effects=list(self.power_effects)
        result=self.draft(dict(policy='manual'));self.assertTrue(result['ok'],result);value=result['result']
        self.assertEqual(value['parent_task_id'],self.task['id']);self.assertEqual(value['original_plan_sha256'],self.plan['plan_sha256']);self.assertEqual(value['choice'],dict(policy='manual'))
        self.assertFalse(value['execution_available']);self.assertFalse(value['services_restored']);self.assertFalse(value['business_verified']);self.assertFalse(value['complete'])
        read=self.call('maintenance.recovery.draft.get',dict(task_id=self.task['id'],draft_id=value['draft_id']))
        self.assertTrue(read['ok'],read);self.assertEqual(read['result'],value);self.assertEqual(self.locks(),locks);self.assertEqual(self.power_effects,effects)

    def test_draft_history_lists_original_identity_without_fences_or_preflight(self):
        self.assertTrue(self.call('system.capabilities',{})['result']['maintenance_recovery_draft_history'])
        self.assertFalse(self.call('system.capabilities',{},role='viewer')['result']['maintenance_recovery_draft_history'])
        first=self.draft(dict(policy='manual'),key='history-one')['result']
        second=self.draft(dict(policy='manual'),key='history-two')['result']
        self.call('maintenance.recovery.draft.withdraw',dict(task_id=self.task['id'],key='history-fence',expected_actor='uid:501'))
        before=list(self.locks());result=self.call('maintenance.recovery.drafts',dict(task_id=self.task['id']))
        self.assertTrue(result['ok'],result);items=result['result']['drafts']
        self.assertEqual({item['draft_id'] for item in items},{first['draft_id'],second['draft_id']})
        self.assertTrue(all(set(item)=={'draft_id','request_key','policy','created_at','expires_at','mode_name'} for item in items))
        self.assertEqual(before,self.locks())
        from controller.rpc import Principal
        request=dict(version=1,id='other',method='maintenance.recovery.drafts',params=dict(task_id=self.task['id']))
        result=self.service.handle(request,Principal('uid:other','admin'));self.assertTrue(result['ok']);self.assertEqual(result['result']['drafts'],[])

    def test_corrupt_original_history_is_not_silently_omitted(self):
        import json
        draft=self.draft(dict(policy='manual'),key='history-corrupt')['result']
        with self.service.tasks.connect(write=True) as db:
            row=db.execute('SELECT payload FROM task_checkpoints WHERE task_id=? AND name=?',(self.task['id'],'maintenance-recovery-draft:'+draft['draft_id'])).fetchone()
            altered=json.loads(row[0]);altered['choice']['policy']='changed'
            db.execute('UPDATE task_checkpoints SET payload=? WHERE task_id=? AND name=?',(json.dumps(altered),self.task['id'],'maintenance-recovery-draft:'+draft['draft_id']))
        self.assertFalse(self.call('maintenance.recovery.drafts',dict(task_id=self.task['id']))['ok'])
    def test_mode_draft_binds_current_approval_and_rejects_revoked(self):
        mode=self.add_mode('自定义恢复',approved=True);approval=self.service.recovery_mode_approvals.active(mode['id'],1)
        choice=dict(policy='approved_mode',mode_id=mode['id'],revision=1,approval_id=approval['approval_id'],mode_sha256=approval['mode_sha256'])
        result=self.draft(choice);self.assertTrue(result['ok'],result);self.assertEqual(result['result']['mode'],mode);self.assertEqual(result['result']['approval'],approval)
        self.service.recovery_mode_approvals.revoke('uid:501','revoke',approval['approval_id'],lambda _:dict(role='admin',read_only=False),expected_approval_version=1)
        self.assertFalse(self.draft(choice)['ok'])
    def test_approval_revoked_after_preflight_is_not_saved(self):
        from unittest.mock import patch
        mode=self.add_mode('审批切换',approved=True);approval=self.service.recovery_mode_approvals.active(mode['id'],1)
        choice=dict(policy='approved_mode',mode_id=mode['id'],revision=1,approval_id=approval['approval_id'],mode_sha256=approval['mode_sha256'])
        original=self.service.maintenance_store.create_recovery_draft
        def create(*args,**kwargs):
            self.service.recovery_mode_approvals.revoke('uid:501','change-after-read',approval['approval_id'],lambda _:dict(role='admin',read_only=False),expected_approval_version=1)
            return original(*args,**kwargs)
        with patch.object(self.service.maintenance_store,'create_recovery_draft',side_effect=create):self.assertFalse(self.draft(choice)['ok'])
        self.assertFalse(any(k.startswith('maintenance-recovery-draft:') for k in self.service.tasks.checkpoints(self.task['id'])))
    def test_other_administrator_cannot_read_original_actors_draft(self):
        from controller.rpc import Principal
        value=self.draft(dict(policy='manual'))['result']
        request=dict(version=1,id='other',method='maintenance.recovery.draft.get',params=dict(task_id=self.task['id'],draft_id=value['draft_id']))
        self.assertFalse(self.service.handle(request,Principal('uid:other','admin'))['ok'])

    def test_drafts_are_bounded_and_excluded_from_original_task_result(self):
        from unittest.mock import patch
        with patch('controller.maintenance_tasks.MAX_RECOVERY_DRAFT_COUNT',2,create=True):
            first=self.draft(dict(policy='manual'));second=self.draft(dict(policy='manual'));third=self.draft(dict(policy='manual'))
        self.assertTrue(first['ok'],first);self.assertTrue(second['ok'],second);self.assertFalse(third['ok'])
        result=self.call('tasks.result',dict(task_id=self.task['id']))
        self.assertTrue(result['ok'],result);self.assertIn('maintenance-plan',result['result'])
        self.assertFalse(any(key.startswith('maintenance-recovery-draft:') for key in result['result']))
        self.assertTrue(self.call('maintenance.recovery.draft.get',dict(task_id=self.task['id'],draft_id=first['result']['draft_id']))['ok'])
        self.assertTrue(self.locks())

    def test_record_can_be_read_in_readonly_service_but_new_draft_is_rejected(self):
        value=self.draft(dict(policy='manual'))['result'];self.service.read_only=True
        read=self.call('maintenance.recovery.draft.get',dict(task_id=self.task['id'],draft_id=value['draft_id']))
        self.assertTrue(read['ok'],read);self.assertEqual(read['result'],value)
        self.assertFalse(self.draft(dict(policy='manual'))['ok'])

    def test_connection_changed_during_final_authority_cannot_save_draft(self):
        from unittest.mock import patch
        original=self.service.maintenance_store.create_recovery_draft
        def create(task,actor,choice,preflight,authority,source,**kwargs):
            calls=[]
            def changing(who):
                calls.append(True)
                if len(calls)==4:
                    self.fleet['peers']['worker']['host']='192.0.2.99';self.write('fleet.json',self.fleet)
                return authority(who)
            return original(task,actor,choice,preflight,changing,source,**kwargs)
        with patch.object(self.service.maintenance_store,'create_recovery_draft',side_effect=create):self.assertFalse(self.draft(dict(policy='manual'))['ok'])
        self.assertFalse(any(key.startswith('maintenance-recovery-draft:') for key in self.service.tasks.checkpoints(self.task['id'])))

    def test_database_writer_and_draft_do_not_deadlock_on_authority(self):
        import threading
        import time
        from unittest.mock import patch
        from controller.daemon import ControllerServer
        self.daemon_lock.close();server=ControllerServer(self.root,self.service,roles={501:'admin'})
        original=self.service.maintenance_store.create_recovery_draft;ready=threading.Event();proceed=threading.Event();done=threading.Event();errors=[];threads=[]
        def writer():
            try:
                with self.service.tasks.connect(write=True,exclusive=True):
                    ready.set();proceed.wait(3);self.service.maintenance_authority('uid:501')
                done.set()
            except Exception as error:errors.append(error)
        def create(*args,**kwargs):
            thread=threading.Thread(target=writer);threads.append(thread);thread.start();self.assertTrue(ready.wait(2))
            timer=threading.Timer(.15,proceed.set);timer.start();threads.append(timer)
            return original(*args,**kwargs)
        try:
            started=time.monotonic()
            with patch.object(self.service.maintenance_store,'create_recovery_draft',side_effect=create):result=self.draft(dict(policy='manual'))
            self.assertTrue(result['ok'],result);self.assertLess(time.monotonic()-started,2);self.assertTrue(done.wait(2));self.assertFalse(errors)
        finally:
            proceed.set()
            for thread in threads:thread.join(6)
            server.server.server_close();server.lock.close()

    def test_actual_draft_serializes_role_revocation_until_after_commit(self):
        import threading
        from unittest.mock import patch
        from controller.daemon import ControllerServer
        self.daemon_lock.close();server=ControllerServer(self.root,self.service,roles={501:'admin'})
        started=threading.Event();finished=threading.Event();threads=[];original=self.service.maintenance_store.create_recovery_draft
        def revoke():started.set();server.roles[501]='viewer';finished.set()
        def create(task,actor,choice,preflight,authority,source,**kwargs):
            def watched(plan,checked):
                source(plan,checked)
                if not threads:
                    thread=threading.Thread(target=revoke);threads.append(thread);thread.start();self.assertTrue(started.wait(2));self.assertFalse(finished.wait(.1))
            return original(task,actor,choice,preflight,authority,watched,**kwargs)
        try:
            with patch.object(self.service.maintenance_store,'create_recovery_draft',side_effect=create):self.draft(dict(policy='manual'))
            self.assertTrue(finished.wait(2));self.assertEqual(server.roles[501],'viewer')
            self.assertEqual(sum(k.startswith('maintenance-recovery-draft:') for k in self.service.tasks.checkpoints(self.task['id'])),1)
        finally:
            for thread in threads:thread.join(3)
            server.server.server_close();server.lock.close()

    def test_capability_does_not_advertise_draft_without_guard(self):
        self.service.recovery_draft_guard=None
        self.assertFalse(self.call('system.capabilities',{})['result']['maintenance_recovery_drafts'])
        self.assertFalse(self.call('system.capabilities',{})['result']['maintenance_recovery_draft_withdraw'])
        from contextlib import nullcontext
        self.service.recovery_draft_guard=nullcontext
        caps=self.call('system.capabilities',{})['result'];self.assertTrue(caps['maintenance_recovery_drafts']);self.assertEqual(caps['maintenance_recovery_draft_protocol'],3)
        self.assertTrue(caps['maintenance_recovery_draft_withdraw'])
        self.service.read_only=True
        self.assertFalse(self.call('system.capabilities',{})['result']['maintenance_recovery_drafts'])
        self.assertFalse(self.call('system.capabilities',{})['result']['maintenance_recovery_draft_withdraw'])

    def test_missing_guard_rejects_draft_without_writes(self):
        self.service.recovery_draft_guard=None
        self.assertFalse(self.draft(dict(policy='manual'))['ok'])
        self.assertFalse(any(key.startswith('maintenance-recovery-draft:') for key in self.service.tasks.checkpoints(self.task['id'])))
    def test_revoked_during_second_source_check_cannot_save_draft(self):
        from unittest.mock import patch
        original=self.service.maintenance_store.create_recovery_draft
        def create(task,actor,choice,preflight,authority,source,**kwargs):
            calls=[]
            def changing(plan,checked):
                source(plan,checked);calls.append(True)
                if len(calls)==2:self.service.role_lookup=lambda _: 'viewer'
            return original(task,actor,choice,preflight,authority,changing,**kwargs)
        with patch.object(self.service.maintenance_store,'create_recovery_draft',side_effect=create):self.assertFalse(self.draft(dict(policy='manual'))['ok'])
        self.assertFalse(any(key.startswith('maintenance-recovery-draft:') for key in self.service.tasks.checkpoints(self.task['id'])))

    def test_revoked_during_source_check_cannot_save_draft(self):
        from unittest.mock import patch
        original=self.service.maintenance_store.create_recovery_draft
        def create(task,actor,choice,preflight,authority,source,**kwargs):
            def changing(plan,checked):
                source(plan,checked);self.service.role_lookup=lambda _: 'viewer'
            return original(task,actor,choice,preflight,authority,changing,**kwargs)
        with patch.object(self.service.maintenance_store,'create_recovery_draft',side_effect=create):self.assertFalse(self.draft(dict(policy='manual'))['ok'])
        self.assertFalse(any(key.startswith('maintenance-recovery-draft:') for key in self.service.tasks.checkpoints(self.task['id'])))

    def test_nonadmin_wrong_approval_and_missing_locks_are_rejected(self):
        self.assertFalse(self.draft(dict(policy='manual'),role='viewer')['ok'])
        mode=self.add_mode('其他',approved=True);approval=self.service.recovery_mode_approvals.active(mode['id'],1)
        choice=dict(policy='approved_mode',mode_id=mode['id'],revision=1,approval_id='f'*32,mode_sha256=approval['mode_sha256'])
        self.assertFalse(self.draft(choice)['ok'])
        with self.service.tasks.connect(write=True) as db:db.execute('DELETE FROM resource_locks WHERE task_id=? AND resource=?',(self.task['id'],self.plan['impact']['required_locks'][0]))
        self.assertFalse(self.draft(dict(policy='manual'))['ok'])

if __name__=='__main__':unittest.main()
