"""配方平台证据与部署资格分开，静态条件不代替隔离推理验证。"""
import copy
import unittest

from core.recipe_platform import assess_platform


def recipe():
    member={'container_id':'c'*64,'image_id':'sha256:'+'a'*64,'container_config_sha256':'b'*64,
            'model':{'config_sha256':'d'*64,'file_identity':{'device':1,'inode':2,'size':100,'mtime_ns':3}}}
    return {'source':{'members':{'n1':member}},'parameters':{'n1':{'max_model_len':32768}}}


def runtime(member=None):
    member=member or recipe()['source']['members']['n1']
    expected={key:member[key] for key in ('container_id','image_id','container_config_sha256')}
    expected.update(model_config_sha256=member['model']['config_sha256'],model_config_file_identity=member['model']['file_identity'])
    components={name:{'status':'read','path':'/opt/venv/lib/python3.12/site-packages/'+name+'/version.py','sha256':'e'*64,'version':version}
                for name,version in (('vllm','0.31.0'),('torch','2.15.0'),('transformers','5.17.0'))}
    components['torch']['cuda']='13.4'; components['ray']={'status':'unavailable','reason':'fixed_runtime_file_not_found'}
    return {'version':1,'origin':'registered_container_literal_files','source':expected,
            'host':{'system':'Linux','architecture':'aarch64','kernel':'6.11.0-test','boot_id':'11111111-2222-3333-4444-555555555555',
                    'gpus':[{'name':'NVIDIA GB10','driver_version':'580.178.04','compute_capability':'12.1'}]},
            'image':{'id':member['image_id'],'architecture':'arm64','os':'linux','repo_digests':[]},
            'model':{'config_sha256':member['model']['config_sha256'],'model_type':'qwen3_5','architectures':['Qwen3_5ForConditionalGeneration'],
                     'dtype':'bfloat16','max_position_embeddings':65536},
            'components':components,'complete':True,'deployment_verified':False}


