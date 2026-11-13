"""新GPU请求使用Docker设备选择；旧执行体仍按原指纹清理和重放。"""
import hashlib
import io
import json
import unittest
from types import SimpleNamespace

from agents.runtime_sandbox import _DockerAPI
from core.database import canonical
import test_model_sandbox as fixtures
from test_runtime_sandbox import ACTION, BOOT, CONTAINER, IMAGE


class GPUDriverCompatibilityTests(unittest.TestCase):
    # 只复用隔离上下文和Docker夹具，基础行为仍由原测试类验证。
    setUp=fixtures.ModelSandboxTests.setUp
    probe=fixtures.ModelSandboxTests.probe
    run_probe=fixtures.ModelSandboxTests.run_probe

    def legacy_body(self):
        body=self.probe()._model_body(ACTION,IMAGE,BOOT,self.context)
        body['HostConfig']['Runtime']='nvidia'
        body['HostConfig']['DeviceRequests'][0]['Driver']='nvidia'
        del body['Labels']['local.sparkmanager.fingerprint']
        body['Labels']['local.sparkmanager.fingerprint']=hashlib.sha256(canonical({'boot':BOOT,'body':body}).encode()).hexdigest()
        return body

    def seed(self,body,*,version=None,result=None):
        request={'image_id':IMAGE,'expected_boot':BOOT,'context':self.context,'fingerprint':body['Labels']['local.sparkmanager.fingerprint']}
        if version is not None:request['body_version']=version
        with self.probe()._locked() as store,store.connect(write=True) as db:
            db.execute('INSERT INTO runtime_probes VALUES (?,?,NULL,?,?)',
                (ACTION,canonical(request),canonical({'probe':None,'reason':'probe_unconfirmed'}),canonical(result) if result else None))
        return canonical(request)

    def test_new_request_persists_explicit_body_version_and_device_selection(self):
        self.assertEqual(self.run_probe()['status'],'succeeded')
        with self.probe()._locked() as store,store.connect() as db:
            request=json.loads(db.execute('SELECT request FROM runtime_probes').fetchone()[0])
        self.assertEqual(request.get('body_version'),2)
        self.assertEqual(self.api.body['HostConfig']['Runtime'],'runc')
        self.assertEqual(self.api.body['HostConfig']['DeviceRequests'][0]['DeviceIDs'],['0'])
        self.assertEqual(self.api.body['HostConfig']['DeviceRequests'][0]['Driver'],'')

    def test_legacy_late_object_cleanup_uses_original_body_and_does_not_restart(self):
        body=self.legacy_body();request=self.seed(body)
        self.api.body=body;self.api.create_record();self.source=False;self.memory=1
        result=self.probe(context=False).recover(ACTION,IMAGE,BOOT)
        self.assertEqual(result['status'],'failed');self.assertTrue(result['cleanup_confirmed'])
        self.assertEqual(result['container_id'],CONTAINER);self.assertIsNone(self.api.record)
        self.assertEqual(self.api.count('/create?'),0);self.assertEqual(self.api.count('/start'),0)
        with self.probe()._locked() as store,store.connect() as db:
            self.assertEqual(db.execute('SELECT request FROM runtime_probes').fetchone()[0],request)

    def test_legacy_missing_object_stays_unknown_after_upgrade(self):
        self.seed(self.legacy_body())
        result=self.probe(context=False).recover(ACTION,IMAGE,BOOT)
        self.assertEqual(result['status'],'needs_attention');self.assertFalse(result['cleanup_confirmed'])
        self.assertEqual(self.api.count('/create?'),0);self.assertEqual(self.api.count('/start'),0)

    def test_legacy_fingerprint_cannot_be_relabelled_as_version_two(self):
        self.seed(self.legacy_body(),version=2)
        with self.assertRaises(ValueError):self.probe(context=False).recover(ACTION,IMAGE,BOOT)
        self.assertEqual(self.api.calls,[])

    def test_unknown_body_version_is_rejected_before_docker_access(self):
        body=self.legacy_body()
        for version in (0,1,3,True,'2'):
            with self.subTest(version=version):
                self.seed(body,version=version)
                with self.assertRaises(ValueError):self.probe(context=False).recover(ACTION,IMAGE,BOOT)
                self.assertEqual(self.api.calls,[])
                with self.probe()._locked() as store,store.connect(write=True) as db:db.execute('DELETE FROM runtime_probes')

    def test_complete_create_error_is_private_diagnostic_and_does_not_prove_cleanup(self):
        raw=b'{"message":"private-token-never-persist"}'
        response=io.BytesIO(raw);response.status=400;response.isclosed=lambda:response.closed;response.length=None
        connection=SimpleNamespace(sock=SimpleNamespace(settimeout=lambda _:None),getresponse=lambda:response,close=lambda:None,request=lambda *args,**kwargs:None)
        api=_DockerAPI(connection_factory=lambda **kwargs:connection)
        original=self.api.request
        def request(method,path,body=None,timeout=30):
            if path.startswith('/containers/create?'):
                self.api.calls.append((method,path,body));self.api.body=body
                return api.request(method,path,body,timeout)
            return original(method,path,body,timeout)
        self.api.request=request
        result=self.run_probe()
        self.assertEqual(result['status'],'needs_attention');self.assertFalse(result['cleanup_confirmed'])
        self.assertFalse(result['model_loaded']);self.assertFalse(result['inference_confirmed'])
        with self.probe()._locked() as store,store.connect() as db:
            candidate=json.loads(db.execute('SELECT candidate FROM runtime_probes').fetchone()[0])
        diagnostic=candidate.get('docker_error')
        self.assertIsInstance(diagnostic,dict)
        self.assertEqual(diagnostic['status'],400);self.assertEqual(diagnostic['body_sha256'],hashlib.sha256(raw).hexdigest())
        self.assertNotIn('private-token',canonical(candidate));self.assertNotIn('docker_error',result)
        recovered=self.probe(context=False).recover(ACTION,IMAGE,BOOT)
        self.assertFalse(recovered['cleanup_confirmed']);self.assertEqual(self.api.count('/create?'),1)
        self.api.create_record()
        final=self.probe(context=False).recover(ACTION,IMAGE,BOOT)
        self.assertEqual(final['status'],'failed');self.assertTrue(final['cleanup_confirmed'])
        self.assertEqual(self.api.count('/start'),0);self.assertEqual(self.api.count('/create?'),1)


if __name__=='__main__':unittest.main()
