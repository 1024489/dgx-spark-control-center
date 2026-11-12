"""依赖规则来自明确后端；旧配方保留严格四包规则。"""
import copy
import unittest

from core.runtime_requirements import dependency_requirements
from controller.recipes import validate_document
import test_recipes as recipe_fixture


class DependencyRulesTests(unittest.TestCase):
    def test_undeclared_backend_retains_legacy_without_guessing(self):
        self.assertIsNone(dependency_requirements({'n1':{'tensor_parallel_size':1}}))

    def test_explicit_single_node_backend_makes_ray_optional(self):
        for backend in ('uni','mp'):
            params={'n1':{'distributed_executor_backend':backend,'tensor_parallel_size':1}}
            before=copy.deepcopy(params); result=dependency_requirements(params)
            self.assertEqual(result,{'rules_version':1,'nodes':{'n1':{'backend':backend,'required_packages':['vllm','torch','transformers'],'optional_packages':['ray']}}})
            self.assertEqual(params,before)

    def test_ray_is_required_on_each_explicit_ray_member(self):
        params={node:{'distributed_executor_backend':'ray'} for node in ('n1','n2')}
        result=dependency_requirements(params)
        self.assertEqual(set(result['nodes']),{'n1','n2'})
        for value in result['nodes'].values():
            self.assertEqual(value['required_packages'],['vllm','torch','transformers','ray'])
            self.assertEqual(value['optional_packages'],[])

    def test_unknown_mixed_or_unsupported_topology_is_rejected(self):
        invalid=[{},*({'n1':{'distributed_executor_backend':value}} for value in (None,True,'auto','external_launcher','shell')),
                 {'n1':{'distributed_executor_backend':'uni','tensor_parallel_size':2}},
                 {'n1':{'distributed_executor_backend':'uni','pipeline_parallel_size':True}},
                 {'n1':{'distributed_executor_backend':'uni'},'n2':{'distributed_executor_backend':'uni'}},
                 {'n1':{'distributed_executor_backend':'mp'},'n2':{'distributed_executor_backend':'mp'}},
                 {'n1':{'distributed_executor_backend':'ray'},'n2':{}},
                 {'n1':{'distributed_executor_backend':'ray'},'n2':{'distributed_executor_backend':'mp'}}]
        for params in invalid:
            with self.subTest(params=params),self.assertRaises(ValueError): dependency_requirements(params)

    def test_protected_service_cannot_override_backend(self):
        source={'members':{'n1':{'parameters':{'tensor_parallel_size':1}}}}
        document={'name':'保护服务','description':'','overrides':{'n1':{'distributed_executor_backend':'uni'}}}
        with self.assertRaises(ValueError): validate_document(document,source,{'protected':True})


class RecipeBackendTests(unittest.TestCase):
    setUp=recipe_fixture.RecipeTests.setUp
    save=recipe_fixture.RecipeTests.save
    result=recipe_fixture.RecipeTests.result

    def test_declared_backend_is_new_revision_without_changing_source_or_old_recipe(self):
        first=self.result(self.save()); payload=copy.deepcopy(self.payload)
        payload.update(recipe_id=first['id'],expected_revision=1)
        payload['document']['overrides']={'n1':{'distributed_executor_backend':'uni'}}
        second=self.result(self.save('backend',payload))
        self.assertEqual(second['revision'],2)
        self.assertEqual(second['parameters']['n1']['distributed_executor_backend'],'uni')
        self.assertEqual(second['source_id'],first['source_id']); self.assertEqual(second['source_revision'],first['source_revision'])
        self.assertEqual(self.store.get_recipe(first['id'],1),first)

    def test_invalid_backend_never_creates_configuration_task(self):
        for value in ('auto','external_launcher','shell',None,True):
            payload=copy.deepcopy(self.payload); payload['document']['overrides']={'n1':{'distributed_executor_backend':value}}
            with self.subTest(value=value),self.assertRaises(ValueError): self.save('bad-'+str(value),payload)
        self.assertEqual(self.store.list(),[])
