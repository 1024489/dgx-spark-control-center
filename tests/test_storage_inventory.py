"""节点登记目录只统计元数据；重叠、硬链接、稀疏文件及未知口径明确。"""
import hashlib
import json
import os
import http.client
import socket
import time
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agents import storage_inventory as storage
from agents.node_rpc import ReadOnlyNode
from core.node_storage import validate_storage


class StorageInventoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='node-storage-');self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name).resolve();self.models=self.root/'models';self.models.mkdir()
        self.policy=dict(version=1,node_id='head',kind='spark',legacy_root=str(self.root),files={},observers={})
        for name in ['remote_agent.py','resources.py','production_routes.py','power_control.py']:
            p=self.root/name;p.write_text('# 固定只读入口\n');self.policy['files'][name]=hashlib.sha256(p.read_bytes()).hexdigest()

    def register(self,path=None,category='model_weights'):
        path=path or self.models;info=path.stat()
        return dict(category=category,path=str(path),identity=dict(device=info.st_dev,inode=info.st_ino))
    def docker(self):
        return dict(LayersSize=150,Images=[dict(Id='sha256:'+'a'*64,Size=100,SharedSize=50,Containers=1,Labels={'SECRET':'do-not-return'}),dict(Id='sha256:'+'b'*64,Size=100,SharedSize=50,Containers=0)],Volumes=[dict(Name='private-volume')])
    def collect(self,roots=None,**kwargs):
        value=storage.collect(dict(self.policy,storage_roots=roots if roots is not None else {'models':self.register()}),docker_reader=lambda **_:self.docker(),**kwargs)
        validate_storage(value);return value

    def test_overlapping_roots_and_hardlinks_have_deduplicated_node_totals(self):
        (self.models/'weight').write_bytes(b'weights');os.link(self.models/'weight',self.models/'same-weight')
        nested=self.models/'nested';nested.mkdir();(nested/'config').write_bytes(b'{}')
        value=self.collect({'models':self.register(),'overlap':self.register(nested)})
        self.assertTrue(value['complete'],value);total=value['unique_registered_files']
        self.assertEqual(total['observed_logical_bytes'],9);self.assertEqual(total['observed_files'],2)
        self.assertEqual(value['categories']['model_weights']['observed_logical_bytes'],9)
        self.assertTrue(total['overlap_detected']);self.assertEqual(total['nonexclusive_files'],1)
        self.assertEqual(value['roots']['models']['observed_files'],2)
        with patch('agents.storage_inventory.os.read',side_effect=AssertionError('只能统计元数据')):self.collect()

    def test_sparse_logical_bytes_and_allocated_blocks_are_separate(self):
        with (self.models/'sparse').open('wb') as stream:stream.truncate(32*1024*1024)
        value=self.collect();root=value['roots']['models'];self.assertEqual(root['observed_logical_bytes'],32*1024*1024)
        self.assertEqual(root['observed_allocated_bytes'],(self.models/'sparse').stat().st_blocks*512)
        self.assertIn('allocated_bytes_are_not_exclusive_reclaimable_bytes',value['limitations'])
        self.assertEqual(len(value['filesystems']),1)

    def test_symlinks_special_files_and_root_rebinding_are_not_followed(self):
        outside=self.root/'outside';outside.mkdir();(outside/'secret').write_bytes(b'do-not-count')
        (self.models/'link').symlink_to(outside,target_is_directory=True);os.mkfifo(self.models/'pipe')
        value=self.collect();self.assertFalse(value['complete']);self.assertEqual(value['roots']['models']['observed_files'],0)
        self.assertIn('symlink_skipped',value['roots']['models']['reasons'])
        registered=self.register();self.models.rename(self.root/'original');self.models.mkdir()
        value=self.collect({'models':registered});self.assertEqual(value['roots']['models']['status'],'unavailable')
        self.assertIsNone(value['categories']['model_weights']['observed_logical_bytes'])
        self.assertEqual((outside/'secret').read_bytes(),b'do-not-count')

    def test_unconfigured_categories_and_failed_docker_are_unknown_not_zero(self):
        value=self.collect({})
        for name in ['model_weights','node_logs','node_caches']:
            self.assertEqual(value['categories'][name]['status'],'not_configured');self.assertIsNone(value['categories'][name]['observed_logical_bytes'])
        def fail(**kwargs):raise OSError('Docker不可达')
        value=storage.collect(dict(self.policy,storage_roots={}),docker_reader=fail)
        self.assertEqual(value['docker_images']['status'],'unavailable');self.assertIsNone(value['docker_images']['layers_bytes'])

    def test_unsupported_node_does_not_scan_directories_or_contact_docker(self):
        result=storage.collect(dict(kind='dify'),docker_reader=lambda **_:self.fail('不应请求Docker'))
        validate_storage(result);self.assertFalse(result['supported']);self.assertIsNone(result['unique_registered_files'])

    def test_docker_layer_size_is_not_sum_of_image_sizes_and_private_fields_filtered(self):
        value=self.collect();images=value['docker_images'];self.assertEqual(images['layers_bytes'],150)
        self.assertEqual([x['unique_bytes'] for x in images['items']],[50,50]);self.assertNotIn('SECRET',str(value));self.assertNotIn('private-volume',str(value))
        data=self.docker();data['Images'][0]['SharedSize']=-1
        value=storage.collect(dict(self.policy,storage_roots={}),docker_reader=lambda **_:data)
        self.assertIsNone(value['docker_images']['items'][0]['unique_bytes']);self.assertEqual(value['docker_images']['status'],'partial')

    def test_scan_budget_and_changed_metadata_are_explicitly_incomplete(self):
        for i in range(10):(self.models/str(i)).write_bytes(b'x')
        value=self.collect(max_entries=3);self.assertFalse(value['complete']);self.assertIn('entry_budget_exceeded',value['roots']['models']['reasons'])
        self.assertLessEqual(value['unique_registered_files']['observed_files'],3)

    def test_policy_paths_and_fixed_node_rpc_do_not_accept_client_paths(self):
        node=ReadOnlyNode(dict(self.policy,storage_roots={'models':self.register()}))
        with patch('agents.storage_inventory.read_docker_usage',return_value=self.docker()),patch.object(Path,'home',return_value=self.root):
            value=node.handle(dict(version=1,method='storage.inventory',params={}))
        self.assertTrue(value['ok'],value);self.assertEqual(value['result']['node_id'],'head');self.assertIn('storage',value['result'])
        self.assertFalse(node.handle(dict(version=1,method='storage.inventory',params=dict(path=str(self.models))))['ok'])
        for change in [dict(path='/'),dict(path=str(self.root/'../secret')),dict(category='all_files'),dict(identity=dict(device=True,inode=1))]:
            spec=dict(self.register(),**change)
            with self.assertRaises(ValueError):ReadOnlyNode(dict(self.policy,storage_roots={'models':spec}))
        (self.root/'resources.py').write_text('changed')
        self.assertFalse(node.handle(dict(version=1,method='storage.inventory',params={}))['ok'])

    def test_double_slash_root_is_not_a_registered_subdirectory(self):
        root=Path('/').stat();spec=dict(self.register(),path='//',identity=dict(device=root.st_dev,inode=root.st_ino))
        with self.assertRaises(ValueError):storage.validate_roots({'whole-system':spec})

    def test_categories_overlap_without_claiming_sum_or_freeable_space(self):
        cache=self.root/'cache';cache.mkdir();(self.models/'weight').write_bytes(b'shared-data');os.link(self.models/'weight',cache/'reused')
        result=self.collect({'models':self.register(),'cache':self.register(cache,'node_caches')})
        self.assertEqual(result['unique_registered_files']['observed_logical_bytes'],11)
        self.assertEqual(result['categories']['node_caches']['observed_logical_bytes'],11)
        self.assertEqual(result['categories']['model_weights']['observed_logical_bytes'],11)
        self.assertIn('category_totals_can_overlap',result['limitations'])
        self.assertIn('directory_and_docker_metrics_may_overlap',result['limitations'])

    def test_real_local_http_is_fixed_bounded_and_detects_truncated_body(self):
        for truncated in [False,True]:
            with self.subTest(truncated=truncated):
                client,server=socket.socketpair();self.addCleanup(server.close);responses=[]
                body=json.dumps(self.docker()).encode();server.sendall(b'HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: '+str(len(body)+int(truncated)).encode()+b'\r\n\r\n'+body);server.shutdown(socket.SHUT_WR)
                connection=http.client.HTTPConnection('localhost');connection.sock=client;original=connection.getresponse
                def response():
                    value=original();responses.append(value);return value
                connection.getresponse=response
                if truncated:
                    with self.assertRaises(ValueError):storage.read_docker_usage(deadline=time.monotonic()+2,connection_factory=lambda **_:connection)
                else:self.assertEqual(storage.read_docker_usage(deadline=time.monotonic()+2,connection_factory=lambda **_:connection),self.docker())
                self.assertTrue(responses[0].isclosed());self.assertTrue(server.recv(4096).startswith(b'GET /system/df HTTP/1.1\r\n'))

    def test_time_budget_stops_scanning_and_never_starts_late_docker(self):
        (self.models/'data').write_bytes(b'x');calls=[];ticks=[]
        def clock():ticks.append(True);return 0 if len(ticks)<3 else 9
        value=storage.collect(dict(self.policy,storage_roots={'models':self.register()}),docker_reader=lambda **_:calls.append(True),clock=clock)
        self.assertFalse(value['complete']);self.assertIn('time_budget_exceeded',value['roots']['models']['reasons']);self.assertEqual(calls,[])

    def test_replaced_child_directory_is_not_followed_and_descriptors_close(self):
        child=self.models/'child';child.mkdir();outside=self.root/'outside';outside.mkdir();(outside/'secret').write_bytes(b'outside-content')
        original=os.open
        def replace(path,*args,**kwargs):
            if path=='child':child.rename(self.root/'old-child');child.symlink_to(outside,target_is_directory=True)
            return original(path,*args,**kwargs)
        with patch('agents.storage_inventory.os.open',side_effect=replace):value=self.collect()
        self.assertFalse(value['complete']);self.assertEqual(value['roots']['models']['observed_files'],0)
        before=len(os.listdir('/dev/fd'))
        for _ in range(10):self.collect()
        self.assertLessEqual(len(os.listdir('/dev/fd')),before)
