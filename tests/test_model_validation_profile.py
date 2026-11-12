"""实际模型验证使用明确目标参数和逐节点预算，不改变在线服务。"""
import copy
import unittest

from core.model_validation import model_validation_profile, model_validation_budget

GIB = 1024**3


def recipe():
    return {'protected': False, 'parameters': {'worker': {
        'model': '/models/main', 'served_model_name': 'registered-model',
        'distributed_executor_backend': 'uni', 'tensor_parallel_size': 1,
        'max_model_len': 65536, 'gpu_memory_utilization': .65}}}


class ModelValidationProfileTests(unittest.TestCase):
    def test_profile_binds_exact_context_memory_and_fixed_offline_model_path(self):
        original = recipe(); before = copy.deepcopy(original)
        profile = model_validation_profile(original)
        self.assertEqual(original, before)
        self.assertEqual(profile['version'], 1)
        self.assertEqual(profile['node_id'], 'worker')
        args = profile['engine_args']
        self.assertEqual(args['model'], '/model')
        self.assertEqual(args['max_model_len'], 65536)
        self.assertEqual(args['gpu_memory_utilization'], .65)
        self.assertEqual(args['distributed_executor_backend'], 'uni')
        self.assertEqual(args['tensor_parallel_size'], 1)
        self.assertEqual(args['pipeline_parallel_size'], 1)
        self.assertFalse(args['trust_remote_code'])
        self.assertTrue(args['enforce_eager'])
        self.assertEqual(args['max_num_seqs'], 1)
        self.assertEqual(profile['target_parameters'], original['parameters']['worker'])
        self.assertEqual(profile['test'], {'prompt': '1 + 1 =', 'expected': '2', 'max_tokens': 8, 'temperature': 0, 'seed': 0})

    def test_missing_backend_or_target_parameter_cannot_be_guessed(self):
        for field in ('distributed_executor_backend', 'max_model_len', 'gpu_memory_utilization'):
            item = recipe(); del item['parameters']['worker'][field]
            with self.subTest(field=field), self.assertRaises(ValueError): model_validation_profile(item)

    def test_current_single_node_driver_rejects_distributed_recipe(self):
        for backend in ('ray', 'mp'):
            item = recipe(); item['parameters']['worker']['distributed_executor_backend'] = backend
            with self.subTest(backend=backend), self.assertRaises(ValueError): model_validation_profile(item)
        item = recipe(); item['parameters']['head'] = dict(item['parameters']['worker'])
        with self.assertRaises(ValueError): model_validation_profile(item)

    def test_protection_and_unknown_execution_fields_cannot_be_overridden(self):
        for change in ({'trust_remote_code': True}, {'model': 'https://unregistered.invalid/model'}, {'shell': 'arbitrary'}):
            item = recipe(); item['parameters']['worker'].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError): model_validation_profile(item)
        item = recipe(); item['protected'] = True
        with self.assertRaises(ValueError): model_validation_profile(item)

    def test_boolean_parallelism_and_memory_are_not_numeric_parameters(self):
        for field in ('tensor_parallel_size', 'pipeline_parallel_size', 'gpu_memory_utilization', 'max_model_len'):
            item = recipe(); item['parameters']['worker'][field] = True
            with self.subTest(field=field), self.assertRaises(ValueError): model_validation_profile(item)

    def test_dtype_and_quantization_targets_are_preserved(self):
        item = recipe(); item['parameters']['worker'].update(dtype='bfloat16', quantization='modelopt')
        args = model_validation_profile(item)['engine_args']
        self.assertEqual(args['dtype'], 'bfloat16'); self.assertEqual(args['quantization'], 'modelopt')

    def test_budget_reserves_host_memory_instead_of_summing_nodes(self):
        profile = model_validation_profile(recipe())
        budget = model_validation_budget(profile, {'total': 120*GIB, 'available': 114*GIB})
        self.assertEqual(budget, {'model_budget_bytes': 78*GIB, 'host_reserve_bytes': 16*GIB, 'required_available_bytes': 94*GIB, 'container_memory_bytes': 86*GIB, 'abort_available_below_bytes': 12*GIB})
        with self.assertRaises(ValueError): model_validation_budget(profile, {'total': 120*GIB, 'available': 93*GIB})

    def test_unknown_invalid_or_boolean_resource_observation_refuses_admission(self):
        profile = model_validation_profile(recipe())
        for memory in ({}, {'total': 120*GIB}, {'total': True, 'available': 114*GIB}, {'total': 120*GIB, 'available': None}, {'total': 120*GIB, 'available': 121*GIB}):
            with self.subTest(memory=memory), self.assertRaises(ValueError): model_validation_budget(profile, memory)

    def test_forged_or_partial_profile_cannot_change_gpu_budget(self):
        profile = model_validation_profile(recipe())
        for change in ({'version': 2}, {'node_id': []}, {'target_parameters': None}, {'engine_args': {'gpu_memory_utilization': .01}}, {'target_parameters': {'gpu_memory_utilization': .01}}):
            value = dict(profile, **change)
            with self.subTest(change=change), self.assertRaises(ValueError): model_validation_budget(value, {'total': 120*GIB, 'available': 114*GIB})


if __name__ == '__main__':
    unittest.main()
