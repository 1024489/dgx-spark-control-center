"""下载组件必须完整打包、只读发现独立根，并以关闭状态真实安装启动。"""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from agents.download_control import CONTROL_FILES
from core.database import canonical
from core.downloads import validate_download_manifest
from writer_fixture import prepare_writer

ROOT=Path(__file__).resolve().parent.parent
def load(name,path):
    spec=importlib.util.spec_from_file_location(name,path);value=importlib.util.module_from_spec(spec);spec.loader.exec_module(value);return value
setup=load('download_setup',ROOT/'scripts/node_setup_remote.py')
provision=load('download_provision',ROOT/'scripts/provision-nodes.py')


class DownloadPackagingTests(unittest.TestCase):
    def test_provision_script_can_resolve_own_dependencies_outside_checkout(self):
        program='import sys\nsys.path.insert(0,'+repr(str(ROOT/'tests'))+')\nfrom test_provision_controls import ProvisionControlTests,provision\nt=ProvisionControlTests();t.setUp()\nresult=provision.provision_controls(t.config,t.control,t.invoke)\nassert result["control_enabled"] is False\nprint("closed")\n'
        with tempfile.TemporaryDirectory() as outside:
            result=subprocess.run([sys.executable,'-I','-c',program],cwd=outside,capture_output=True,text=True,timeout=4)
        self.assertEqual(result.returncode,0,result.stderr);self.assertEqual(result.stdout.strip(),'closed')

    def test_new_release_has_all_fixed_dependencies_without_changing_old_layout(self):
        previous=set(CONTROL_FILES)|{'agents/power_control.py','agents/maintenance_control.py'}
        latest=previous|{'agents/ingress_control.py','core/ingress_gates.py'}
        self.assertEqual(set(setup.control_files('0.9.0')),set(CONTROL_FILES));self.assertEqual(set(setup.control_files('0.10.3')),set(CONTROL_FILES)|{'agents/power_control.py'})
        self.assertEqual(set(setup.control_files('0.11.0')),previous);self.assertEqual(set(setup.control_files('0.12.0')),previous)
        self.assertEqual(set(setup.control_files('0.13.0')),latest)
        current=latest|{'core/ingress_legacy.py','agents/ingress_migration.py'}
        self.assertEqual(set(setup.control_files('0.14.0')),current);self.assertEqual(set(setup.control_files('0.15.0')),current)
        new=current|{'agents/maintenance_recovery.py'}
        self.assertEqual(set(provision.CONTROL_FILES),new);self.assertEqual(set(setup.control_files('0.16.0')),new)
        self.assertEqual(len(setup.control_files('0.8.0')),17)

    def test_download_root_discovery_is_private_nofollow_and_readonly(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary).resolve();target=root/'downloads';target.mkdir(mode=0o700)
            result=setup.discover_download_roots({'weights':{'path':str(target)}});info=target.stat()
            self.assertEqual(result['roots'],{'weights':dict(path=str(target),identity=dict(device=info.st_dev,inode=info.st_ino))});self.assertEqual(list(target.iterdir()),[])
            link=root/'link';link.symlink_to(target,target_is_directory=True)
            with self.assertRaises(ValueError):setup.discover_download_roots({'weights':{'path':str(link)}})
            target.chmod(0o755)
            with self.assertRaises(ValueError):setup.discover_download_roots({'weights':{'path':str(target)}})

    def test_complete_closed_release_installs_and_starts_with_download_denied(self):
        with tempfile.TemporaryDirectory() as temporary:
            home=Path(temporary).resolve();legacy=home/'legacy';legacy.mkdir(mode=0o700)
            names=('remote_agent.py','resources.py','production_routes.py','power_control.py')
            for name in (*names,'manifest.json'):(legacy/name).write_text('{}')
            files={name:(ROOT/name).read_text() for name in CONTROL_FILES};digest=hashlib.sha256(canonical(files).encode()).hexdigest()
            policy=dict(version=1,node_id='worker',role='worker',legacy_root=str(legacy),files={name:hashlib.sha256((legacy/name).read_bytes()).hexdigest() for name in names},manifest_sha256=hashlib.sha256((legacy/'manifest.json').read_bytes()).hexdigest(),generation='owner-one',enabled=False,downloads=dict(enabled=False,roots={},allowed_hosts=[],reserve_bytes=8*1024**3,component_digest=digest))
            bundle=dict(version='0.9.0',files=files,digest=digest,policy=policy)
            def run(command,**kwargs):return subprocess.run(command,env=dict(os.environ,HOME=str(home)),**kwargs)
            receipt=setup.install_control(bundle,home,run);self.assertEqual(receipt['version'],'0.9.0');self.assertFalse(receipt['control_enabled'])
            entry=home/'.local/share/sparkmanager-control/current/spark_control.py'
            command=[sys.executable,'-B',str(entry)]
            def request(method,params):
                result=run(command,input=canonical(dict(version=1,id='closed',method=method,params=params)),capture_output=True,text=True,timeout=4);self.assertEqual(result.returncode,0,result.stderr);return json.loads(result.stdout)
            caps=request('capabilities',{})['result'];self.assertEqual(caps['download_protocol'],1);self.assertFalse(caps['downloads']);self.assertEqual(caps['download_roots'],[]);self.assertIn('close',caps['download_features'])
            self.assertFalse(request('download.run',{})['ok']);self.assertFalse((home/'.local/state/sparkmanager-control/actions.sqlite').exists())
            # 同一真实安装包的独立进程先关闭、再收到原run；仅boot读取使用夹具。
            root=home/'downloads';root.mkdir(mode=0o700);info=root.stat();spec=dict(path=str(root),identity=dict(device=info.st_dev,inode=info.st_ino));state=home/'.local/state/sparkmanager-control'
            policy['enabled']=True;policy['downloads'].update(enabled=True,roots={'weights':spec},allowed_hosts=['models.example.org']);prepare_writer(policy,state)
            (state/'policy.json').write_text(canonical(policy));(state/'policy.json').chmod(0o600)
            boot='11111111-2222-3333-4444-555555555555';marker=home/'unexpected-network'
            program='import sys\nfrom pathlib import Path\nsys.path.insert(0,'+repr(str(entry.parent.resolve()))+')\nfrom agents import download_control as dc\ndc.read_boot_id=lambda:'+repr(boot)+'\ndef forbidden(*args,**kwargs):\n Path('+repr(str(marker))+').write_text("unexpected")\n raise AssertionError("关闭原任务不得请求网络")\ndc.fetch_block_isolated=forbidden\nfrom agents.control_rpc import main\nmain()\n'
            command=[sys.executable,'-I','-B','-c',program]
            manifest=dict(schema_version=1,source_revision='a'*40,files=[dict(path='model.bin',url='https://models.example.org/file',size=8,sha256=hashlib.sha256(b'abcdefgh').hexdigest())])
            params=dict(node_id='worker',generation='owner-one',task_id='1'*32,action_id='2'*32,expected_boot=boot,root_id='weights',manifest=manifest,manifest_sha256=validate_download_manifest(manifest,allowed_hosts=['models.example.org'])['manifest_sha256'],registry_sha256='b'*64,actor_key_sha256='c'*64)
            frozen={key:value for key,value in params.items() if key!='expected_boot'};frozen.update(kind='download',policy_sha256=hashlib.sha256(canonical(policy).encode()).hexdigest(),root=spec);sha=hashlib.sha256(canonical(frozen).encode()).hexdigest()
            closed=request('download.close',dict(params,request_sha256=sha));self.assertTrue(closed['ok'],closed);self.assertEqual(closed['result']['state'],'cancelled')
            for method in ('download.run','download.resume'):
                response=request(method,dict(params,expected_report_revision=closed['result']['report_revision']) if method=='download.resume' else params);self.assertTrue(response['ok'],response);self.assertEqual(response['result'],closed['result'])
            self.assertFalse(marker.exists());self.assertEqual(list(root.iterdir()),[])
            policy['enabled']=False;policy['downloads']['enabled']=False;(state/'policy.json').write_text(canonical(policy))
            owner=json.loads((state/'writer.json').read_text());owner['owner']='legacy';(state/'writer.json').write_text(canonical(owner))
            ref={key:params[key] for key in ('node_id','generation','task_id','action_id')};ref['request_sha256']=sha
            self.assertEqual(request('download.status',ref)['result'],closed['result'])
