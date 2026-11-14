"""双节点收尾的确认截止时间必须覆盖全部原电源采样。"""
import copy
import fcntl
import time
import unittest
from unittest.mock import patch
from controller.maintenance_evidence import power_observation
import test_maintenance_power as fixture


class CompletionPreviewMultiNodeExpiryTests(unittest.TestCase):
    def test_earliest_original_sample_sets_preview_expiry(self):
        case=fixture.MaintenancePowerTests('test_two_nodes_are_arranged_worker_then_coordinator');case.setUp()
        try:
            case.both();case.perform();now=time.time()+100;case.service.maintenance_store.clock=lambda:now
            for value in case.power_values.values():value.update(phase='sent',current_boot='aaaaaaaa-1111-4111-8111-111111111111')
            with patch('time.time',return_value=now):report=case.perform('reconcile')
            case.service.maintenance_store.record_observation(case.task['id'],report,source=case.executor.evidence_source)
            saved=case.service.tasks.checkpoints(case.task['id']);intents={node:saved['maintenance-intent:'+node]['request']['params'] for node in ('head','worker')}
            samples=copy.deepcopy(report['samples'])
            for item in samples['head']:item['received_at']-=20
            report=power_observation(case.plan,case.task['id'],intents,samples,now)
            path=case.root/'daemon.lock';path.touch(mode=0o600)
            with path.open('r+') as lock:
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                source=dict(control_sha256='a'*64,transport_pin=case.plan['nodes']['worker']['transport_pin'],current_boot='aaaaaaaa-1111-4111-8111-111111111111')
                preview=case.service.maintenance_store.create_completion_preview(case.task['id'],'worker','uid:501',report,case.authority,lambda plan,node:source,daemon_lock=lock)
            self.assertEqual(preview['expires_at'],min(item['received_at']+30 for pair in samples.values() for item in pair))
        finally:case.doCleanups()
