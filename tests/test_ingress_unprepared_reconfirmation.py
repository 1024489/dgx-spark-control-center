"""无节点备份时重新确认当前来源，仅撤销旧意图；设备及boot为夹具。"""
import copy
import json
import os
import subprocess
import unittest
from unittest.mock import patch

import test_ingress_recovery_jobs as fixture


NEW_BOOT='22222222-2222-4222-8222-222222222222'
NEXT_BOOT='33333333-3333-4333-8333-333333333333'


class IngressUnpreparedReconfirmationTests(unittest.TestCase):
    def setUp(self):
        self.f=fixture.IngressRecoveryJobTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.f.primary(False);self.original=copy.deepcopy(self.f.f.spec)
        self.f.f.f.m.boot=NEW_BOOT

    def request(self,key='reconfirmed'):
        return self.f.request('rollback',key)

    def test_new_boot_confirmation_is_persistent_without_rebinding_original(self):
        self.request();plan=self.f.plan
        self.assertEqual(plan['schema_version'],2);self.assertEqual(plan['current_boot'],NEW_BOOT)
        self.assertEqual(plan['unprepared_spec']['expected_boot'],NEW_BOOT)
        self.assertNotEqual(plan['unprepared_spec']['source_sha256'],self.original['source_sha256'])
        reopened=type(self.f.store)(self.f.store.path,clock=lambda:self.f.f.now[0])
        self.assertEqual(reopened.get_recovery_preview('admin',plan['preview_id']),plan)
        self.assertEqual(reopened.origin('head',self.original['generation'])['spec'],self.original)
        self.assertFalse(self.f.writes());self.assertEqual(len(self.f.f.locks()),2)

    def test_confirmed_revoke_fences_late_prepare_even_after_returning_to_original_boot(self):
        self.request();self.f.jobs.run_recovery(self.f.ticket['id'])
        self.assertEqual(self.f.store.get(self.f.f.task['id'])['status'],'cancelled')
        self.assertEqual(self.f.f.locks(),[]);self.assertFalse(self.f.f.f.m.plan_path.exists())
        command=self.f.writes()[-1]['params'];self.assertEqual(command['command_revision'],2)
        self.assertEqual(command['source_sha256'],self.original['source_sha256'])
        self.assertEqual(command['expected_boot'],NEW_BOOT);self.assertIsNone(command['plan_sha256'])
        self.f.f.f.m.boot=self.original['expected_boot']
        args={k:v for k,v in self.f.original_command.items() if k!='operation'}
        response=self.f.f.f.runner([],input=json.dumps(dict(version=1,id='late-old-prepare',method='ingress.migration.prepare',params=args)))
        self.assertFalse(json.loads(response.stdout)['ok']);self.assertFalse(self.f.f.f.m.plan_path.exists())

    def test_complete_changed_source_can_only_revoke_and_files_are_untouched(self):
        node=self.f.f.f.m.fixture
        node.manifest['containers']['spark-vllm-dify-proxy']['image']='sha256:'+'b'*64
        next(iter(node.items.values()))['Image']='sha256:'+'b'*64;node.sync()
        before={name:path.read_bytes() for name,path in self.f.f.f.m.migration.paths.items()}
        self.request();self.assertNotEqual(self.f.plan['unprepared_spec']['source']['protected_sha256'],self.original['source']['protected_sha256'])
        self.f.jobs.run_recovery(self.f.ticket['id'])
        self.assertEqual({name:path.read_bytes() for name,path in self.f.f.f.m.migration.paths.items()},before)
        self.assertEqual(self.f.store.origin('head',self.original['generation'])['spec'],self.original)
        self.assertEqual(self.f.store.get(self.f.f.task['id'])['status'],'cancelled')

    def test_changed_source_cannot_be_used_to_continue_old_prepare(self):
        with self.assertRaises(ValueError):self.f.request('apply')
        self.assertFalse(self.f.writes());self.assertEqual(len(self.f.f.locks()),2)

    def test_drift_after_confirmation_keeps_parent_and_sends_nothing(self):
        self.request();self.f.f.f.m.boot=NEXT_BOOT
        with self.assertRaises(ValueError):self.f.jobs.run_recovery(self.f.ticket['id'])
        self.assertFalse(self.f.writes());self.assertEqual(len(self.f.f.locks()),2)
        self.assertEqual(self.f.store.get(self.f.f.task['id'])['status'],'needs_attention')

    def test_drift_after_allocating_command_is_rechecked_before_network(self):
        self.request();allocate=self.f.store.new_recovery_command
        def drift(*args,**kwargs):
            command=allocate(*args,**kwargs);self.f.f.f.m.boot=NEXT_BOOT;return command
        with patch.object(self.f.store,'new_recovery_command',side_effect=drift),self.assertRaises(ValueError):
            self.f.jobs.run_recovery(self.f.ticket['id'])
        self.assertFalse(self.f.writes());self.assertEqual(len(self.f.f.locks()),2)

    def test_late_actual_plan_is_never_adopted_by_null_revoke(self):
        self.request();node=self.f.f.f.m;node.boot=self.original['expected_boot'];command=self.f.original_command
        self.f.f.f.transport.exchange('prepare',self.original,self.f.f.plan['migration_id'],current_boot=command['expected_boot'],command_revision=command['command_revision'],command_key=command['command_key'])
        saved=node.plan_path.read_bytes();node.boot=NEW_BOOT;before=len(self.f.writes())
        with self.assertRaises(ValueError):self.f.jobs.run_recovery(self.f.ticket['id'])
        self.assertEqual(len(self.f.writes()),before);self.assertEqual(node.plan_path.read_bytes(),saved)
        self.assertEqual(len(self.f.f.locks()),2)

    def test_old_boot_revoke_receipt_needs_new_ordered_revoke_not_acknowledgement(self):
        self.f.f.f.m.boot=self.original['expected_boot'];self.request('old-boot')
        runner=self.f.lose('ingress.migration.rollback')
        with self.assertRaises(subprocess.TimeoutExpired):self.f.jobs.run_recovery(self.f.ticket['id'])
        self.f.f.f.transport.runner=runner;self.f.f.f.m.boot=NEW_BOOT;self.request('new-boot')
        self.f.jobs.run_recovery(self.f.ticket['id'])
        self.assertEqual([r['params']['command_revision'] for r in self.f.writes()],[2,3])
        self.assertEqual(self.f.store.get(self.f.f.task['id'])['status'],'cancelled');self.assertEqual(self.f.f.locks(),[])

    def test_restart_cannot_ack_old_revoke_without_confirmed_current_source(self):
        self.f.f.f.m.boot=self.original['expected_boot'];self.request('old-source')
        runner=self.f.lose('ingress.migration.rollback')
        with self.assertRaises(subprocess.TimeoutExpired):self.f.jobs.run_recovery(self.f.ticket['id'])
        self.f.f.f.transport.runner=runner
        node=self.f.f.f.m.fixture;node.manifest['containers']['spark-vllm-dify-proxy']['image']='sha256:'+'b'*64
        next(iter(node.items.values()))['Image']='sha256:'+'b'*64;node.sync()
        self.request('new-source');self.f.store.claim_recovery(self.f.ticket['id'],self.f.f.authority)
        self.f.store.reconcile_interrupted();before=len(self.f.writes())
        self.assertEqual(self.f.jobs.reconcile_recovery(self.f.ticket['id'])['status'],'needs_attention')
        self.assertEqual(len(self.f.writes()),before);self.assertEqual(len(self.f.f.locks()),2)

    def test_node_rechecks_source_after_coordinator_admission(self):
        self.request();runner=self.f.f.f.transport.runner
        def drift(command,**kwargs):
            if json.loads(kwargs['input'])['method']=='ingress.migration.rollback':
                node=self.f.f.f.m.fixture;node.manifest['containers']['spark-vllm-dify-proxy']['image']='sha256:'+'b'*64
                next(iter(node.items.values()))['Image']='sha256:'+'b'*64;node.sync()
            return runner(command,**kwargs)
        self.f.f.f.transport.runner=drift
        with self.assertRaises(ValueError):self.f.jobs.run_recovery(self.f.ticket['id'])
        self.assertFalse(self.f.f.f.m.migration.command_path.exists())
        self.assertFalse(self.f.f.f.m.plan_path.exists());self.assertEqual(len(self.f.f.locks()),2)

    def test_node_refuses_unknown_stage_after_coordinator_admission(self):
        self.request();runner=self.f.f.f.transport.runner
        path=self.f.f.f.m.migration.paths['qwen'];stage=path.with_name(path.name+'.spark-ingress-next')
        def staged(command,**kwargs):
            if json.loads(kwargs['input'])['method']=='ingress.migration.rollback':stage.write_bytes(b'')
            return runner(command,**kwargs)
        self.f.f.f.transport.runner=staged
        with self.assertRaises(ValueError):self.f.jobs.run_recovery(self.f.ticket['id'])
        self.assertTrue(stage.exists());self.assertFalse(self.f.f.f.m.migration.command_path.exists())
        self.assertEqual(len(self.f.f.locks()),2)

    def test_last_docker_read_cannot_hide_source_metadata_change(self):
        self.request();runner=self.f.f.f.transport.runner;node=self.f.f.f.m.fixture
        path=node.paths['qwen'];before=path.read_bytes();changed=[]
        def hook(count):
            if count==6:
                stamp=path.stat();os.utime(path,ns=(stamp.st_atime_ns,stamp.st_mtime_ns+1000000));changed.append(True)
        def drift(command,**kwargs):
            if json.loads(kwargs['input'])['method']=='ingress.migration.rollback':node.calls.clear();node.hook=hook
            return runner(command,**kwargs)
        self.f.f.f.transport.runner=drift
        with self.assertRaises(ValueError):self.f.jobs.run_recovery(self.f.ticket['id'])
        self.assertEqual(changed,[True]);self.assertEqual(path.read_bytes(),before)
        self.assertFalse(self.f.f.f.m.migration.command_path.exists());self.assertEqual(len(self.f.f.locks()),2)


if __name__=='__main__':unittest.main()
