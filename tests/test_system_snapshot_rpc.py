"""节点/协调固定只读快照，登记及连接变化拒绝旧结果。"""
import copy,hashlib,json,subprocess,tempfile,time,unittest
from pathlib import Path
from unittest.mock import patch
from agents.node_rpc import ReadOnlyNode
from controller.fleet import FleetReader
from controller.rpc import RPCService,Principal
from test_system_versions import inventory


class SystemSnapshotRPCTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='system-snapshot-rpc-');self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name).resolve();self.service=RPCService(self.root)
        self.doc=dict(version=1,nodes={'head':dict(label='Spark测试节点',role='spark',reserved_memory_gib=0),'guard':dict(label='业务保护节点',role='guard',reserved_memory_gib=0)},services={});self.service.registry.save(self.doc,0)
    def call(self,params=None,role='viewer',method='maintenance.node'):
        return self.service.handle(dict(version=1,id='system-snapshot',method=method,params=dict(node_id='head',registry_revision=1) if params is None else params),Principal('uid:501',role))
    def reading(self):return dict(transport_pin='a'*64,inventory=inventory(time.time()-2))
    def test_capability_and_viewer_read_only_snapshot_never_create_task_or_lock(self):
        capabilities=self.call({},method='system.capabilities')['result']
        self.assertIs(capabilities.get('system_snapshots'),True);self.assertEqual(capabilities.get('system_snapshot_versions'),[2]);self.service.read_only=True
        with patch.object(self.service.fleet,'system_inventory',return_value=self.reading(),create=True) as read:
            result=self.call();self.assertTrue(result['ok'],result);v=result['result'];self.assertEqual(v['status'],'available');self.assertEqual(v['snapshot']['node_id'],'head');read.assert_called_once_with('head')
        with self.service.tasks.connect() as db:self.assertEqual(db.execute('select count(*) from tasks').fetchone()[0],0);self.assertEqual(db.execute('select count(*) from resource_locks').fetchone()[0],0)
    def test_bad_scope_revision_types_and_client_path_never_query(self):
        with patch.object(self.service.fleet,'system_inventory',side_effect=AssertionError('不得采集'),create=True):
            for p in [dict(node_id='guard',registry_revision=1),dict(node_id='head',registry_revision=2),dict(node_id='head',registry_revision=True),dict(node_id=[],registry_revision=1),dict(node_id='head',registry_revision=1,path='/')]:
                with self.subTest(params=p):self.assertFalse(self.call(p)['ok'])
    def test_old_node_or_missing_transport_is_unknown_not_offline(self):
        for cause in [ValueError('旧节点没有方法'),OSError('synthetic-private-path')]:
            with patch.object(self.service.fleet,'system_inventory',side_effect=cause,create=True):
                result=self.call();self.assertTrue(result['ok'],result);v=result['result'];self.assertEqual(v['status'],'unavailable');self.assertIsNone(v['snapshot']);self.assertNotIn('online',v);self.assertNotIn('synthetic-private-path',str(v))
    def test_stale_and_malformed_node_data_do_not_create_successful_snapshot(self):
        for item in [dict(transport_pin='a'*64,inventory=inventory(10)),dict(transport_pin='bad',inventory=inventory(time.time()-2)),dict(transport_pin='a'*64,inventory={})]:
            with patch.object(self.service.fleet,'system_inventory',return_value=item,create=True):
                result=self.call();self.assertTrue(result['ok'],result);self.assertEqual(result['result']['status'],'unavailable');self.assertIsNone(result['result']['snapshot'])
    def test_partial_unknown_is_explicitly_partial(self):
        report=self.reading();v=report['inventory'];v['values']['bios_version']=None;v['issues']['bios_version']='unavailable';v['complete']=False
        with patch.object(self.service.fleet,'system_inventory',return_value=report,create=True):
            r=self.call();self.assertTrue(r['ok'],r);self.assertEqual(r['result']['status'],'partial');self.assertIsNone(r['result']['snapshot']['inventory']['values']['bios_version'])
    def test_directory_change_during_sampling_does_not_return_original_result(self):
        def changed(node):
            doc=copy.deepcopy(self.doc);doc['nodes']['head']['label']='新目录';self.service.registry.save(doc,1);return self.reading()
        with patch.object(self.service.fleet,'system_inventory',side_effect=changed,create=True):self.assertFalse(self.call()['ok'])
    def test_fixed_fleet_request_and_connection_change_guard(self):
        file=self.root/'fleet.json';file.write_text(json.dumps(dict(version=1,local_node='head',peers={})));file.chmod(0o600);calls=[]
        def runner(command,**kwargs):
            request=json.loads(kwargs['input']);calls.append(request);return subprocess.CompletedProcess(command,0,json.dumps(dict(version=1,ok=True,result=dict(node_id='head',online=True,observed_at=time.time(),system=inventory(time.time()-2)))),'')
        fleet=FleetReader(self.root,home=self.root,runner=runner);result=fleet.system_inventory('head');self.assertEqual(calls,[dict(version=1,method='system.inventory',params={})]);self.assertEqual(len(result['transport_pin']),64)
        with patch.object(fleet,'weight_identity',side_effect=['a'*64,'a'*64,'b'*64]):
            with self.assertRaises(ValueError):fleet.system_inventory('head')
    def node(self):
        files={}
        for name in ('remote_agent.py','resources.py','production_routes.py','power_control.py'):
            file=self.root/name;file.write_text('# 固定只读夹具\n');files[name]=hashlib.sha256(file.read_bytes()).hexdigest()
        return ReadOnlyNode(dict(version=1,node_id='head',kind='spark',legacy_root=str(self.root),files=files,observers={}),runner=lambda *_a,**_k:(_ for _ in ()).throw(AssertionError('不得调用旧命令')))
    def test_node_fixed_method_and_before_after_pin_checks(self):
        node=self.node()
        with patch('agents.node_rpc.collect_system',return_value=inventory(),create=True) as read,patch.object(Path,'home',return_value=self.root):
            r=node.handle(dict(version=1,method='system.inventory',params={}));self.assertTrue(r['ok'],r);self.assertEqual(r['result']['system'],inventory());read.assert_called_once_with()
            self.assertFalse(node.handle(dict(version=1,method='system.inventory',params=dict(path='/')))['ok'])
        def drift():
            (self.root/'resources.py').write_text('changed');return inventory()
        with patch('agents.node_rpc.collect_system',side_effect=drift,create=True),patch.object(Path,'home',return_value=self.root):self.assertFalse(node.handle(dict(version=1,method='system.inventory',params={}))['ok'])
    def test_business_node_does_not_read_system_version_files(self):
        file=self.root/'dify_agent.py';file.write_text('# 业务入口\n');node=ReadOnlyNode(dict(version=1,node_id='guard',kind='dify',legacy_root=str(self.root),files={'dify_agent.py':hashlib.sha256(file.read_bytes()).hexdigest()},observers={}))
        with patch('agents.node_rpc.collect_system',side_effect=AssertionError('业务节点不能采集'),create=True):self.assertFalse(node.handle(dict(version=1,method='system.inventory',params={}))['ok'])
