"""节点容量只读取已登记Spark并绑定目录修订；失败保留未知。"""
import copy
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from agents.storage_inventory import collect
from controller.fleet import FleetReader
from controller.rpc import RPCService,Principal
from core.node_storage import validate_storage


def value():return collect(dict(kind='spark'),docker_reader=lambda **_:dict(LayersSize=0,Images=[]))


class NodeStorageRPCTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name).resolve();self.service=RPCService(self.root)
        self.document=dict(version=1,nodes={'head':dict(label='测试节点',role='spark',reserved_memory_gib=0),'guard':dict(label='业务保护节点',role='guard',reserved_memory_gib=0)},services={})
        self.service.registry.save(self.document,0);self.admin=Principal('admin','admin')
    def call(self,method='storage.node',params=None,principal=None):
        return self.service.handle(dict(version=1,id='node-storage',method=method,params=dict(node_id='head',registry_revision=1) if params is None else params),principal or self.admin)

    def test_explicit_capability_and_admin_readonly_query(self):
        self.assertTrue(self.call('system.capabilities',{})['result'].get('node_storage'))
        self.service.read_only=True
        with patch.object(self.service.fleet,'storage_inventory',return_value=value()) as reader:
            result=self.call();self.assertTrue(result['ok'],result);self.assertEqual(result['result']['status'],'available');self.assertEqual(result['result']['registry_revision'],1);reader.assert_called_once_with('head')
        self.assertIsNone(result['result']['storage']['categories']['model_weights']['observed_logical_bytes'])

    def test_viewer_unknown_node_wrong_revision_and_extra_path_do_not_query(self):
        with patch.object(self.service.fleet,'storage_inventory',side_effect=AssertionError('不得查询')):
            for role in ['viewer','operator']:self.assertEqual(self.call(principal=Principal(role,role))['error']['code'],'forbidden')
            for params in [dict(node_id='missing',registry_revision=1),dict(node_id='guard',registry_revision=1),dict(node_id='head',registry_revision=2),dict(node_id='head',registry_revision=1,path='/')]:self.assertFalse(self.call(params=params)['ok'])

    def test_old_node_failure_is_unavailable_not_offline_or_zero(self):
        with patch.object(self.service.fleet,'storage_inventory',side_effect=ValueError('旧节点未提供该方法')):
            result=self.call();self.assertTrue(result['ok'],result);r=result['result'];self.assertEqual(r['status'],'unavailable');self.assertIsNone(r['storage']);self.assertNotIn('online',r)

    def test_missing_transport_configuration_is_a_structured_unknown(self):
        result=self.call();self.assertTrue(result['ok'],result);self.assertEqual(result['result']['status'],'unavailable');self.assertIsNone(result['result']['storage'])

    def test_unhashable_protocol_arrays_are_clean_validation_errors(self):
        for entry in [{},[]]:
            data=value();data['limitations']=[entry]
            with self.subTest(entry=entry),self.assertRaises(ValueError):validate_storage(data)

    def test_known_nonempty_root_cannot_be_reported_as_complete_zero_totals(self):
        model=self.root/'model';model.mkdir();(model/'file').write_bytes(b'weights');info=model.stat()
        actual=collect(dict(kind='spark',storage_roots={'model':dict(category='model_weights',path=str(model),identity=dict(device=info.st_dev,inode=info.st_ino))}),docker_reader=lambda **_:dict(LayersSize=0,Images=[]));validate_storage(actual)
        for target in ['category','total']:
            bad=copy.deepcopy(actual);counts=bad['categories']['model_weights'] if target=='category' else bad['unique_registered_files']
            for key in ['observed_logical_bytes','observed_allocated_bytes','observed_files']:counts[key]=0
            with self.subTest(target=target),self.assertRaises(ValueError):validate_storage(bad)

    def test_complete_roots_require_their_registered_filesystem_data(self):
        model=self.root/'model';model.mkdir();info=model.stat()
        data=collect(dict(kind='spark',storage_roots={'model':dict(category='model_weights',path=str(model),identity=dict(device=info.st_dev,inode=info.st_ino))}),docker_reader=lambda **_:dict(LayersSize=0,Images=[]))
        for systems in [[],[dict(device=info.st_dev+1,total_bytes=100,available_bytes=50)]]:
            bad=copy.deepcopy(data);bad['filesystems']=systems
            with self.subTest(systems=systems),self.assertRaises(ValueError):validate_storage(bad)

    def test_global_unique_counts_must_also_match_known_category_unions(self):
        roots={}
        for key in ['models_a','models_b']:
            model=self.root/key;model.mkdir();(model/'weight').write_bytes(b'weights');info=model.stat()
            roots[key]=dict(category='model_weights',path=str(model),identity=dict(device=info.st_dev,inode=info.st_ino))
        actual=collect(dict(kind='spark',storage_roots=roots),docker_reader=lambda **_:dict(LayersSize=0,Images=[]));validate_storage(actual)
        self.assertEqual(actual['categories']['model_weights']['observed_logical_bytes'],14)
        for target in ['unique_registered_files','category']:
            bad=copy.deepcopy(actual);summary=bad[target] if target!='category' else bad['categories']['model_weights']
            for key in ['observed_logical_bytes','observed_allocated_bytes','observed_files']:summary[key]=bad['roots']['models_a'][key]
            with self.subTest(target=target),self.assertRaises(ValueError):validate_storage(bad)

    def test_registry_change_during_query_rejects_original_result(self):
        def changed(node):
            doc=copy.deepcopy(self.document);doc['nodes']['head']['label']='新修订';self.service.registry.save(doc,1);return value()
        with patch.object(self.service.fleet,'storage_inventory',side_effect=changed):self.assertFalse(self.call()['ok'])

    def test_schema_rejects_ambiguous_metrics_and_unknown_fields(self):
        original=value();validate_storage(original)
        for field,changed in [('schema_version',2),('complete',1),('scope','whole_disk'),('sampled_at',float('inf')),('roots',[]),('unknown',True)]:
            bad=copy.deepcopy(original);bad[field]=changed
            with self.subTest(field=field),self.assertRaises(ValueError):validate_storage(bad)
        bad=copy.deepcopy(original);bad['categories']['node_logs']['observed_logical_bytes']=0
        with self.assertRaises(ValueError):validate_storage(bad)

    def test_transport_query_pins_node_and_only_sends_fixed_storage_request(self):
        (self.root/'fleet.json').write_text(json.dumps(dict(version=1,local_node='head',peers={})));(self.root/'fleet.json').chmod(0o600);calls=[]
        def runner(command,**kwargs):
            request=json.loads(kwargs['input']);calls.append(request);return subprocess.CompletedProcess(command,0,json.dumps(dict(version=1,ok=True,result=dict(node_id='head',online=True,observed_at=100,storage=value()))),'')
        fleet=FleetReader(self.root,home=self.root,runner=runner);result=fleet.storage_inventory('head');self.assertTrue(result['supported']);self.assertEqual(calls,[dict(version=1,method='storage.inventory',params={})])
        with patch.object(fleet,'weight_identity',side_effect=['a'*64,'a'*64,'b'*64]):
            with self.assertRaises(ValueError):fleet.storage_inventory('head')
