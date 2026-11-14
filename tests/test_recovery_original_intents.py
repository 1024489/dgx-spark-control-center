"""从真实维护父任务检查点还原原始固定意图，不执行节点操作。"""
import copy
import unittest
import test_maintenance_preparation as fixture

class RecoveryOriginalIntentsTests(unittest.TestCase):
    def setUp(self):
        self.f=fixture.PreparedServicesTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.f.execute();self.task=self.f.task['id'];self.store=self.f.service.maintenance_store
        self.saved=self.store.checkpoints(self.task);self.plan=self.f.plan
    def extract(self,saved=None):
        from controller.maintenance_power import recovery_original_intents
        return recovery_original_intents(self.plan,self.task,self.saved if saved is None else saved)
    def test_extracts_all_recorded_node_and_preparation_requests_exactly(self):
        result=self.extract();original=[]
        for name,value in self.saved.items():
            if name.startswith('node-intent:'):original.append(dict(kind='action',params=value['params']))
            if name.startswith('maintenance-preparation-intent:'):original.append(dict(kind='maintenance.prepare',params=value['request']['params']))
        self.assertGreater(len(original),3)
        self.assertEqual({v['params']['action_id'] for values in result.values() for v in values},{v['params']['action_id'] for v in original})
        for value in original:self.assertIn(value,result[value['params']['node_id']])
        self.assertEqual(set(result),set(self.plan['preparation']['roles'].values()))
    def test_rejects_tampered_checkpoint_name_task_node_and_extra_fields(self):
        name=next(k for k in self.saved if k.startswith('node-intent:'));item=self.saved[name]
        variants=[]
        v=copy.deepcopy(self.saved);v['node-intent:'+'f'*32]=v.pop(name);variants.append(v)
        for field,value in [('task_id','c'*32),('node_id','unknown'),('generation','other'),('unexpected','x')]:
            v=copy.deepcopy(self.saved);v[name]['params'][field]=value;variants.append(v)
        for value in variants:
            with self.subTest(value=value[name] if name in value else 'name'),self.assertRaises(ValueError):self.extract(value)
    def test_rejects_duplicate_ids_wrong_kind_and_incomplete_wrapper(self):
        name=next(k for k in self.saved if k.startswith('maintenance-preparation-intent:'))
        for mutation in ('duplicate','method','wrapper'):
            v=copy.deepcopy(self.saved)
            if mutation=='duplicate':
                other=next(k for k in v if k.startswith('node-intent:'));v[name]['request']['params']['action_id']=v[other]['params']['action_id']
            elif mutation=='method':v[name]['request']['method']='shell'
            else:del v[name]['request']
            with self.subTest(mutation=mutation),self.assertRaises(ValueError):self.extract(v)
    def test_rejects_action_outside_original_plan_and_duplicate_operation(self):
        name=next(k for k in self.saved if k.startswith('node-intent:') and self.saved[k]['params']['operation']=='stop')
        changed=copy.deepcopy(self.saved);changed[name]['params']['target']='unregistered'
        with self.assertRaises(ValueError):self.extract(changed)
        changed=copy.deepcopy(self.saved);duplicate=copy.deepcopy(changed[name]);duplicate['params']['action_id']='f'*32;duplicate['id']='f'*32;changed['node-intent:'+'f'*32]=duplicate
        with self.assertRaises(ValueError):self.extract(changed)
    def test_power_intent_is_extracted_from_real_parent_without_replay(self):
        import test_maintenance_power
        f=test_maintenance_power.MaintenancePowerTests();f.setUp();self.addCleanup(f.doCleanups)
        f.perform();saved=f.service.maintenance_store.checkpoints(f.task['id'])
        from controller.maintenance_power import recovery_original_intents
        result=recovery_original_intents(f.plan,f.task['id'],saved)
        original=saved['maintenance-intent:worker']['request']['params']
        self.assertIn(dict(kind='power.schedule',params=original),result['worker'])
        self.assertEqual(f.power_effects,[('worker','power.schedule')])
        changed=copy.deepcopy(saved);changed['maintenance-intent:worker']['request']['params']['action']='poweroff'
        with self.assertRaises(ValueError):recovery_original_intents(f.plan,f.task['id'],changed)