class RecipePlatformTests(unittest.TestCase):
    def assess(self,value=None,configuration=None):
        return assess_platform(configuration or recipe(),value or {'n1':runtime()})

    def test_all_static_conditions_still_require_isolated_validation(self):
        value=self.assess()
        self.assertEqual(value['outcome'],'requires_validation')
        self.assertFalse(value['deployable']); self.assertFalse(value['deployment_verified'])
        self.assertEqual(next(check['status'] for check in value['checks'] if check['id']=='isolated_validation'),'unknown')
        self.assertTrue(all(check['status']=='passed' for check in value['checks'] if check['id']!='isolated_validation'))

    def test_runtime_source_or_claimed_deployment_cannot_be_rebound(self):
        for changes in ({'source':{}},{'deployment_verified':True},{'version':True},{'complete':'yes'},{'secret':'must-not-return'}):
            with self.subTest(changes=changes),self.assertRaises(ValueError): self.assess({'n1':dict(runtime(),**changes)})
        with self.assertRaises(ValueError): self.assess({'n2':runtime()})

    def test_host_or_image_architecture_mismatch_is_a_blocker(self):
        for section,field,wrong in (('host','system','Windows'),('host','architecture','x86_64'),('image','architecture','amd64'),('image','os','windows')):
            value=runtime(); value[section][field]=wrong
            with self.subTest(section=section,field=field): self.assertEqual(self.assess({'n1':value})['outcome'],'blocked')

    def test_unknown_gpu_or_image_metadata_is_never_zero_or_passed(self):
        value=runtime(); value['host']['gpus']=None; value['host']['gpu_error']='gpu_metadata_unavailable'; value['image']['architecture']=None; value['complete']=False
        report=self.assess({'n1':value})
        self.assertEqual(report['outcome'],'requires_validation')
        for key in ('gpu_target','cuda_driver','image_platform'):
            self.assertEqual(next(check['status'] for check in report['checks'] if check['id']==key),'unknown')

    def test_cuda_driver_check_is_only_a_branch_condition(self):
        value=runtime(); value['host']['gpus'][0]['driver_version']='579.99.0'
        self.assertEqual(self.assess({'n1':value})['outcome'],'blocked')
        value['components']['torch']['cuda']='14.0'; value['host']['gpus'][0]['driver_version']='999.1'
        report=self.assess({'n1':value})
        self.assertEqual(next(check['status'] for check in report['checks'] if check['id']=='cuda_driver'),'unknown')
        self.assertFalse(report['deployable'])

    def test_context_exceeding_declared_limit_is_blocked_and_missing_limit_is_unknown(self):
        configuration=recipe(); configuration['parameters']['n1']['max_model_len']=131072
        self.assertEqual(self.assess(configuration=configuration)['outcome'],'blocked')
        value=runtime(); value['model']['max_position_embeddings']=None
        report=self.assess({'n1':value})
        self.assertEqual(next(check['status'] for check in report['checks'] if check['id']=='declared_context'),'unknown')

    def test_multi_node_image_and_package_differences_are_explicit(self):
        configuration=recipe(); member=copy.deepcopy(configuration['source']['members']['n1']); member['image_id']='sha256:'+'f'*64
        configuration['source']['members']['n2']=member; configuration['parameters']['n2']=copy.deepcopy(configuration['parameters']['n1'])
        values={'n1':runtime(),'n2':runtime(member)}
        values['n2']['components']['torch']['version']='2.13.0'
        report=self.assess(values,configuration)
        self.assertEqual(report['outcome'],'blocked')
        self.assertEqual(next(check['status'] for check in report['checks'] if check['id']=='distributed_environment'),'blocked')

    def test_missing_package_version_keeps_metadata_incomplete(self):
        value=runtime(); value['components']['transformers'].pop('version'); value['complete']=False
        report=self.assess({'n1':value})
        self.assertEqual(next(check['status'] for check in report['checks'] if check['id']=='package_declarations'),'unknown')
        self.assertFalse(report['deployable'])

    def test_unexpected_component_data_and_ill_formed_gpu_are_rejected(self):
        for section,field,value in (('host','gpus',[{'name':'GB10','driver_version':'secret','compute_capability':'12.1'}]),
                                    ('components','vllm',{'status':'read','path':'/safe','sha256':'e'*64,'version':'1.0','token':'must-not-return'})):
            metadata=runtime(); metadata[section][field]=value
            with self.subTest(section=section),self.assertRaises(ValueError): self.assess({'n1':metadata})

    def test_non_object_component_is_a_protocol_failure(self):
        for component in (None,[],True):
            value=runtime(); value['components']['vllm']=component
            with self.subTest(component=component),self.assertRaises(ValueError): self.assess({'n1':value})

    def test_distributed_model_config_and_package_file_differences_are_blockers(self):
        configuration=recipe(); member=copy.deepcopy(configuration['source']['members']['n1'])
        member['model']['config_sha256']='f'*64; configuration['source']['members']['n2']=member
        configuration['parameters']['n2']=copy.deepcopy(configuration['parameters']['n1'])
        self.assertEqual(self.assess({'n1':runtime(),'n2':runtime(member)},configuration)['outcome'],'blocked')
        member['model']['config_sha256']='d'*64; values={'n1':runtime(),'n2':runtime(member)}
        values['n2']['components']['torch']['sha256']='f'*64
        self.assertEqual(self.assess(values,configuration)['outcome'],'blocked')

    def test_daemon_local_image_ids_do_not_prove_different_platform_image_contents(self):
        configuration=recipe(); member=copy.deepcopy(configuration['source']['members']['n1']); member['image_id']='sha256:'+'f'*64
        configuration['source']['members']['n2']=member; configuration['parameters']['n2']=copy.deepcopy(configuration['parameters']['n1'])
        values={'n1':runtime(),'n2':runtime(member)}
        report=self.assess(values,configuration)
        self.assertEqual(report['outcome'],'requires_validation')
        self.assertEqual(next(check['status'] for check in report['checks'] if check['id']=='distributed_environment'),'unknown')
        self.assertEqual(values['n2']['source']['image_id'],member['image_id'])
