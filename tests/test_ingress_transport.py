"""协调迁移固定通道；本机原事务真实运行，SSH与Docker是夹具。"""
import copy
import json
import subprocess
import unittest

from agents.control_rpc import ControlNode
from core.database import canonical
import test_node_client as connections
import test_ingress_migration as migration


class IngressTransportTests(unittest.TestCase):
    write=connections.NodeClientTests.write
    def setUp(self):
        connections.NodeClientTests.setUp(self);self.control.update(enabled=False,ingress_migration=True);self.write('control.json',self.control)
        self.m=migration.IngressMigrationTests();self.m.setUp();self.addCleanup(self.m.doCleanups)
        self.control['generation']=self.m.fixture.policy['generation'];self.write('control.json',self.control)
        self.remote_calls=[];self.bad=lambda value:value
        self.sequence=0
        from controller.ingress_transport import IngressMigrationTransport
        self.transport=IngressMigrationTransport(self.root,home=self.home,runner=self.runner)
    def runner(self,command,**kwargs):
        request=json.loads(kwargs['input']);self.remote_calls.append(request)
        f=self.m.fixture;node=ControlNode(json.loads((f.state/'policy.json').read_text()),f.state);node.component_root=f.node.component_root
        value=self.bad(node.handle(request));return subprocess.CompletedProcess(command,0,canonical(value),'')
    def spec(self):return self.transport.catalog(write=True)
    def send(self,operation,spec,**extra):
        if operation in ('prepare','apply','rollback'):
            self.sequence+=1;extra=dict(command_revision=self.sequence,command_key=f'{self.sequence:032x}',**extra)
        return self.transport.exchange(operation,spec,migration.ID,**extra)
    def prepare(self):
        spec=self.spec();value=self.send('prepare',spec,current_boot=migration.BOOT)
        return spec,value['status']['plan_sha256']
    def test_independent_closed_migration_gate_and_unknown_boolean_are_enforced(self):
        self.assertTrue(self.transport.ready());self.assertFalse(self.control['enabled'])
        for key,value in [('enabled',True),('power_maintenance',True),('completion_recovery',True),('downloads',True),('runtime_probes',True),('model_probes',True),('ingress_migration',False)]:
            original=copy.deepcopy(self.control);self.control[key]=value;self.write('control.json',self.control)
            self.assertFalse(self.transport.ready());self.control=original
        self.control['ingress_migration']=1;self.write('control.json',self.control)
        with self.assertRaises(ValueError):self.transport.client()
    def test_catalog_binds_complete_source_stopped_scope_component_boot_and_local_pin(self):
        spec=self.spec();self.assertEqual(spec['node_id'],'head');self.assertEqual(spec['component_digest'],self.m.component_digest)
        self.assertEqual(spec['expected_boot'],migration.BOOT);self.assertEqual(len(spec['transport_pin']),64)
        self.assertEqual(set(spec['source']['configurations']),set(self.m.fixture.paths))
        self.assertTrue(all(r['method']=='ingress.describe' for r in self.remote_calls));self.assertFalse(self.m.plan_path.exists())
    def test_fixed_original_protocol_runs_prepare_apply_find_and_rollback(self):
        spec,sha=self.prepare();saved=self.m.plan_path.read_bytes()
        result=self.send('apply',spec,plan_sha256=sha,current_boot=migration.BOOT)
        self.assertTrue(result['status']['installed']);self.assertFalse(result['status']['services_restored'])
        self.assertEqual(self.send('find',spec)['status']['plan_sha256'],sha)
        self.assertEqual(self.send('rollback',spec,plan_sha256=sha,current_boot=migration.BOOT)['status']['phase'],'rolled_back')
        self.assertEqual(self.m.plan_path.read_bytes(),saved)
    def test_partial_group_queries_survive_gate_closure_without_normal_capability_check(self):
        spec,sha=self.prepare();self.m.prepared=dict(plan_sha256=sha)
        self.m.migration.fault=lambda stage:(_ for _ in ()).throw(InterruptedError()) if stage=='after:implementation' else None
        with self.assertRaises(InterruptedError):self.m.apply()
        self.control['ingress_migration']=False;self.write('control.json',self.control);self.remote_calls=[]
        result=self.send('find',spec);self.assertEqual(result['status']['phase'],'needs_attention')
        self.assertEqual([r['method'] for r in self.remote_calls],['ingress.migration.find'])
        with self.assertRaises(ValueError):self.send('apply',spec,plan_sha256=sha,current_boot=migration.BOOT)
        self.assertEqual(len(self.remote_calls),1)
    def test_source_or_local_control_drift_never_reaches_prepare(self):
        spec=self.spec();path=self.m.fixture.paths['qwen'];path.write_bytes(path.read_bytes()+b'# drift\n')
        with self.assertRaises(ValueError):self.send('prepare',spec,current_boot=migration.BOOT)
        self.assertFalse(any(r['method']=='ingress.migration.prepare' for r in self.remote_calls))
        self.assertFalse(self.m.plan_path.exists())
    def test_last_admission_closure_is_rechecked_before_any_node_write(self):
        spec=self.spec()
        def close():self.control['ingress_migration']=False;self.write('control.json',self.control)
        with self.assertRaises(ValueError):self.send('prepare',spec,current_boot=migration.BOOT,admit=close)
        self.assertFalse(any(r['method']=='ingress.migration.prepare' for r in self.remote_calls))
    def test_wrong_original_or_unknown_operation_is_rejected_before_network(self):
        spec,sha=self.prepare();before=len(self.remote_calls)
        for change in [dict(source_sha256='f'*64),dict(node_id='worker'),dict(generation='other'),dict(component_version='0.15.0')]:
            with self.subTest(change=change),self.assertRaises(ValueError):self.send('find',dict(spec,**change))
        for operation in ('shell','open'):
            with self.assertRaises(ValueError):self.send(operation,spec)
        with self.assertRaises(ValueError):self.send('apply',spec,plan_sha256=None,current_boot=migration.BOOT)
        self.assertEqual(len(self.remote_calls),before)
    def test_false_success_or_wrong_echo_is_never_accepted(self):
        spec,sha=self.prepare()
        for key,value in [('source_sha256','f'*64),('component_digest','f'*64),('generation','other'),('protocol_version',True)]:
            def bad(body,key=key,value=value):body['result'][key]=value;return body
            self.bad=bad
            with self.subTest(key=key),self.assertRaises(ValueError):self.send('find',spec)
        for key,value in [('services_restored',True),('installed',True),('target_hashes',{}),('original_boot','aaaaaaaa-1111-4111-8111-111111111111')]:
            def bad(body,key=key,value=value):body['result']['status'][key]=value;return body
            self.bad=bad
            with self.subTest(key=key),self.assertRaises(ValueError):self.send('status',spec,plan_sha256=sha)

    def test_every_candidate_target_hash_is_bound_even_when_the_replacement_is_valid_hex(self):
        spec,sha=self.prepare()
        for installed in (False,True):
            self.bad=lambda value:value
            if installed:self.send('apply',spec,plan_sha256=sha,current_boot=migration.BOOT)
            for label in spec['source']['configurations']:
                def bad(body,label=label):body['result']['status']['target_hashes'][label]='f'*64;return body
                self.bad=bad
                with self.subTest(installed=installed,label=label),self.assertRaises(ValueError):self.send('find',spec)

    def test_missing_command_identity_is_rejected_before_network(self):
        spec=self.spec();before=len(self.remote_calls)
        with self.assertRaises(ValueError):self.transport.exchange('prepare',spec,migration.ID,current_boot=migration.BOOT)
        self.assertEqual(len(self.remote_calls),before)

    def test_unprepared_rollback_fences_late_prepare_through_transport(self):
        spec=self.spec();before=self.m.contents()
        value=self.transport.exchange('rollback',spec,migration.ID,plan_sha256=None,current_boot=migration.BOOT,command_revision=2,command_key='2'*32)
        self.assertTrue(value['revoked_without_plan']);self.assertFalse(value['found'])
        with self.assertRaises(ValueError):self.transport.exchange('prepare',spec,migration.ID,current_boot=migration.BOOT,command_revision=1,command_key='1'*32)
        self.assertEqual(self.m.contents(),before);self.assertFalse(self.m.plan_path.exists())

    def test_write_response_must_echo_the_exact_persistent_command(self):
        spec,sha=self.prepare()
        def bad(body):body['result']['command']['command_revision']=999;return body
        self.bad=bad
        with self.assertRaises(ValueError):self.send('apply',spec,plan_sha256=sha,current_boot=migration.BOOT)

    def test_query_command_metadata_cannot_change_original_scope_or_argument_types(self):
        spec,sha=self.prepare();self.send('apply',spec,plan_sha256=sha,current_boot=migration.BOOT)
        for field,value in [('source_sha256','f'*64),('command_revision',True),('command_key','bad'),('operation','shell'),('expected_boot','bad'),('plan_sha256',None)]:
            def bad(body,field=field,value=value):body['result']['command'][field]=value;return body
            self.bad=bad
            with self.subTest(field=field),self.assertRaises(ValueError):self.send('find',spec)

    def test_catalog_requires_explicit_ordered_protocol_before_claiming_support(self):
        self.assertEqual(self.spec()['source']['ingress_migration_protocol'],2)
        for version in (None,1,True,'2'):
            def bad(body,version=version):body['result']['ingress_migration_protocol']=version;return body
            self.bad=bad
            with self.subTest(version=version),self.assertRaises(ValueError):self.spec()
