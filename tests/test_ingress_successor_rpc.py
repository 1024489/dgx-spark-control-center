"""继任预览可由管理员回看，执行入口在恢复接通前保持关闭。"""
import tempfile
import unittest
from pathlib import Path
from controller.rpc import RPCService,Principal
import test_ingress_successor_store as fixture


class SuccessorRPCTests(unittest.TestCase):
    def setUp(self):
        self.f=fixture.SuccessorStoreTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.f.f.f.f.m.boot='22222222-2222-4222-8222-222222222222'
        self.temp=tempfile.TemporaryDirectory(prefix='successor-preview-rpc-',dir='/private/tmp');self.addCleanup(self.temp.cleanup)
        self.service=RPCService(Path(self.temp.name));self.service.tasks=self.f.store;self.service.ingress_store=self.f.store;self.service.ingress_transport=self.f.f.f.f.transport
        self.service.role_lookup=lambda actor:'admin' if actor=='admin' else 'viewer';self.service.ingress_health=lambda:dict(status='ready',alive=True)

    def call(self,method,params=None,actor='admin',role='admin'):
        return self.service.handle(dict(version=1,id='successor',method=method,params=params or {}),Principal(actor,role))

    def test_admin_can_preview_and_read_but_not_submit_until_recovery_supported(self):
        response=self.call('ingress.successor.preview');self.assertTrue(response['ok'],response);plan=response['result'];self.assertEqual(plan['schema_version'],2)
        view=self.call('ingress.preview.get',dict(preview_id=plan['preview_id']));self.assertTrue(view['ok'],view);self.assertFalse(view['result']['execution_available'])
        payload={k:plan[k] for k in ('preview_id','plan_sha256','control_generation')}
        result=self.call('tasks.submit',dict(action='migrate_ingress_successor',key='successor',payload=payload));self.assertFalse(result['ok'])
        self.assertIsNone(self.f.store.find('admin','successor'))

    def test_nonadmin_cannot_generate_or_read_successor_preview(self):
        self.assertEqual(self.call('ingress.successor.preview',actor='viewer',role='viewer')['error']['code'],'forbidden')

    def test_expired_fence_during_sampling_is_not_refreshed_at_storage(self):
        original=self.f.f.f.f.transport.catalog
        def slow(*args,**kwargs):
            value=original(*args,**kwargs);self.f.f.now[0]+=31;return value
        from unittest.mock import patch
        with patch.object(self.f.f.f.f.transport,'catalog',side_effect=slow):self.assertFalse(self.call('ingress.successor.preview')['ok'])
        with self.f.store.connect() as db:self.assertEqual(db.execute("SELECT COUNT(*) FROM ingress_previews WHERE json_extract(plan,'$.schema_version')=2").fetchone()[0],0)


if __name__=='__main__':unittest.main()
