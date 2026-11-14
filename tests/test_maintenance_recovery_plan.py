"""恢复候选必须沿用批准模式和原维护，并展示真正影响与阻断。"""
import copy
import time
import unittest

import test_maintenance_recovery_draft as fixture


class RecoveryPlanTests(unittest.TestCase):
    setUp=fixture.RecoveryDraftTests.setUp
    write=fixture.RecoveryDraftTests.write
    description=fixture.RecoveryDraftTests.description
    call=fixture.RecoveryDraftTests.call
    receipt=fixture.RecoveryDraftTests.receipt
    runner=fixture.RecoveryDraftTests.runner
    authority=fixture.RecoveryDraftTests.authority
    perform=fixture.RecoveryDraftTests.perform
    both=fixture.RecoveryDraftTests.both
    locks=fixture.RecoveryDraftTests.locks
    add_mode=fixture.RecoveryDraftTests.add_mode
    draft=fixture.RecoveryDraftTests.draft
    def candidate(self):
        from core.modes import recovery_mode_fingerprint
        self.service.fleet.collect=lambda nodes,**kwargs:self.reader.collect(nodes)
        mode=self.service.modes.save(dict(name='第四种模式',description='',scope=['head','worker'],desired={key:'running' for key in ('embedding','replica','route')}),catalog_revision=self.plan['registry']['revision'])
        self.service.recovery_mode_approvals.approve('uid:501','approve-plan',mode['id'],1,lambda actor:dict(role='admin',read_only=False),expected_sha256=recovery_mode_fingerprint(mode),expected_catalog_revision=mode['catalog_revision'],expected_approval_version=0)
        approval=self.service.recovery_mode_approvals.active(mode['id'],1)
        choice=dict(policy='approved_mode',mode_id=mode['id'],revision=1,approval_id=approval['approval_id'],mode_sha256=approval['mode_sha256'])
        result=self.draft(choice,key='plan-fixture');self.assertTrue(result['ok'],result)
        draft=result['result'];preflight=copy.deepcopy(draft['preflight']);catalog=self.service.snapshot()
        for key,node in catalog['nodes'].items():node.update(online=True,memory_gib=1000,sampled_at=preflight['current_impact']['node_observations'][key]['sampled_at'])
        for key,service in catalog['services'].items():
            service['state']='running' if key=='chat' else 'stopped'
            service['allocations']={node:(value['gib'] if 'gib' in value else 996) for node,value in self.plan['registry']['services'][key]['allocations'].items()}
        for item in preflight['current_impact']['services']:item['state']=catalog['services'][item['id']]['state']
        return draft,preflight,catalog,mode,approval

    def test_plan_shows_order_additional_locks_and_pending_power(self):
        from core.maintenance_recovery_plan import plan_recovery
        draft,preflight,catalog,mode,approval=self.candidate()
        result=plan_recovery(self.plan,draft,preflight,catalog,mode,approval,latest_revision=mode['revision'],archived=False)
        self.assertEqual([step['service'] for step in result['steps']],['embedding','replica','route'])
        self.assertIn('service:chat',result['additional_locks'])
        self.assertEqual(result['unspecified_affected_services'],['pair','video'])
        self.assertEqual(result['outside_impact_services'],['chat'])
        self.assertIn('outside_impact_recheck_required',result['blockers'])
        self.assertIn('affected_services_unspecified',result['blockers'])
        self.assertIn('pending_power:worker',result['blockers'])
        self.assertFalse(result['execution_available']);self.assertFalse(result['services_restored']);self.assertFalse(result['business_verified'])

    def test_plan_rejects_changed_approval_mode_and_foreign_preflight(self):
        from core.maintenance_recovery_plan import plan_recovery
        draft,preflight,catalog,mode,approval=self.candidate()
        for name in ('approval','mode','preflight'):
            a,m,p=copy.deepcopy(approval),copy.deepcopy(mode),copy.deepcopy(preflight)
            if name=='approval':a['status']='revoked'
            if name=='mode':m['desired']['route']='stopped'
            if name=='preflight':p['parent_task_id']='f'*32
            with self.subTest(name=name),self.assertRaises(ValueError):plan_recovery(self.plan,draft,p,catalog,m,a,latest_revision=mode['revision'],archived=False)

    def test_stale_and_unknown_evidence_cannot_look_ready(self):
        from core.maintenance_recovery_plan import plan_recovery
        draft,preflight,catalog,mode,approval=self.candidate()
        preflight['power_interlocks']=None
        with self.assertRaises(ValueError):plan_recovery(self.plan,draft,preflight,catalog,mode,approval,latest_revision=mode['revision'],archived=False)
        preflight=copy.deepcopy(draft['preflight']);preflight['current_impact']['checked_at']=time.time()-60
        with self.assertRaises(ValueError):plan_recovery(self.plan,draft,preflight,catalog,mode,approval,latest_revision=mode['revision'],archived=False)

    def test_cannot_forge_catalog_resource_and_protection_spec(self):
        from core.maintenance_recovery_plan import plan_recovery
        draft,preflight,catalog,mode,approval=self.candidate()
        for field,value in [('allocations',{'worker':0}),('protected',False),('depends_on',[])]:
            altered=copy.deepcopy(catalog)
            if field=='protected':altered['services']['embedding'][field]=True
            else:altered['services']['replica'][field]=value
            with self.subTest(field=field),self.assertRaises(ValueError):plan_recovery(self.plan,draft,preflight,altered,mode,approval,latest_revision=mode['revision'],archived=False)

    def test_cannot_treat_empty_boot_or_boolean_schema_as_valid(self):
        from core.maintenance_recovery_plan import plan_recovery
        draft,preflight,catalog,mode,approval=self.candidate()
        for change in ('boot','schema','unknown_boot'):
            altered=copy.deepcopy(preflight)
            if change=='boot':
                altered['current_impact']['node_boot_ids']['worker']=''
                altered['power_interlocks']['nodes']['worker']=dict(state='released',current_boot='')
            elif change=='schema':altered['power_interlocks']['schema_version']=True
            else:altered['power_interlocks']['nodes']['worker']=dict(state='unknown',current_boot='00000002-1111-4111-8111-111111111111')
            with self.subTest(change=change),self.assertRaises(ValueError):plan_recovery(self.plan,draft,altered,catalog,mode,approval,latest_revision=mode['revision'],archived=False)

    def test_plan_requires_same_samples_as_recovery_preflight(self):
        from core.maintenance_recovery_plan import plan_recovery
        draft,preflight,catalog,mode,approval=self.candidate()
        catalog['nodes']['head']['sampled_at']+=0.1
        with self.assertRaises(ValueError):plan_recovery(self.plan,draft,preflight,catalog,mode,approval,latest_revision=mode['revision'],archived=False)
        catalog['nodes']['head']['sampled_at']=preflight['current_impact']['node_observations']['head']['sampled_at']
        catalog['services']['embedding']['state']='running'
        with self.assertRaises(ValueError):plan_recovery(self.plan,draft,preflight,catalog,mode,approval,latest_revision=mode['revision'],archived=False)

    def test_current_mode_status_must_be_supplied_and_rechecked(self):
        from core.maintenance_recovery_plan import plan_recovery
        draft,preflight,catalog,mode,approval=self.candidate()
        with self.assertRaises(ValueError):plan_recovery(self.plan,draft,preflight,catalog,mode,approval,latest_revision=mode['revision']+1,archived=False)
        with self.assertRaises(ValueError):plan_recovery(self.plan,draft,preflight,catalog,mode,approval,latest_revision=mode['revision'],archived=True)

    def test_rpc_derives_candidate_from_same_live_sample_without_mutation(self):
        draft,_,_,_,_=self.candidate();before=self.service.tasks.checkpoints(self.task['id']);locks=list(self.locks());effects=list(self.power_effects)
        result=self.call('maintenance.recovery.plan',dict(task_id=self.task['id'],draft_id=draft['draft_id']))
        self.assertTrue(result['ok'],result);plan=result['result']
        self.assertEqual(plan['schema_version'],1);self.assertEqual(plan['draft_id'],draft['draft_id']);self.assertEqual([row['service'] for row in plan['steps']],['embedding','replica','route'])
        self.assertEqual(plan['preflight']['parent_task_id'],self.task['id']);self.assertEqual(plan['preflight']['power_interlocks']['nodes']['worker']['state'],'pending_power')
        self.assertIn('pending_power:worker',plan['blockers']);self.assertFalse(plan['execution_available'])
        self.assertEqual(self.service.tasks.checkpoints(self.task['id']),before);self.assertEqual(self.locks(),locks);self.assertEqual(self.power_effects,effects)

    def test_rpc_rejects_revoked_approval_and_other_identity(self):
        from controller.rpc import Principal
        draft,_,_,mode,approval=self.candidate();params=dict(task_id=self.task['id'],draft_id=draft['draft_id'])
        request=dict(version=1,id='other',method='maintenance.recovery.plan',params=params)
        self.assertFalse(self.service.handle(request,Principal('uid:other','admin'))['ok'])
        self.service.recovery_mode_approvals.revoke('uid:501','revoke-plan',approval['approval_id'],lambda _:dict(role='admin',read_only=False),expected_approval_version=1)
        self.assertFalse(self.call('maintenance.recovery.plan',params)['ok'])

    def test_rpc_rechecks_approval_after_sampling(self):
        from unittest.mock import patch
        draft,_,_,_,approval=self.candidate();params=dict(task_id=self.task['id'],draft_id=draft['draft_id'])
        collect=self.service.maintenance_impact_with_catalog
        def revoke(*args,**kwargs):
            value=collect(*args,**kwargs)
            self.service.recovery_mode_approvals.revoke('uid:501','late-revoke-plan',approval['approval_id'],lambda _:dict(role='admin',read_only=False),expected_approval_version=1)
            return value
        with patch.object(self.service,'maintenance_impact_with_catalog',side_effect=revoke):self.assertFalse(self.call('maintenance.recovery.plan',params)['ok'])

    def test_rpc_returns_current_interlock_not_old_draft_snapshot(self):
        draft,_,_,_,_=self.candidate();self.assertEqual(draft['preflight']['power_interlocks']['nodes']['worker']['state'],'pending_power')
        intent=self.service.tasks.checkpoints(self.task['id'])['maintenance-intent:worker']['request']['params']
        self.power_values[intent['action_id']].update(phase='cancelled',execution_revoked=True,timer_stop_confirmed=True)
        result=self.call('maintenance.recovery.plan',dict(task_id=self.task['id'],draft_id=draft['draft_id']))
        self.assertTrue(result['ok'],result);self.assertEqual(result['result']['preflight']['power_interlocks']['nodes']['worker']['state'],'closed')
        self.assertNotIn('pending_power:worker',result['result']['blockers'])

    def test_rpc_does_not_expose_raw_catalog_or_connection_data(self):
        draft,_,_,_,_=self.candidate();value=self.call('maintenance.recovery.plan',dict(task_id=self.task['id'],draft_id=draft['draft_id']))
        self.assertTrue(value['ok'],value)
        self.assertNotIn('catalog',value['result']);self.assertNotIn('fleet',value['result']);self.assertNotIn('connection',value['result'])

    def test_plan_capability_reflects_admin_and_required_transports(self):
        admin=self.call('system.capabilities',{})['result'];self.assertTrue(admin['maintenance_recovery_plans'])
        viewer=self.call('system.capabilities',{},role='viewer')['result'];self.assertFalse(viewer['maintenance_recovery_plans'])
        self.service.power_transport=None
        self.assertFalse(self.call('system.capabilities',{})['result']['maintenance_recovery_plans'])

    def test_rpc_expiry_covers_every_required_node_sample(self):
        from unittest.mock import patch
        draft,_,_,mode,_=self.candidate();captured=[];collect=self.service.maintenance_impact_with_catalog
        def capture(*args,**kwargs):
            result=collect(*args,**kwargs);captured.append(result[1]);return result
        with patch.object(self.service,'maintenance_impact_with_catalog',side_effect=capture):
            response=self.call('maintenance.recovery.plan',dict(task_id=self.task['id'],draft_id=draft['draft_id']))
        self.assertTrue(response['ok'],response);result=response['result'];catalog=captured[0]
        nodes=set(mode['scope'])|{value.split(':',1)[1] for value in result['required_locks'] if value.startswith(('node:','guard:'))}
        self.assertTrue(all(result['expires_at']<=catalog['nodes'][node]['sampled_at']+30 for node in nodes))

    def test_rpc_rejects_expired_additional_node_after_planning(self):
        from unittest.mock import patch
        draft,_,_,_,_=self.candidate();collect=self.service.maintenance_impact_with_catalog
        def capture(*args,**kwargs):
            impact,catalog=collect(*args,**kwargs);catalog['nodes']['outside']=dict(sampled_at=time.time()-31)
            return impact,catalog
        with patch.object(self.service,'maintenance_impact_with_catalog',side_effect=capture),patch('controller.rpc.plan_recovery',return_value=dict(required_locks=['node:outside'],execution_available=False)):
            response=self.call('maintenance.recovery.plan',dict(task_id=self.task['id'],draft_id=draft['draft_id']))
        self.assertFalse(response['ok'])

    def test_shared_claim_service_node_is_included_in_candidate_deadline(self):
        from core.modes import plan_mode
        from controller.rpc import recovery_plan_sample_nodes
        now=time.time()
        nodes={key:dict(online=True,memory_gib=128,reserved_memory_gib=0,sampled_at=now) for key in ('worker','third','business')}
        services={'target':dict(node='worker',allocations={'worker':1},state='stopped',depends_on=[],claims={'shared':'same'},actions=['start','stop'],protected=False),
                  'outside':dict(node='third',allocations={'third':1},state='stopped',depends_on=[],claims={'shared':'same'},actions=['start','stop'],protected=False)}
        catalog=dict(registry_revision=1,nodes=nodes,services=services,guard_nodes=['business'])
        mode=dict(id='mode-4',revision=1,catalog_revision=1,name='第四模式',description='',scope=['worker'],desired={'target':'running'})
        plan=plan_mode(mode,catalog)
        self.assertNotIn('node:third',plan['lock_resources'])
        self.assertIn('profile:shared',plan['lock_resources'])
        self.assertEqual(recovery_plan_sample_nodes(mode,plan,catalog),{'worker','third','business'})
