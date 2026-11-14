"""实际旧入口源码的新门禁兼容；Docker、HTTP及配置均为隔离夹具。"""
import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

SOURCE=Path(__file__).with_name('fixtures').joinpath('legacy-ingress-head.py.txt').read_bytes()
def sha(raw):return hashlib.sha256(raw).hexdigest()


class IngressLegacyTests(unittest.TestCase):
    def setUp(self):
        from core.ingress_legacy import prepare_legacy_gate_source
        self.prepare=prepare_legacy_gate_source;self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.names={'qwen':'spark-vllm-dify-proxy','deepseek':'spark-deepseek-dify-proxy','embedding':'spark-production-router'}
        self.ids={name:str(i)*64 for i,name in enumerate(self.names.values(),1)};self.running={name:True for name in self.names.values()};self.files={name:set() for name in self.names.values()};self.calls=[];self.fail=None
        self.routes=types.ModuleType('production_routes');self.routes.ROUTER=self.names['embedding'];self.routes.route_state=lambda _:dict(mode='head',verified=True);self.routes.set_route=lambda *a,**k:dict(ok=True)
        resources=types.ModuleType('resources');resources.collect=lambda:{}
        power=types.ModuleType('power_control');power.capabilities=lambda:{}
        self.module={'__name__':'isolated_legacy'}
        value=self.prepare(SOURCE,sha(SOURCE));self.value=value
        with patch.dict(sys.modules,production_routes=self.routes,resources=resources,power_control=power):exec(compile(value['after'],'isolated_legacy.py','exec'),self.module)
        path=Path(self.temp.name)/'manifest.json';path.write_text(json.dumps(dict(role='head',files={},containers={n:{} for n in self.names.values()})));self.module['MANIFEST']=path
        self.module['checked']=self.checked;self.module['run']=self.docker_run;self.module['subprocess']=types.SimpleNamespace(run=self.command)
    def checked(self,name):
        self.assertIn(name,self.ids);return dict(Id=self.ids[name],State=dict(Running=self.running[name]))
    def name(self,identity):return next(name for name,value in self.ids.items() if value==identity)
    def docker_run(self,args,**kwargs):
        self.calls.append(args);self.assertEqual(args[0],'docker');name=self.name(args[2])
        if self.fail==args[3:]:raise RuntimeError('隔离动作失败')
        if args[1]=='start':self.running[name]=True;self.files[name].clear();return ''
        self.assertEqual(args[1],'exec')
        if args[3]=='touch':self.files[name].add(args[4])
        elif args[3]=='rm':self.assertEqual(args[4],'-f');self.files[name].discard(args[5])
        else:self.failTest('未允许的固定动作')
        return ''
    def command(self,args,**kwargs):
        self.calls.append(args);self.assertEqual(args[:2],['docker','exec']);self.assertEqual(args[3:5],['test','-f']);name=self.name(args[2])
        return subprocess.CompletedProcess(args,2 if self.fail==args[3:] else 0 if args[5] in self.files[name] else 1)
    def call(self,op,arg=''):
        with patch.object(sys,'argv',['remote_agent.py',op]+([arg] if arg else [])):return self.module['main']()
    def state(self,mode):return self.module['_spark_ingress_state'](mode)
    def change(self,mode,opened):return self.module['_spark_ingress_change'](mode,opened)

    def test_actual_legacy_source_is_standalone_and_repeatable(self):
        self.assertEqual(self.value['before'].encode(),SOURCE);self.assertEqual(self.value['before_sha256'],sha(SOURCE));self.assertEqual(self.value['after_sha256'],sha(self.value['after'].encode()))
        self.assertNotIn('from agents.',self.value['after']);self.assertNotIn('from core.',self.value['after']);self.assertEqual(self.value,self.prepare(SOURCE,sha(SOURCE)))
        for key in ('installed','services_restored','business_verified'):self.assertIs(self.value[key],False)
    def test_running_three_ingresses_default_closed_without_permit(self):
        for mode in self.names:
            with self.subTest(mode=mode):self.assertEqual(self.state(mode),'blocked')
    def test_explicit_open_and_block_use_fixed_container_ids_and_both_markers(self):
        for mode,name in self.names.items():
            with self.subTest(mode=mode):
                self.change(mode,True);self.assertEqual(self.state(mode),'open');self.change(mode,False);self.assertEqual(self.state(mode),'blocked')
                self.assertNotIn(self.value['permits'][mode],self.files[name]);self.assertIn(self.value['blocks'][mode],self.files[name])
        self.assertTrue(all(args[2] in self.ids.values() for args in self.calls))
    def test_old_block_still_wins_even_when_permit_exists(self):
        for mode,name in self.names.items():
            self.files[name].update([self.value['permits'][mode],self.value['blocks'][mode]]);self.assertEqual(self.state(mode),'blocked')
    def test_stopped_is_closed_and_open_never_starts_it(self):
        for mode,name in self.names.items():
            self.running[name]=False;before=copy.deepcopy(self.calls);self.assertEqual(self.state(mode),'blocked');self.assertEqual(self.calls,before)
            with self.assertRaises(RuntimeError):self.change(mode,True)
            self.change(mode,False);self.assertEqual(self.calls,before)
    def test_prepare_start_all_stays_closed_and_again_after_tmpfs_restart(self):
        for mode,name in self.names.items():self.running[name]=False
        self.assertTrue(self.call('prepare-ingress','all')['ok'])
        self.assertTrue(all(self.running.values()));self.assertTrue(all(self.state(mode)=='blocked' for mode in self.names))
        for mode,name in self.names.items():self.change(mode,True);self.running[name]=False
        self.call('prepare-ingress','all');self.assertTrue(all(self.state(mode)=='blocked' for mode in self.names))
    def test_prepare_running_ingress_revokes_existing_permit(self):
        for mode in self.names:self.change(mode,True)
        self.call('prepare-ingress','all');self.assertTrue(all(self.state(mode)=='blocked' for mode in self.names))
    def test_legacy_start_ingress_retains_explicit_vector_open_behavior(self):
        self.running[self.names['embedding']]=False;self.call('start-ingress');self.assertEqual(self.state('embedding'),'open');self.assertEqual(self.state('qwen'),'blocked')
    def test_new_vector_open_is_separate_from_closed_preparation(self):
        self.call('prepare-ingress');self.assertEqual(self.state('embedding'),'blocked');self.call('open-ingress');self.assertEqual(self.state('embedding'),'open')
    def test_ordinary_legacy_question_open_now_writes_permit(self):
        self.call('open','all');self.assertEqual(self.state('qwen'),'open');self.assertEqual(self.state('deepseek'),'open');self.call('block','all');self.assertEqual(self.state('qwen'),'blocked')
    def test_probe_error_is_unknown_not_open(self):
        self.fail=['test','-f',self.value['blocks']['qwen']];self.assertEqual(self.state('qwen'),'unknown')
        self.fail=['test','-f',self.value['permits']['qwen']];self.assertEqual(self.state('qwen'),'unknown')
    def test_failed_block_does_not_restore_permission(self):
        self.change('qwen',True);self.fail=['touch',self.value['blocks']['qwen']]
        with self.assertRaises(RuntimeError):self.change('qwen',False)
        self.assertNotIn(self.value['permits']['qwen'],self.files[self.names['qwen']]);self.assertEqual(self.state('qwen'),'blocked')
    def test_power_drain_failure_keeps_vector_closed(self):
        self.change('embedding',True);self.module['status']=lambda:dict(engines={},gates=dict(qwen='blocked',deepseek='blocked'))
        self.routes.set_route=lambda *a,**k:(_ for _ in ()).throw(RuntimeError('排空未确认'))
        with self.assertRaises(RuntimeError):self.call('prepare-power')
        self.assertEqual(self.state('embedding'),'blocked')
    def test_unknown_parameters_never_become_paths_or_commands(self):
        for args in (('shell',True),('qwen',1),('qwen',None)):
            with self.subTest(args=args),self.assertRaises(ValueError):self.change(*args)
        with self.assertRaises(ValueError):self.call('prepare-ingress','../../tmp/other')
        self.assertEqual(self.calls,[])
    def test_wrong_digest_partial_duplicate_or_already_patched_source_refused(self):
        with self.assertRaises(ValueError):self.prepare(SOURCE,'f'*64)
        for raw in (b'',SOURCE.replace(b"if op == 'start-ingress'",b"if op == 'other'"),SOURCE+SOURCE,self.value['after'].encode(),SOURCE+b'\0'):
            with self.subTest(digest=sha(raw)),self.assertRaises(ValueError):self.prepare(raw,sha(raw))
