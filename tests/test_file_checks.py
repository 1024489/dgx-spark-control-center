"""权重校验以持久任务建立本地基线，失败、取消及未知读取不得发布成功。"""
import copy
import hashlib
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from controller.file_checks import FileCheckStore, ModelFileChecks
from controller.recipes import RecipeStore
from core.database import canonical
from core.model_sources import resolve_model_source
from core.registry import RegistryStore
from test_model_sources import source_nodes
from test_registry import document


class FakeWeightFleet:
    def __init__(self, sources):
        self.members = {node: member for source in sources.values() for node, member in source['members'].items()}
        self.data = {node: b'original-weights' for node in self.members}
        self.busy = False; self.error = False; self.after_hash = lambda: None; self.bad_bytes = False; self.settled=set(); self.index_sha=None

    def weight_identity(self,node): return '0'*64

    def weight_manifest(self, node, binding, expected, **kwargs):
        member = self.members[node]
        self.assert_expected(member, binding, expected)
        file = {'name': 'model.safetensors', 'size': len(self.data[node]),
                'identity': {'device':1,'inode':2,'size':len(self.data[node]),'mtime_ns':3,'ctime_ns':4}}
        index=None if self.index_sha is None else {'name':'model.safetensors.index.json','sha256':self.index_sha,'tensor_count':1,
                                                  'identity':{'device':1,'inode':3,'size':12,'mtime_ns':3,'ctime_ns':4}}
        result = {'version':1,'format':'safetensors_single' if index is None else 'safetensors_sharded','source':expected,'index':index,'files':[file],
                  'total_bytes':file['size'],'weights_verified':False,'trusted_source':False}
        return dict(result,manifest_sha256=hashlib.sha256(canonical(result).encode()).hexdigest())

    def assert_expected(self, member, binding, expected):
        if binding != member['binding'] or expected['container_id'] != member['container_id']: raise ValueError('测试来源不符')

    def weight_hash(self, node, binding, expected, manifest_sha256, file_index, request_id=None, **kwargs):
        if (node,request_id) in self.settled: raise ValueError('晚到请求已关闭')
        if self.error: raise ValueError('模拟远端回执未确认')
        manifest=self.weight_manifest(node,binding,expected)
        if manifest['manifest_sha256'] != manifest_sha256 or file_index != 0: raise ValueError('测试清单不符')
        self.after_hash()
        return {'manifest_sha256':manifest_sha256,'file_index':0,'file':manifest['files'][0],
                'sha256':hashlib.sha256(self.data[node]).hexdigest(),'bytes_hashed':1 if self.bad_bytes else len(self.data[node]),
                'trusted_source':False,'cache_advice_used':False}

    def weight_busy(self, node):
        if self.busy is None: raise ValueError('状态未知')
        return self.busy

    def weight_settle(self,node,request_id,**kwargs):
        busy=self.weight_busy(node)
        if not busy: self.settled.add((node,request_id))
        return busy


class FileCheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/'control.sqlite'; self.recipes=RecipeStore(self.path); self.registry=RegistryStore(self.path)
        self.registered=self.registry.save(document(),0)
        nodes=source_nodes()
        for value in nodes.values(): value['observed_at']=time.time()
        self.source=resolve_model_source(self.registered,nodes,'chat1'); self.sources={'chat1':self.source}
        payload={'service_id':'chat1','catalog_revision':1,'source_fingerprint':self.source['fingerprint'],
                 'document':{'name':'文件校验草稿','description':'','overrides':{}}}
        task=self.recipes.save_recipe('uid:501','recipe',payload,self.source)
        self.recipe=self.recipes.checkpoints(task['id'])['recipe']
        self.store=FileCheckStore(self.path); self.fleet=FakeWeightFleet(self.sources)
        self.checks=ModelFileChecks(self.store,self.recipes,self.registry,self.fleet,lambda service,revision:self.sources[service])

    def submit(self,key='check',baseline=None):
        plan=self.checks.preview(self.recipe['id'],1,baseline)
        payload={'recipe_id':self.recipe['id'],'revision':1,'plan_sha256':plan['plan_sha256']}
        if baseline is not None: payload['baseline_task_id']=baseline
        return self.store.submit_check('uid:501',key,payload,plan)

    def test_preview_is_metadata_only_and_submission_atomically_pins_plan_and_recipe(self):
        plan=self.checks.preview(self.recipe['id'],1)
        self.assertFalse(plan['trusted_source']); self.assertEqual(plan['total_bytes'],len(b'original-weights'))
        self.assertEqual(len(self.store.list()),1)
        task=self.submit(); self.assertEqual(task['status'],'queued')
        self.assertEqual(self.store.checkpoints(task['id'])['weight-plan']['plan_sha256'],plan['plan_sha256'])
        with self.store.connect() as db: self.assertEqual(db.execute('SELECT COUNT(*) FROM weight_check_refs').fetchone()[0],1)

    def test_complete_capture_publishes_local_baseline_without_marking_recipe_deployable(self):
        task=self.submit(); self.checks.run(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'succeeded')
        baseline=self.store.baseline(task['id'])
        self.assertEqual(baseline['mode'],'capture'); self.assertFalse(baseline['trusted_source'])
        self.assertTrue(baseline['complete']); self.assertIsNone(baseline['matches_baseline'])
        self.assertFalse(self.recipes.get_recipe(self.recipe['id'],1)['deployable'])
        with self.store.connect() as db: self.assertEqual(db.execute('SELECT COUNT(*) FROM resource_locks').fetchone()[0],0)

    def test_compare_uses_exact_baseline_and_detects_changed_content_even_with_same_metadata(self):
        first=self.submit(); self.checks.run(first['id'])
        compared=self.submit('compare',first['id']); self.checks.run(compared['id'])
        self.assertTrue(self.store.baseline(compared['id'])['matches_baseline'])
        self.fleet.data['n1']=b'changed--weights'
        changed=self.submit('changed',first['id']); self.checks.run(changed['id'])
        self.assertEqual(self.store.get(changed['id'])['status'],'failed')
        self.assertFalse(self.store.checkpoints(changed['id'])['weight-result']['matches_baseline'])
        with self.assertRaises(ValueError): self.store.baseline(changed['id'])
        self.assertTrue(self.store.baseline(first['id'])['complete'])

    def test_repeated_key_returns_original_task_and_conflicting_payload_is_rejected(self):
        task=self.submit(); self.assertEqual(self.submit()['id'],task['id'])
        plan=self.checks.preview(self.recipe['id'],1)
        bad=dict(task['payload'],plan_sha256='0'*64)
        with self.assertRaisesRegex(ValueError,'幂等'): self.store.submit_check('uid:501','check',bad,plan)

    def test_stale_catalog_or_plan_rejects_before_acceptance(self):
        plan=self.checks.preview(self.recipe['id'],1)
        payload={'recipe_id':self.recipe['id'],'revision':1,'plan_sha256':'0'*64}
        with self.assertRaises(ValueError): self.store.submit_check('uid:501','bad-plan',payload,plan)
        self.registry.save(document(),1); payload['plan_sha256']=plan['plan_sha256']
        with self.assertRaisesRegex(ValueError,'目录'): self.store.submit_check('uid:501','bad-catalog',payload,plan)
        self.assertIsNone(self.store.find('uid:501','bad-catalog'))

    def test_cancel_during_file_read_finishes_only_after_reader_returns(self):
        task=self.submit(); self.fleet.after_hash=lambda:self.store.request_cancel(task['id'])
        self.checks.run(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'cancelled')
        with self.assertRaises(ValueError): self.store.baseline(task['id'])

    def test_unknown_remote_reader_keeps_lock_until_kernel_status_is_confirmed_idle(self):
        task=self.submit(); self.fleet.error=True; self.fleet.busy=True
        self.checks.run(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'needs_attention')
        with self.store.connect() as db: self.assertGreater(db.execute('SELECT COUNT(*) FROM resource_locks').fetchone()[0],0)
        self.fleet.busy=None; self.checks.reconcile()
        self.assertEqual(self.store.get(task['id'])['status'],'needs_attention')
        self.fleet.busy=False; self.checks.reconcile()
        self.assertEqual(self.store.get(task['id'])['status'],'failed')
        with self.store.connect() as db: self.assertEqual(db.execute('SELECT COUNT(*) FROM resource_locks').fetchone()[0],0)

    def test_interrupted_controller_never_resumes_hash_or_publishes_partial_baseline(self):
        task=self.submit(); self.store.claim(task['id'],['node:n1']); self.store.transition(task['id'],'running','测试读取中')
        self.store.reconcile_interrupted(); self.checks.reconcile()
        self.assertEqual(self.store.get(task['id'])['status'],'failed')
        with self.assertRaises(ValueError): self.store.baseline(task['id'])

    def test_wrong_byte_count_cannot_publish_complete_record(self):
        task=self.submit(); self.fleet.bad_bytes=True; self.checks.run(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'failed')
        with self.assertRaises(ValueError): self.store.baseline(task['id'])

    def test_baseline_write_failure_rolls_back_success_and_baseline_together(self):
        task=self.submit()
        with self.store.connect(write=True) as db:
            db.execute("CREATE TRIGGER fail_baseline BEFORE INSERT ON weight_baselines BEGIN SELECT RAISE(ABORT,'模拟基线回执失败'); END")
        self.checks.run(task['id'])
        self.assertNotEqual(self.store.get(task['id'])['status'],'succeeded')
        with self.assertRaises(ValueError): self.store.baseline(task['id'])

    def test_withdrawn_request_cannot_enter_weight_queue(self):
        plan=self.checks.preview(self.recipe['id'],1)
        payload={'recipe_id':self.recipe['id'],'revision':1,'plan_sha256':plan['plan_sha256']}
        self.store.withdraw('uid:501','withdrawn','verify_model_files',payload)
        with self.assertRaisesRegex(ValueError,'撤销'): self.store.submit_check('uid:501','withdrawn',payload,plan)

    def test_cancel_race_at_final_commit_does_not_create_a_baseline(self):
        task=self.submit(); complete=self.store.complete_check
        def cancel(task_id,result):
            self.store.request_cancel(task_id); return complete(task_id,result)
        self.store.complete_check=cancel; self.checks.run(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'cancelled')
        with self.assertRaises(ValueError): self.store.baseline(task['id'])

    def test_idle_after_unknown_call_closes_every_planned_request_before_releasing_locks(self):
        task=self.submit(); self.fleet.error=True; self.fleet.busy=False
        self.checks.run(task['id'])
        self.assertEqual(self.store.get(task['id'])['status'],'failed')
        self.assertEqual(len(self.fleet.settled),1)
        node,request_id=next(iter(self.fleet.settled)); self.assertEqual(node,'n1'); self.assertEqual(len(request_id),64)

    def test_changed_index_content_cannot_match_baseline_even_if_weight_bytes_are_equal(self):
        self.fleet.index_sha='a'*64
        first=self.submit(); self.checks.run(first['id'])
        self.fleet.index_sha='b'*64
        compared=self.submit('changed-index',first['id']); self.checks.run(compared['id'])
        self.assertEqual(self.store.get(compared['id'])['status'],'failed')
        self.assertFalse(self.store.checkpoints(compared['id'])['weight-result']['matches_baseline'])

    def test_pair_requires_both_actual_nodes_before_publishing_complete_baseline(self):
        nodes=source_nodes()
        for value in nodes.values(): value['observed_at']=time.time()
        source=resolve_model_source(self.registered,nodes,'pair'); self.sources['pair']=source
        payload={'service_id':'pair','catalog_revision':1,'source_fingerprint':source['fingerprint'],
                 'document':{'name':'双机完整文件','description':'','overrides':{}}}
        saved=self.recipes.save_recipe('uid:501','pair-recipe',payload,source)
        self.recipe=self.recipes.checkpoints(saved['id'])['recipe']; self.fleet=FakeWeightFleet({'pair':source})
        self.checks=ModelFileChecks(self.store,self.recipes,self.registry,self.fleet,lambda service,revision:self.sources[service])
        task=self.submit('pair-check'); self.checks.run(task['id'])
        result=self.store.baseline(task['id'])
        self.assertEqual(set(result['nodes']),{'n1','n2'}); self.assertEqual(result['total_bytes'],2*len(b'original-weights'))
