"""新依赖结论保留原探针失败，不能改写历史或跳过必需包和清理。"""
import copy
import unittest

from controller.file_checks import sha
import test_recipe_runtime as fixture


class RuntimeDependencyTests(unittest.TestCase):
    setUp=fixture.RecipeRuntimeTests.setUp
    call=fixture.RecipeRuntimeTests.call
    locks=fixture.RecipeRuntimeTests.locks

    def declare(self,backend):
        source=self.recipe['source']
        payload={'service_id':self.recipe['service_id'],'catalog_revision':source['registry_revision'],'source_fingerprint':source['fingerprint'],
                 'recipe_id':self.recipe['id'],'expected_revision':self.recipe['revision'],
                 'document':{'name':'明确后端配方','description':'','overrides':{'n1':{'distributed_executor_backend':backend}}}}
        task=self.service.recipes.save_recipe(self.admin.identity,'backend-'+backend,payload,source)
        self.recipe=self.service.recipes.checkpoints(task['id'])['recipe']
        plan=self.service.recipe_assessments.preview(self.recipe['id'],self.recipe['revision'],self.baseline_id)
        payload={key:plan[key] for key in ('recipe_id','revision','baseline_task_id','plan_sha256')}
        task=self.service.assessment_store.submit_assessment(self.admin.identity,'assessment-'+backend,payload,plan)
        self.service.recipe_assessments.run(task['id']); self.assessment_id=task['id']
        return self.checks.preview(self.recipe['id'],self.recipe['revision'],self.assessment_id)

    def submit(self,plan,key='declared-runtime'):
        payload={key:plan[key] for key in ('recipe_id','revision','assessment_task_id','control_generation','plan_sha256')}
        return self.store.submit_runtime(self.admin.identity,key,payload,plan)

    def observations(self,*,missing='ray',reason='imports_incomplete',cuda='13.0',cleanup=True,partial=False):
        def result(params):
            value=fixture.RuntimeTransport.result(params)
            value.update(status='failed',reason=reason,torch_cuda=cuda,cleanup_confirmed=cleanup)
            value['packages'][missing]={'imported':False,'version':None,'module_file':None,'error':'ModuleNotFoundError'}
            if partial: del value['python']
            return value
        self.transport.result=result

    def test_plan_binds_declared_backend_and_fixed_requirements(self):
        plan=self.declare('uni')
        self.assertEqual(plan['version'],2)
        self.assertEqual(plan['requirements']['nodes']['n1'],{'backend':'uni','required_packages':['vllm','torch','transformers'],'optional_packages':['ray']})
        changed=copy.deepcopy(plan); changed['requirements']['nodes']['n1']['required_packages']=[]
        changed['plan_sha256']=sha({key:value for key,value in changed.items() if key!='plan_sha256'})
        with self.assertRaises(ValueError): self.submit(changed)

    def test_optional_ray_failure_passes_only_required_imports_and_preserves_raw_failure(self):
        plan=self.declare('uni'); self.observations(); task=self.submit(plan); self.checks.run(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'succeeded'); self.assertEqual(self.locks(),0)
        report=self.store.runtime(task['id']); self.assertEqual(report['version'],2)
        self.assertEqual(report['outcome'],'required_imports_confirmed')
        self.assertEqual(report['nodes']['n1']['value']['status'],'failed')
        self.assertEqual(report['nodes']['n1']['value']['reason'],'imports_incomplete')
        self.assertEqual(report['dependency_checks']['n1'],{'status':'passed','probe_status':'failed','required_unavailable':[],'optional_unavailable':['ray']})
        self.assertTrue(all(report[key] is False for key in ('model_loaded','deployment_verified','deployable')))
        self.assertEqual(self.service.recipes.get_recipe(self.recipe['id'],self.recipe['revision']),self.recipe)

    def test_ray_backend_still_fails_when_ray_import_fails(self):
        plan=self.declare('ray'); self.observations(); task=self.submit(plan); self.checks.run(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'failed')
        report=self.store.runtime(task['id']); self.assertEqual(report['outcome'],'not_confirmed')
        self.assertEqual(report['dependency_checks']['n1']['required_unavailable'],['ray'])

    def test_missing_core_package_cannot_be_treated_as_optional(self):
        plan=self.declare('mp'); self.observations(missing='torch'); task=self.submit(plan); self.checks.run(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'failed')
        self.assertEqual(self.store.runtime(task['id'])['dependency_checks']['n1']['required_unavailable'],['torch'])

    def test_unknown_exit_or_cuda_declaration_cannot_be_promoted(self):
        plan=self.declare('uni')
        for key,values in (('interrupted',{'reason':'interrupted'}),('cuda',{'cuda':None})):
            with self.subTest(key=key):
                self.observations(**values); task=self.submit(plan,key); self.checks.run(task['id'])
                self.assertEqual(self.store.get(task['id'])['status'],'failed')
                self.assertEqual(self.store.runtime(task['id'])['outcome'],'not_confirmed')

    def test_partial_metadata_retains_original_locks(self):
        plan=self.declare('uni'); self.observations(partial=True); task=self.submit(plan); self.checks.run(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'needs_attention'); self.assertGreater(self.locks(),0)

    def test_optional_package_rule_cannot_bypass_unknown_cleanup(self):
        plan=self.declare('uni'); self.observations(cleanup=False); task=self.submit(plan); self.checks.run(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'needs_attention'); self.assertGreater(self.locks(),0)
        self.checks.run(task['id'])
        self.assertEqual([request['method'] for _,request in self.transport.calls],['runtime.probe','receipt'])

    def test_inconsistent_failed_probe_with_no_missing_packages_is_not_promoted(self):
        plan=self.declare('uni'); original=self.transport.result
        def inconsistent(params):
            value=original(params); value.update(status='failed',reason='imports_incomplete'); return value
        self.transport.result=inconsistent
        task=self.submit(plan); self.checks.run(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'failed')
        self.assertEqual(self.store.runtime(task['id'])['dependency_checks']['n1']['status'],'not_confirmed')

    def test_legacy_failure_remains_unchanged_after_new_rule_success(self):
        old_plan=self.checks.preview(self.recipe['id'],1,self.assessment_id); self.observations()
        old=self.submit(old_plan,'old-runtime'); self.checks.run(old['id'])
        before=self.store.checkpoints(old['id'])['runtime-result']; self.assertEqual(before['version'],1)
        self.assertEqual(self.store.get(old['id'])['status'],'failed')
        new_plan=self.declare('uni'); new=self.submit(new_plan,'new-runtime'); self.checks.run(new['id'])
        self.assertEqual(self.store.get(new['id'])['status'],'succeeded')
        self.assertEqual(self.store.checkpoints(old['id'])['runtime-result'],before)
        self.assertEqual(self.store.runtime(old['id'])['outcome'],'not_confirmed')

    def test_completed_four_package_probe_with_explicit_backend_keeps_exact_raw_result(self):
        plan=self.declare('uni'); task=self.submit(plan); self.checks.run(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'succeeded')
        report=self.store.runtime(task['id']); self.assertEqual(report['outcome'],'required_imports_confirmed')
        self.assertEqual(report['dependency_checks']['n1']['optional_unavailable'],[])
        self.assertEqual(report['nodes']['n1']['value']['status'],'succeeded')
