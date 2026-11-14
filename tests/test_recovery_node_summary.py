"""父任务快照、当前节点启动身份与联锁结果只读汇总。"""
import copy
import unittest
from unittest.mock import patch
import test_recovery_original_snapshot as fixture

class RecoveryNodeSummaryTests(unittest.TestCase):
    def setUp(self):
        self.f=fixture.RecoveryOriginalSnapshotTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.calls=[];self.after=lambda node:None
        for node in ('head','worker','business'):self.f.f.bad[node]=dict(component_version='0.16.0',maintenance_recovery_interlock_protocol=1,maintenance_recovery_interlocks=True)
    def interlocks(self,node,task,boot,actions):
        self.calls.append((node,task,boot,copy.deepcopy(actions)));self.after(node)
        from controller.power_transport import fingerprint
        client=self.f.executor.transport.client();caps=client.capabilities(node)
        return dict(source=dict(node_id=node,transport_pin=self.f.executor.transport.pin(client,node),component_version=caps['component_version'],component_digest=caps['component_digest'],control_sha256=fingerprint(client.control),generation='owner-one'),evidence=dict(node_id=node,current_boot=boot,execution_available=False,services_restored=False,business_verified=False))
    def inspect(self):
        with patch.object(self.f.f.service.fleet,'collect',side_effect=lambda nodes,**kwargs:self.f.f.reader.collect(nodes)),patch.object(self.f.executor.transport,'recovery_interlocks',side_effect=self.interlocks):
            return self.f.executor.inspect_original_node_interlocks(self.f.task,'uid:501')
    def test_three_nodes_bind_original_actions_and_do_not_authorize(self):
        value=self.inspect();self.assertEqual(set(value['nodes']),{'head','worker','business'});self.assertEqual(len(self.calls),3)
        snapshot=self.f.snapshot()
        for node,task,boot,actions in self.calls:
            self.assertEqual(task,self.f.task);self.assertEqual(actions,snapshot['intents'][node]);self.assertEqual(value['nodes'][node]['evidence']['current_boot'],boot)
        self.assertFalse(value['execution_available']);self.assertFalse(value['services_restored']);self.assertFalse(value['business_verified'])
    def test_changed_parent_locks_or_checkpoints_cannot_return_evidence(self):
        def change(node):
            if node=='worker':
                with self.f.f.service.tasks.connect(write=True) as db:db.execute('DELETE FROM resource_locks WHERE task_id=? AND resource=?',(self.f.task,self.f.f.plan['impact']['required_locks'][0]))
        self.after=change
        with self.assertRaises(ValueError):self.inspect()
    def test_changed_boot_between_initial_and_final_sampling_is_rejected(self):
        def change(node):
            if node=='worker':self.f.f.reader.values['head']['resources']['boot_id']='ffffffff-1111-4111-8111-111111111111'
        self.after=change
        with self.assertRaises(ValueError):self.inspect()
    def test_revoked_admin_during_sampling_is_rejected(self):
        self.after=lambda node:setattr(self.f.f,'actor_role','viewer') if node=='worker' else None
        with self.assertRaises(ValueError):self.inspect()
    def test_offline_or_stale_node_is_rejected_before_queries(self):
        for state in ('offline','invalid_boot'):
            self.f.f.reader.values['head']['online']=state!='offline'
            self.f.f.reader.values['head']['resources']['boot_id']=None if state=='invalid_boot' else '00000001-1111-4111-8111-111111111111'
            with self.subTest(state=state),self.assertRaises(ValueError):self.inspect()
        self.assertEqual(self.calls,[])
    def test_control_change_during_remote_reads_is_rejected(self):
        def change(node):
            if node=='worker':
                self.f.f.control['power_maintenance']=False;self.f.f.write('control.json',self.f.f.control)
        self.after=change
        with self.assertRaises(ValueError):self.inspect()
    def test_component_change_during_final_recheck_is_rejected(self):
        seen=[0]
        def change(node,method):
            if node=='worker' and method=='capabilities':
                seen[0]+=1
                if seen[0]>=1:self.f.f.bad[node]['component_digest']='f'*64
        self.f.f.after=change
        with self.assertRaises(ValueError):self.inspect()
    def test_background_observation_refresh_does_not_change_original_intents(self):
        def change(node):
            if node=='worker':
                with self.f.f.service.tasks.connect(write=True) as db:
                    db.execute('INSERT OR REPLACE INTO task_checkpoints VALUES (?,?,?)',(self.f.task,'maintenance-observation','{}'))
        self.after=change
        self.assertEqual(self.inspect()['parent_task_id'],self.f.task)
    def test_unknown_checkpoint_change_is_rejected(self):
        def change(node):
            if node=='worker':
                with self.f.f.service.tasks.connect(write=True) as db:db.execute('INSERT INTO task_checkpoints VALUES (?,?,?)',(self.f.task,'unexpected-change','{}'))
        self.after=change
        with self.assertRaises(ValueError):self.inspect()
    def test_revocation_during_final_local_source_cannot_return_evidence(self):
        original=self.f.executor.original_interlocks_snapshot;done=[False]
        def snapshot(*args,**kwargs):
            value=original(*args,**kwargs)
            if done[0]:self.f.f.actor_role='viewer'
            done[0]=True
            return value
        with patch.object(self.f.executor,'original_interlocks_snapshot',side_effect=snapshot):
            with self.assertRaises(ValueError):self.inspect()
    def test_final_authority_wait_cannot_return_expired_summary(self):
        snapshot=self.f.executor.original_interlocks_snapshot;permission=self.f.executor.store.permission;after_snapshot=[False];expired=[False];count=[0]
        def snapped(*args,**kwargs):
            value=snapshot(*args,**kwargs);count[0]+=1
            if count[0]==2:after_snapshot[0]=True
            return value
        def checked(*args,**kwargs):
            value=permission(*args,**kwargs)
            if after_snapshot[0]:expired[0]=True
            return value
        with patch.object(self.f.executor,'original_interlocks_snapshot',side_effect=snapped),patch.object(self.f.executor.store,'permission',side_effect=checked),patch('controller.maintenance_power.time.monotonic',side_effect=lambda:61.0 if expired[0] else 0.0):
            with self.assertRaises(ValueError):self.inspect()
    def test_final_authority_change_of_control_source_is_rejected(self):
        snapshot=self.f.executor.original_interlocks_snapshot;permission=self.f.executor.store.permission;after_snapshot=[False];count=[0]
        def snapped(*args,**kwargs):
            value=snapshot(*args,**kwargs);count[0]+=1
            if count[0]==2:after_snapshot[0]=True
            return value
        def checked(*args,**kwargs):
            value=permission(*args,**kwargs)
            if after_snapshot[0]:self.f.f.control['power_maintenance']=False;self.f.f.write('control.json',self.f.f.control)
            return value
        with patch.object(self.f.executor,'original_interlocks_snapshot',side_effect=snapped),patch.object(self.f.executor.store,'permission',side_effect=checked):
            with self.assertRaises(ValueError):self.inspect()
    def test_current_runtime_observation_is_part_of_final_evidence(self):
        value=self.inspect();self.assertEqual(value['runtime']['blockers'],[])
        self.assertFalse(value['runtime']['services_restored']);self.assertFalse(value['runtime']['execution_available'])
    def test_opened_gate_during_sampling_is_reported_as_blocker(self):
        def change(node):
            if node=='worker':self.f.f.reader.values['head']['guard']['gates']['qwen']='open'
        self.after=change
        self.assertIn('entry_open:head:qwen',self.inspect()['runtime']['blockers'])
    def test_registry_change_during_sampling_is_rejected(self):
        def change(node):
            if node=='worker':
                import copy
                data=copy.deepcopy(self.f.f.doc);data['nodes']['head']['label']='changed';self.f.f.service.registry.save(data,1)
        self.after=change
        with self.assertRaises(ValueError):self.inspect()
    def test_runtime_sample_expiring_during_final_authority_is_rejected(self):
        original=self.f.executor.original_interlocks_snapshot;permission=self.f.executor.store.permission;clock=self.f.executor.store.clock;after_snapshot=[False];advance=[False];count=[0]
        def snapped(*args,**kwargs):
            value=original(*args,**kwargs);count[0]+=1
            if count[0]==2:after_snapshot[0]=True
            return value
        def checked(*args,**kwargs):
            value=permission(*args,**kwargs)
            if after_snapshot[0]:advance[0]=True
            return value
        with patch.object(self.f.executor,'original_interlocks_snapshot',side_effect=snapped),patch.object(self.f.executor.store,'permission',side_effect=checked),patch.object(self.f.executor.store,'clock',side_effect=lambda:clock()+40 if advance[0] else clock()):
            with self.assertRaises(ValueError):self.inspect()
    def test_final_pin_wait_cannot_hide_expired_runtime_sample(self):
        snapshot=self.f.executor.original_interlocks_snapshot;permission=self.f.executor.store.permission;pin=self.f.executor.transport.pin;after_snapshot=[False];last_permission=[False];expired=[False];count=[0]
        def snapped(*args,**kwargs):
            value=snapshot(*args,**kwargs);count[0]+=1
            if count[0]==2:after_snapshot[0]=True
            return value
        def checked(*args,**kwargs):
            value=permission(*args,**kwargs)
            if after_snapshot[0]:last_permission[0]=True
            return value
        def delayed(*args,**kwargs):
            value=pin(*args,**kwargs)
            if last_permission[0]:expired[0]=True
            return value
        with patch.object(self.f.executor,'original_interlocks_snapshot',side_effect=snapped),patch.object(self.f.executor.store,'permission',side_effect=checked),patch.object(self.f.executor.transport,'pin',side_effect=delayed),patch('controller.maintenance_power.time.monotonic',side_effect=lambda:40.0 if expired[0] else 0.0):
            with self.assertRaises(ValueError):self.inspect()
