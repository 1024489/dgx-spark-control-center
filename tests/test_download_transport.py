"""协调下载只通过已登记控制通道；严格核对原节点、请求及完整资产回执。"""
import copy
import hashlib
import json
import subprocess
import threading
import unittest

from controller.download_transport import DownloadControlTransport
from core.database import canonical
from core.downloads import validate_download_manifest
import test_node_client as fixture

BOOT='11111111-2222-3333-4444-555555555555'


class DownloadTransportTests(unittest.TestCase):
    write=fixture.NodeClientTests.write
    def setUp(self):
        fixture.NodeClientTests.setUp(self);self.control.update(enabled=False,downloads=True);self.write('control.json',self.control)
        self.digest='a'*64;self.policy_sha='b'*64;self.enabled=True;self.bad={};self.features=['catalog','verify','close','ordered_reports','resume_cas']
        self.manifest=dict(schema_version=1,source_revision='c'*40,files=[dict(path='model.bin',url='https://models.example.org/file',size=8,sha256=hashlib.sha256(b'abcdefgh').hexdigest())])
        self.description=dict(schema_version=1,node_id='worker',generation='owner-one',boot_id=BOOT,policy_sha256=self.policy_sha,component_digest=self.digest,roots={'weights':dict(path='/private/downloads',identity=dict(device=1,inode=2))},allowed_hosts=['models.example.org'],reserve_bytes=1024**3,enabled=True)
        self.transport=DownloadControlTransport(self.root,home=self.home,runner=self.runner)

    def runner(self,command,**kwargs):
        request=json.loads(kwargs['input']);self.calls.append((command,request,kwargs));method=request['method']
        if method=='capabilities':
            result=dict(node_id='worker',role='worker',generation='owner-one',enabled=self.enabled,component_version='0.9.0',component_digest=self.digest,writer=dict(prepared=True,owner='manager',generation='owner-one'),download_protocol=1,downloads=self.enabled,download_roots=sorted(self.description['roots']),download_features=self.features)
        elif method=='download.describe':result=copy.deepcopy(self.description)
        elif method=='download.verify':result=dict(schema_version=1,report_revision=1,node_id='worker',generation='owner-one',task_id='1'*32,action_id='2'*32,request_sha256=self.sha,manifest_sha256=self.manifest_sha,boot_id=BOOT,verified_at=10,receipt=self.receipt())
        else:result=self.report()
        if method not in ('capabilities','download.describe'):result.update(copy.deepcopy(self.bad))
        return subprocess.CompletedProcess(command,0,canonical(dict(version=1,id=request['id'],ok=True,result=result)),'')

    def params(self):
        self.manifest_sha=validate_download_manifest(self.manifest,allowed_hosts=self.description['allowed_hosts'])['manifest_sha256']
        return dict(node_id='worker',generation='owner-one',task_id='1'*32,action_id='2'*32,expected_boot=BOOT,root_id='weights',manifest=self.manifest,manifest_sha256=self.manifest_sha,registry_sha256='d'*64,actor_key_sha256='e'*64)

    def spec(self):
        catalog=self.transport.catalog('worker',write=True);params=self.params()
        frozen={key:value for key,value in params.items() if key!='expected_boot'};frozen.update(kind='download',policy_sha256=self.policy_sha,root=self.description['roots']['weights']);self.sha=hashlib.sha256(canonical(frozen).encode()).hexdigest()
        return dict(catalog,root_id='weights',root=self.description['roots']['weights'],request=params,request_sha256=self.sha)

    def receipt(self):
        return dict(schema_version=1,task_id='1'*32,manifest_sha256=self.manifest_sha,source_revision='c'*40,payload_path='/private/downloads/download-'+('1'*32)+'/payload',total_bytes=8,files=[dict(path='model.bin',size=8,sha256=self.manifest['files'][0]['sha256'],identity=[1,4,8,5,6])],directories={'':[1,3,4096,5,6]},download_verified=True,deployable=False)

    def report(self):
        return dict(schema_version=1,report_revision=1,node_id='worker',generation='owner-one',task_id='1'*32,action_id='2'*32,request_sha256=self.sha,manifest_sha256=self.manifest_sha,root_id='weights',state='succeeded',committed_bytes=8,total_bytes=8,initialized=True,reason=None,receipt=self.receipt(),updated_at=10)

    def request(self,method='download.run'):
        params=self.params()
        if method in ('download.status','download.signal','download.verify'):
            params={key:params[key] for key in ('node_id','generation','task_id','action_id')};params['request_sha256']=self.sha
            if method=='download.signal':params['command']='pause'
            if method=='download.verify':params['expected_boot']=BOOT
        return dict(version=1,id='download',method=method,params=params)

    def test_catalog_and_fixed_download_use_dedicated_ssh_without_enabling_modes(self):
        spec=self.spec();self.assertTrue(self.transport.ready());self.assertFalse(self.control['enabled'])
        self.assertTrue(self.transport.exchange('worker',self.request(),spec)['ok'])
        command,request,kwargs=self.calls[-1];self.assertIn(str(self.root/'ssh/control_ed25519'),command);self.assertIn('StrictHostKeyChecking=yes',command);self.assertNotIn('shell',kwargs)
        self.assertEqual(request['params']['manifest'],self.manifest)

    def test_optional_cancel_event_reaches_only_local_call_not_node_payload(self):
        spec=self.spec();stop=threading.Event();request=self.request();self.transport.exchange('worker',request,spec,cancel_event=stop)
        self.assertIs(self.calls[-1][2]['cancel_event'],stop);self.assertEqual(self.calls[-1][1],request)

    def test_close_transmits_full_original_request_when_coordinator_new_writes_are_closed(self):
        spec=self.spec();self.control['downloads']=False;self.write('control.json',self.control)
        self.bad=dict(state='cancelled',committed_bytes=0,initialized=False,receipt=None,reason='cancel_requested')
        request=dict(version=1,id='close',method='download.close',params=dict(self.params(),request_sha256=self.sha))
        result=self.transport.exchange('worker',request,spec);self.assertEqual(result['result']['state'],'cancelled')
        self.assertEqual(self.calls[-1][1],request);self.assertEqual(self.calls[-1][2]['timeout'],30)
        for changes in [dict(actor_key_sha256='f'*64),dict(request_sha256='f'*64),dict(root_id='other')]:
            count=len(self.calls)
            with self.subTest(changes=changes),self.assertRaises(ValueError):self.transport.exchange('worker',dict(request,params=dict(request['params'],**changes)),spec)
            self.assertEqual(len(self.calls),count)

    def test_catalog_rejects_node_without_durable_close_capability(self):
        self.features=['catalog','verify']
        with self.assertRaises(ValueError):self.transport.catalog('worker',write=True)
        self.assertEqual([item[1]['method'] for item in self.calls],['capabilities'])

    def test_catalog_rejects_node_without_persistent_report_order_before_write(self):
        self.features=['catalog','verify','close']
        with self.assertRaises(ValueError):self.transport.catalog('worker',write=True)
        self.assertEqual([item[1]['method'] for item in self.calls],['capabilities'])

    def test_resume_uses_only_approved_original_report_revision(self):
        spec=self.spec();spec['resume_report_revision']=1;request=self.request();request['method']='download.resume';request['params']['expected_report_revision']=1
        self.assertTrue(self.transport.exchange('worker',request,spec)['ok'])
        for revision in (0,True,2):
            changed=copy.deepcopy(request);changed['params']['expected_report_revision']=revision;count=len(self.calls)
            with self.subTest(revision=revision),self.assertRaises(ValueError):self.transport.exchange('worker',changed,spec)
            self.assertEqual(len(self.calls),count)

    def test_catalog_requires_resume_compare_and_swap_capability(self):
        self.features.remove('resume_cas')
        with self.assertRaises(ValueError):self.transport.catalog('worker',write=True)
        self.assertEqual([item[1]['method'] for item in self.calls],['capabilities'])

    def test_read_status_is_available_when_new_download_switch_is_off(self):
        spec=self.spec();self.control['downloads']=False;self.write('control.json',self.control)
        self.assertFalse(self.transport.ready());self.assertTrue(self.transport.exchange('worker',self.request('download.status'),spec)['ok'])
        with self.assertRaises(ValueError):self.transport.exchange('worker',self.request(),spec)
        self.assertTrue(self.transport.exchange('worker',self.request('download.signal'),spec)['ok'])

    def test_wrong_task_actor_manifest_or_command_is_rejected_before_sending(self):
        spec=self.spec()
        for field,value in [('task_id','3'*32),('actor_key_sha256','f'*64),('manifest_sha256','f'*64),('root_id','other')]:
            request=self.request();request['params'][field]=value;count=len(self.calls)
            with self.subTest(field=field),self.assertRaises(ValueError):self.transport.exchange('worker',request,spec)
            self.assertEqual(len(self.calls),count)
        request=self.request('download.signal');request['params']['command']='start'
        with self.assertRaises(ValueError):self.transport.exchange('worker',request,spec)

    def test_swapped_or_false_success_result_is_never_accepted(self):
        spec=self.spec()
        for bad in [dict(task_id='3'*32),dict(action_id='3'*32),dict(request_sha256='f'*64),dict(root_id='other'),dict(committed_bytes=True),dict(committed_bytes=9),dict(state='unknown'),dict(receipt=None),dict(initialized=False),dict(reason='failed')]:
            self.bad=bad
            with self.subTest(bad=bad),self.assertRaises(ValueError):self.transport.exchange('worker',self.request(),spec)

    def test_final_receipt_matches_every_file_root_and_directory(self):
        spec=self.spec()
        for key,value in [('payload_path','/private/other'),('total_bytes',9),('download_verified',1),('deployable',True),('files',[]),('directories',{'other':[1,3,0,5,6]})]:
            receipt=self.receipt();receipt[key]=value;self.bad=dict(receipt=receipt)
            with self.subTest(key=key),self.assertRaises(ValueError):self.transport.exchange('worker',self.request(),spec)

    def test_component_policy_or_transport_drift_rejects_original_intent(self):
        for change in ['component','policy','key']:
            spec=self.spec()
            if change=='component':self.digest='f'*64
            elif change=='policy':self.description['policy_sha256']='f'*64
            else:(self.root/'ssh/control_ed25519').write_text('changed')
            with self.subTest(change=change),self.assertRaises(ValueError):self.transport.exchange('worker',self.request(),spec)
            self.digest='a'*64;self.description['policy_sha256']=self.policy_sha

    def test_fresh_final_verification_is_separate_from_cached_node_success(self):
        spec=self.spec();response=self.transport.exchange('worker',self.request('download.verify'),spec)
        self.assertEqual(response['result']['receipt'],self.receipt());self.assertEqual(self.calls[-1][1]['method'],'download.verify')
        self.bad=dict(boot_id='aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee')
        with self.assertRaises(ValueError):self.transport.exchange('worker',self.request('download.verify'),spec)

    def test_closed_node_write_policy_still_allows_original_status(self):
        spec=self.spec();self.enabled=False;self.description['enabled']=False;self.description['policy_sha256']='f'*64
        self.assertTrue(self.transport.exchange('worker',self.request('download.status'),spec)['ok'])
        with self.assertRaises(ValueError):self.transport.exchange('worker',self.request(),spec)

    def test_internal_request_fingerprint_must_match_before_any_send(self):
        spec=self.spec();spec['request_sha256']='f'*64;count=len(self.calls)
        with self.assertRaises(ValueError):self.transport.exchange('worker',self.request(),spec)
        self.assertEqual(len(self.calls),count)

    def test_non_text_state_and_reason_are_rejected_as_protocol_errors(self):
        spec=self.spec()
        for bad in [dict(state={}),dict(state=[]),dict(state='paused',receipt=None,reason={}),dict(state='paused',receipt=None,reason=[])]:
            self.bad=bad
            with self.subTest(bad=bad),self.assertRaises(ValueError):self.transport.exchange('worker',self.request(),spec)

    def test_expanded_receipt_budget_is_checked_before_first_control_send(self):
        from test_download_manifest import expanded_receipt_manifest
        spec=self.spec();params=self.params();params['manifest']=expanded_receipt_manifest();params['manifest_sha256']=hashlib.sha256(canonical(params['manifest']).encode()).hexdigest()
        frozen={key:value for key,value in params.items() if key!='expected_boot'};frozen.update(kind='download',policy_sha256=self.policy_sha,root=spec['root']);spec.update(request=params,request_sha256=hashlib.sha256(canonical(frozen).encode()).hexdigest());count=len(self.calls)
        with self.assertRaises(ValueError):self.transport.exchange('worker',dict(version=1,id='large',method='download.run',params=params),spec)
        self.assertEqual(len(self.calls),count)

    def test_two_valid_roots_cannot_mix_plan_id_and_actual_request_id(self):
        self.description['roots']['other']=dict(path='/private/other-downloads',identity=dict(device=1,inode=3));spec=self.spec();params=self.params()
        spec.update(root_id='other',root=self.description['roots']['other']);frozen={key:value for key,value in params.items() if key!='expected_boot'};frozen.update(kind='download',policy_sha256=self.policy_sha,root=spec['root']);spec['request_sha256']=hashlib.sha256(canonical(frozen).encode()).hexdigest();count=len(self.calls)
        with self.assertRaises(ValueError):self.transport.exchange('worker',dict(version=1,id='mixed',method='download.run',params=params),spec)
        self.assertEqual(len(self.calls),count)
