"""固定原迁移协议；混合文件组仍可查原事务，不返回备份正文。"""
import json
import unittest
from unittest.mock import patch

from agents.control_rpc import ControlNode
import test_ingress_migration as fixture


class IngressMigrationRPCTests(unittest.TestCase):
    def setUp(self):
        self.f=fixture.IngressMigrationTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.node=self.f.fixture.node;self.source=self.f.preview()['source_sha256']
        self.base=dict(node_id='head',generation=self.node.policy['generation'],component_digest=self.f.component_digest,migration_id=fixture.ID,source_sha256=self.source)
        self.sequence=0

    def node_now(self):
        node=ControlNode(json.loads((self.f.fixture.state/'policy.json').read_text()),self.f.fixture.state)
        node.component_root=self.node.component_root;return node

    def call(self,operation,**extra):
        if operation in ('prepare','apply','rollback'):
            self.sequence+=1;extra=dict(command_revision=self.sequence,command_key=f'{self.sequence:032x}',**extra)
        return self.node_now().handle(dict(version=1,id='original-migration',method='ingress.migration.'+operation,params=dict(self.base,**extra)))

    def prepare(self):
        value=self.call('prepare',expected_boot=fixture.BOOT);self.assertTrue(value['ok'],value)
        return value['result']['status']['plan_sha256']

    def test_original_find_before_prepare_is_readonly_and_does_not_fabricate_a_plan(self):
        before=self.f.contents();value=self.call('find');self.assertTrue(value['ok'],value)
        self.assertFalse(value['result']['found']);self.assertIsNone(value['result']['status'])
        self.assertEqual(self.f.contents(),before);self.assertFalse(self.f.plan_path.exists())
        self.assertFalse((self.f.fixture.state/'actions.sqlite').exists())

    def test_fixed_prepare_apply_status_and_explicit_rollback_keep_original_binding(self):
        sha=self.prepare();saved=self.f.plan_path.read_bytes()
        for operation,phase in [('apply','installed_closed'),('rollback','rolled_back')]:
            value=self.call(operation,plan_sha256=sha,expected_boot=fixture.BOOT)
            self.assertTrue(value['ok'],value);self.assertEqual(value['result']['status']['phase'],phase)
            self.assertEqual(value['result']['source_sha256'],self.source)
            self.assertEqual(self.call('status',plan_sha256=sha)['result']['status']['phase'],phase)
        self.assertEqual(self.f.plan_path.read_bytes(),saved)
        self.assertNotIn('before',self.call('find')['result']);self.assertNotIn('after',self.call('find')['result'])

    def test_lost_prepare_receipt_is_found_without_resending_prepare_or_changing_backup(self):
        self.prepare();saved=self.f.plan_path.read_bytes()
        with patch.object(self.f.cls,'prepare',side_effect=AssertionError('查询不得重发准备')):
            result=self.call('find');self.assertTrue(result['ok'],result)
        self.assertTrue(result['result']['found']);self.assertEqual(result['result']['status']['phase'],'prepared')
        self.assertEqual(self.f.plan_path.read_bytes(),saved)

    def test_partial_pins_failure_still_allows_only_bound_status_and_explicit_resume(self):
        sha=self.prepare();fired=[]
        def fault(_self,stage):
            if stage=='after:implementation' and not fired:fired.append(stage);raise InterruptedError('夹具中断')
        original=self.f.cls.__init__
        def init(value,*args,**kwargs):original(value,*args,**kwargs);value.fault=lambda stage:fault(value,stage)
        with patch.object(self.f.cls,'__init__',init):self.assertFalse(self.call('apply',plan_sha256=sha,expected_boot=fixture.BOOT)['ok'])
        self.assertEqual(fired,['after:implementation'])
        caps=self.node_now().handle(dict(version=1,id='normal-caps',method='capabilities',params={}))
        self.assertFalse(caps['ok'])
        status=self.call('find');self.assertTrue(status['ok'],status);self.assertEqual(status['result']['status']['phase'],'needs_attention')
        self.assertTrue(self.call('apply',plan_sha256=sha,expected_boot=fixture.BOOT)['result']['status']['installed'])

    def test_changed_identity_source_digest_or_plan_is_rejected_without_writing(self):
        sha=self.prepare();before=self.f.contents();saved=self.f.plan_path.read_bytes()
        for key,value in [('node_id','worker'),('generation','other'),('component_digest','f'*64),('migration_id','f'*32),('source_sha256','f'*64)]:
            original=self.base[key];self.base[key]=value
            with self.subTest(key=key):self.assertFalse(self.call('apply',plan_sha256=sha,expected_boot=fixture.BOOT)['ok']);self.assertFalse(self.call('find')['ok'])
            self.base[key]=original
        self.assertFalse(self.call('apply',plan_sha256='f'*64,expected_boot=fixture.BOOT)['ok'])
        self.assertEqual(self.f.contents(),before);self.assertEqual(self.f.plan_path.read_bytes(),saved)

    def test_new_boot_requires_explicit_current_confirmation_and_queries_do_not_write(self):
        sha=self.prepare();self.f.boot='aaaaaaaa-1111-4111-8111-111111111111';before=self.f.contents()
        self.assertFalse(self.call('apply',plan_sha256=sha,expected_boot=fixture.BOOT)['ok'])
        result=self.call('status',plan_sha256=sha);self.assertTrue(result['ok'],result)
        self.assertEqual(result['result']['status']['current_boot'],self.f.boot);self.assertEqual(self.f.contents(),before)
        self.assertTrue(self.call('apply',plan_sha256=sha,expected_boot=self.f.boot)['ok'])

    def test_repeat_internal_prepare_with_wrong_current_boot_is_rejected(self):
        self.f.prepare();before=self.f.plan_path.read_bytes()
        with self.assertRaises(ValueError):self.f.migration.prepare(fixture.ID,self.f.precheck['source_sha256'],'aaaaaaaa-1111-4111-8111-111111111111')
        self.assertEqual(self.f.plan_path.read_bytes(),before)

    def test_existing_plan_requires_nonnull_exact_hash_for_every_explicit_operation(self):
        self.prepare();before=self.f.contents();saved=self.f.plan_path.read_bytes()
        for operation in ('apply','rollback','status'):
            extra={} if operation=='status' else dict(expected_boot=fixture.BOOT)
            with self.subTest(operation=operation):
                self.assertFalse(self.call(operation,plan_sha256=None,**extra)['ok'])
                with self.assertRaises(ValueError):getattr(self.f.migration,operation)(fixture.ID,None,*(() if operation=='status' else (fixture.BOOT,)))
        self.assertEqual(self.f.contents(),before);self.assertEqual(self.f.plan_path.read_bytes(),saved)

    def test_unknown_fields_methods_and_non_head_requests_never_create_a_plan(self):
        before=self.f.contents()
        for operation,extra in [('prepare',dict(expected_boot=fixture.BOOT,path='/elsewhere')),('status',dict(plan_sha256=None)),('find',dict(expected_boot=fixture.BOOT)),('open',{}),('apply',dict(plan_sha256='a'*64))]:
            with self.subTest(operation=operation):self.assertFalse(self.call(operation,**extra)['ok'])
        self.assertEqual(self.f.contents(),before);self.assertFalse(self.f.plan_path.exists())
        node=self.node_now();node.policy['role']='worker'
        self.assertFalse(node.handle(dict(version=1,id='worker-rejected',method='ingress.migration.find',params=self.base))['ok'])
