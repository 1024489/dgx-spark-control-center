"""维护恢复前对实时服务、队列和入口的只读判断。"""
import copy
import time
import unittest
import test_recovery_original_snapshot as fixture

class RecoveryRuntimeObservationTests(unittest.TestCase):
    def setUp(self):
        self.f=fixture.RecoveryOriginalSnapshotTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.plan=self.f.f.plan;self.roles=self.plan['preparation']['roles'];self.now=time.time()
        self.samples=self.f.f.reader.collect(list(self.roles.values()))
        self.boots={node:(sample['guard']['boot_id'] if node==self.roles['business'] else sample['resources']['boot_id']) for node,sample in self.samples.items()}
    def check(self):
        from controller.maintenance_evidence import recovery_runtime_observation
        return recovery_runtime_observation(self.plan,self.samples,self.boots,self.now)
    def test_drained_fixture_has_no_live_blockers_but_is_not_authorization(self):
        value=self.check();self.assertEqual(value['blockers'],[]);self.assertFalse(value['execution_available']);self.assertFalse(value['services_restored']);self.assertFalse(value['business_verified'])
        self.assertEqual(value['current_boot_ids'],self.boots)
    def test_open_gate_and_active_workflows_are_visible_blockers(self):
        self.samples['head']['guard']['gates']['qwen']='open';self.samples['business']['guard']['active_workflows']=2
        value=self.check();self.assertIn('entry_open:head:qwen',value['blockers']);self.assertIn('business_active:business',value['blockers'])
    def test_queue_and_unknown_status_do_not_look_idle(self):
        self.samples['head']['services']['qwen'].update(state='running',ready=True,num_requests_running=1,num_requests_waiting=0)
        self.samples['worker']['services']['embedding'].update(state='running',ready=True,num_requests_running=None)
        value=self.check();self.assertIn('queue_active:head:qwen',value['blockers']);self.assertIn('queue_unknown:worker:embedding',value['blockers'])
    def test_changed_boot_offline_and_stale_samples_are_rejected(self):
        original=copy.deepcopy(self.samples)
        for change in ('boot','offline','stale'):
            self.samples=copy.deepcopy(original)
            if change=='boot':self.samples['head']['resources']['boot_id']='ffffffff-1111-4111-8111-111111111111'
            elif change=='offline':self.samples['head']['online']=False
            else:self.samples['head']['observed_at']=self.now-60
            with self.subTest(change=change),self.assertRaises(ValueError):self.check()
    def test_unknown_entry_and_boolean_counter_are_blockers(self):
        self.samples['worker']['guard']['video']['blocked']=None;self.samples['business']['guard']['db_running']=False
        value=self.check();self.assertIn('entry_unknown:worker:video',value['blockers']);self.assertIn('business_unknown:business',value['blockers'])
    def test_registered_protected_embedding_queue_cannot_be_silently_ignored(self):
        import test_legacy
        self.plan=copy.deepcopy(self.plan);self.plan['registry']['services']['vector']=test_legacy.registry()['services']['vector']
        item=self.samples['head']['services']['protected.embedding']
        item.update(state='running',ready=True,num_requests_running=1,num_requests_waiting=0)
        self.assertIn('queue_active:head:protected.embedding',self.check()['blockers'])
        item['num_requests_running']=None
        self.assertIn('queue_unknown:head:protected.embedding',self.check()['blockers'])
    def test_unrecognized_running_observed_service_has_no_assumed_queue_contract(self):
        import test_legacy
        self.plan=copy.deepcopy(self.plan);service=copy.deepcopy(test_legacy.registry()['services']['vector']);service['members']={'head':'other_model'};self.plan['registry']['services']['other']=service
        self.samples['head']['services']['other_model']=dict(state='running',ready=True,num_requests_running=0,num_requests_waiting=0)
        self.assertIn('queue_unverified:head:other_model',self.check()['blockers'])
    def test_registered_fourth_node_is_unknown_when_not_sampled(self):
        import test_legacy
        from core.registry import validate_registry
        self.plan=copy.deepcopy(self.plan);registry=self.plan['registry'];registry['nodes']['extra']={'label':'extra','role':'spark','reserved_memory_gib':4}
        service=copy.deepcopy(test_legacy.registry()['services']['vector']);service.update(node='extra',members={'extra':'other_model'},allocations={'extra':{'gib':1}});registry['services']['extra_model']=service
        validate_registry({key:value for key,value in registry.items() if key!='revision'})
        value=self.check();self.assertIn('registered_service_unknown:extra_model',value['blockers']);self.assertIn('service_unknown:extra:other_model',value['blockers'])
