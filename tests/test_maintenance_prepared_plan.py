"""v2完整原准备计划、阶段意图及取消；无设备或网络变更。"""
import tempfile
import unittest
from pathlib import Path
from controller.maintenance_tasks import MaintenanceStore
from controller.errors import UnconfirmedNodeAction
from core.maintenance import maintenance_impact
from core.registry import RegistryStore
import test_legacy as legacy
import test_maintenance_transport as wire

BOOTS=wire.BOOTS


class PreparedPlanTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='maintenance-v2-');self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name);self.now=1000.;self.store=MaintenanceStore(self.root/'control.sqlite',clock=lambda:self.now)
        self.doc=legacy.registry();self.doc.pop('revision');self.doc['services'].pop('vector');RegistryStore(self.store.path).save(self.doc,0);self.registry=RegistryStore(self.store.path).get();self.reader=legacy.Reader()
        for node,value in self.reader.values.items():
            if node=='business':value['guard']['boot_id']=BOOTS[node]
            else:value['resources']['boot_id']=BOOTS[node]
        self.request=dict(action='reboot',nodes=['worker'],registry_revision=1);self.permissions=dict(role='admin',read_only=False,power_maintenance=True,execution_ready=True,generation='owner-one')
    def authority(self,actor):return dict(self.permissions)
    def report(self):
        impact=maintenance_impact(self.registry,self.request,self.reader.collect(self.registry['nodes']),'head',self.now);impact.update(connection_sha256='e'*64,observed_lock_conflicts=[],node_boot_ids=dict(BOOTS))
        nodes={'worker':dict(node_id='worker',generation='owner-one',component_version='0.11.0',component_digest='a'*64,transport_pin='b'*64,control_sha256='c'*64,helper_sha256='d'*64,allowed_uid=501,expected_boot=BOOTS['worker'],expires_at=1600.,sampled_at=1000.,enabled=True,actions=['reboot'],reason='ready',status='available')}
        specs={n:dict(node_id=n,role=n,generation='owner-one',component_version='0.11.0',component_digest='a'*64,transport_pin='b'*64,enabled=True,writer=dict(prepared=True,owner='manager',generation='owner-one'),description=None if n=='business' else wire.MaintenanceTransportTests.description(None,n)) for n in BOOTS}
        preparation=dict(schema_version=1,generation='owner-one',roles={n:n for n in BOOTS},control_sha256='c'*64,boot_ids=dict(BOOTS),power_nodes=['worker'],operations=[dict(node_id='head',operation='vector_block'),dict(node_id='worker',operation='auxiliary_stop')],nodes=specs,checked_at=1000.)
        return dict(nodes=nodes,impact=impact,preparation=preparation,execution_available=False,drain_verified=False,power_confirmed=False,business_verified=False)
    def preview(self):return self.store.create_preview('admin',self.request,self.report(),'head',self.authority)
    def start(self):
        self.plan=self.preview();task=self.store.submit_maintenance('admin','v2-original',{k:self.plan[k] for k in ('preview_id','plan_sha256','control_generation')},self.authority);self.task=task;self.store.claim_maintenance(task['id'],self.authority)
        self.baseline=dict(registry_revision=1,entries={n:dict(boot_id=b,**({'gates':dict(qwen='open',deepseek='blocked')} if n=='head' else {'blocked':False})) for n,b in BOOTS.items()});self.store.begin_drain(task['id'],self.baseline,self.authority);return task
    def intent(self,node='head',operation='vector_block'):
        params=dict(node_id=node,generation='owner-one',task_id=self.task['id'],action_id=('2' if node=='head' else '3')*32,expected_boot=BOOTS[node],manifest_sha256=self.plan['preparation']['nodes'][node]['description']['manifest_sha256'],operation=operation)
        return dict(version=1,id='original-'+node,method='maintenance.prepare',params=params)
    def receipt(self,request):return wire.MaintenanceTransportTests.receipt(None,request['params'])
    def vector(self):
        r=self.intent();self.store.record_preparation_intent(self.task['id'],'head','vector_block',r,self.authority);self.store.record_preparation_result(self.task['id'],'head','vector_block',self.receipt(r))
    def drained(self):self.store.record_drain_result(self.task['id'],dict(drain_verified=True,changes_confirmed=True,boot_ids=dict(BOOTS),reason=None))
    def power(self):return dict(version=1,id='power-original',method='power.schedule',params=dict(node_id='worker',generation='owner-one',task_id=self.task['id'],action_id='4'*32,expected_boot=BOOTS['worker'],action='reboot'))
    def test_complete_v2_plan_persists_all_preparation_sources_and_scopes(self):
        p=self.preview();self.assertEqual(p['schema_version'],2);self.assertEqual(p['preparation'],self.report()['preparation']);self.assertEqual(self.store.get_preview('admin',p['preview_id']),p)
        with self.store.connect() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0],0)
    def test_old_v1_plan_remains_readable_without_invented_preparation(self):
        r=self.report();r.pop('preparation');p=self.store.create_preview('admin',self.request,r,'head',self.authority);self.assertEqual(p['schema_version'],1);self.assertNotIn('preparation',p);self.assertEqual(self.store.get_preview('admin',p['preview_id']),p)
    def test_v2_rejects_changed_scope_boot_source_writer_or_time(self):
        for kind in ('scope','boot','pin','writer','closed','time'):
            r=self.report();p=r['preparation']
            if kind=='scope':p['operations'].append(dict(node_id='head',operation='auxiliary_stop'))
            elif kind=='boot':p['boot_ids']['worker']=BOOTS['head']
            elif kind=='pin':p['nodes']['worker']['transport_pin']='f'*64
            elif kind=='writer':p['nodes']['business']['writer']['owner']='legacy'
            elif kind=='closed':p['nodes']['head']['description']['enabled']=False
            else:p['checked_at']=900.
            with self.subTest(kind=kind),self.assertRaises(ValueError):self.store.create_preview('admin',self.request,r,'head',self.authority)
    def test_v2_baseline_must_match_all_original_boots_not_only_power_target(self):
        self.plan=self.preview();self.task=self.store.submit_maintenance('admin','baseline',{k:self.plan[k] for k in ('preview_id','plan_sha256','control_generation')},self.authority);self.store.claim_maintenance(self.task['id'],self.authority)
        baseline=dict(registry_revision=1,entries={n:dict(boot_id=BOOTS['worker'] if n=='head' else b) for n,b in BOOTS.items()})
        with self.assertRaises(ValueError):self.store.begin_drain(self.task['id'],baseline,self.authority)
    def test_original_preparation_intent_is_immutable_and_not_a_resend_permit(self):
        self.start();r=self.intent();self.assertTrue(self.store.record_preparation_intent(self.task['id'],'head','vector_block',r,self.authority));self.assertFalse(self.store.record_preparation_intent(self.task['id'],'head','vector_block',r,self.authority))
        with self.assertRaises(ValueError):self.store.record_preparation_intent(self.task['id'],'head','vector_block',dict(r,id='different'),self.authority)
        with self.assertRaises(ValueError):self.store.record_preparation_intent(self.task['id'],'worker','auxiliary_stop',self.intent('worker','auxiliary_stop'),self.authority)
    def test_drain_requires_original_vector_and_power_requires_original_aux(self):
        self.start()
        with self.assertRaises(ValueError):self.drained()
        self.vector();self.drained()
        with self.assertRaises(ValueError):self.store.record_power_intent(self.task['id'],'worker',self.power(),self.authority)
        r=self.intent('worker','auxiliary_stop');self.store.record_preparation_intent(self.task['id'],'worker','auxiliary_stop',r,self.authority);self.store.record_preparation_result(self.task['id'],'worker','auxiliary_stop',self.receipt(r));self.assertTrue(self.store.record_power_intent(self.task['id'],'worker',self.power(),self.authority))
    def test_cancel_cannot_release_unknown_preparation_after_confirmed_drain(self):
        self.start();self.vector();self.drained();r=self.intent('worker','auxiliary_stop');self.store.record_preparation_intent(self.task['id'],'worker','auxiliary_stop',r,self.authority);self.store.request_cancel(self.task['id'],'admin',self.authority)
        with self.assertRaises(UnconfirmedNodeAction):self.store.finish_cancel(self.task['id'],'admin',self.authority)
        with self.store.connect() as db:self.assertGreater(db.execute('SELECT COUNT(*) FROM resource_locks').fetchone()[0],0)
    def test_preparation_reply_cannot_claim_power_or_replace_original_scope(self):
        self.start();r=self.intent();self.store.record_preparation_intent(self.task['id'],'head','vector_block',r,self.authority)
        for change in [dict(power_confirmed=True),dict(expected_boot=BOOTS['worker']),dict(operation='auxiliary_stop')]:
            with self.subTest(change=change),self.assertRaises(ValueError):self.store.record_preparation_result(self.task['id'],'head','vector_block',dict(self.receipt(r),**change))
