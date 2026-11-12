"""既有采集源仅从固定登记文件读元数据，源码变化或读取超时保持未知。"""
import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import io
import email.message
import urllib.request
import urllib.response

from controller.usage_source import collect_health, collect_legacy, load_legacy, read_policy, read_source
from core.usage import UsageSelection, day_bounds


class UsageSourceTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name); self.root.chmod(0o700); self.legacy=self.root/'legacy'; self.legacy.mkdir()
        self.legacy.joinpath('data').mkdir(); self.legacy.joinpath('scope.json').write_text(json.dumps({'started_at_ms':day_bounds('2026-11-09')[0]}))
        stats='def day_bounds(day): return (0,1)\n'
        reader="""from pathlib import Path
ROOT=Path(ROOT_VALUE)
DB=ROOT/'data/usage.sqlite3'
AUDITS={'qwen':'chat-entry','deepseek':'deep-entry','embedding':'vector-entry'}
def caller_name(address): return '共享来源 · '+address
def logs(container,start,end): return iter([])
def audit_record(value,route): return value
""".replace('ROOT_VALUE',repr(str(self.legacy)))
        self.legacy.joinpath('usage_stats.py').write_text(stats); self.legacy.joinpath('usage_read.py').write_text(reader)
        files={name:hashlib.sha256((self.legacy/name).read_bytes()).hexdigest() for name in ('usage_read.py','usage_stats.py')}
        self.policy={'version':1,'root':str(self.legacy),'files':files,'source_id':'spark','label':'登记调用入口'}
        self.path=self.root/'usage-source.json'; self.path.write_text(json.dumps(self.policy)); self.path.chmod(0o600)
        self.selection=UsageSelection.parse({'date_from':'2026-11-10','date_to':'2026-11-11'})
        with sqlite3.connect(self.legacy/'data/usage.sqlite3') as db:
            db.execute('CREATE TABLE requests(id TEXT PRIMARY KEY,timestamp_ms INTEGER,kind TEXT,route TEXT,caller_id TEXT,model TEXT,outcome TEXT,status INTEGER,duration_ms REAL,input_tokens INTEGER,output_tokens INTEGER,total_tokens INTEGER,prompt TEXT)')
            db.execute('INSERT INTO requests VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',('a'*32,day_bounds('2026-11-10')[0],'chat','qwen','192.0.2.1','model','error',200,20,None,None,None,'private-must-not-read'))

    def test_registered_range_reads_metadata_without_exposing_body(self):
        policy=read_policy(self.path)
        with patch('controller.usage_source.collect_health',return_value=({'alive':True},None)):
            value=collect_legacy(policy,self.selection)
        self.assertEqual(value['status'],'ok'); self.assertEqual(len(value['records']),1)
        self.assertEqual(value['records'][0]['outcome'],'error'); self.assertIsNone(value['records'][0]['total_tokens'])
        self.assertNotIn('private-must-not-read',str(value)); self.assertFalse(value['retention_verified'])

    def test_policy_and_registered_source_identity_are_required(self):
        self.path.chmod(0o644)
        with self.assertRaises(ValueError): read_policy(self.path)
        self.path.chmod(0o600); self.legacy.joinpath('usage_read.py').write_text('raise RuntimeError("changed-code-must-not-run")')
        with self.assertRaises(ValueError): collect_legacy(read_policy(self.path),self.selection)

    def test_policy_rejects_arbitrary_program_names_and_symlinks(self):
        for changed in ({'command':'anything'},{'files':{'other.py':'a'*64}},{'root':'relative'}):
            self.path.write_text(json.dumps({**self.policy,**changed}))
            with self.assertRaises(ValueError): read_policy(self.path)
        self.path.unlink(); self.path.symlink_to(self.legacy/'scope.json')
        with self.assertRaises(ValueError): read_policy(self.path)

    def test_missing_database_and_logs_are_partial_not_a_complete_zero(self):
        (self.legacy/'data/usage.sqlite3').unlink()
        with patch('controller.usage_source.collect_health',return_value=({},'采集健康不可达')):
            value=collect_legacy(read_policy(self.path),self.selection)
        self.assertEqual(value['status'],'partial'); self.assertTrue(value['errors'])

    def test_actual_isolated_source_process_and_missing_configuration(self):
        missing=read_source(self.root/'missing',self.selection)
        self.assertEqual(missing['status'],'not_configured')
        value=read_source(self.root,self.selection)
        self.assertEqual(len(value['records']),1); self.assertNotIn('private-must-not-read',str(value))

    def test_source_deadline_returns_unknown_and_kills_only_its_process_group(self):
        with patch('controller.usage_source.subprocess.Popen') as process:
            import subprocess
            process.return_value.__enter__.return_value.communicate.side_effect=[subprocess.TimeoutExpired('fixed-source',12),('',None)]
            process.return_value.__enter__.return_value.pid=123456
            with patch('controller.usage_source.os.killpg') as kill:
                value=read_source(self.root,self.selection)
            self.assertEqual(value['status'],'unavailable'); kill.assert_called_once()

    def test_fixed_collector_probe_refuses_redirect_to_another_destination(self):
        calls=[]
        def open_http(request):
            calls.append(request.full_url); headers=email.message.Message()
            if len(calls)==1:
                headers['Location']='http://127.0.0.1:9/other'; code=302; body=b''
            else: code=200; body=b'{"alive":true,"written":7}'
            response=urllib.response.addinfourl(io.BytesIO(body),headers,request.full_url,code)
            response.msg='Found' if code==302 else 'OK'; return response
        with patch.object(urllib.request.HTTPHandler,'http_open',side_effect=open_http):
            value,warning=collect_health()
        self.assertEqual(value,{}); self.assertIsNotNone(warning)
        self.assertEqual(calls,['http://127.0.0.1:19084/health'])

    def test_exact_record_limit_does_not_mistake_duplicate_log_rows_for_truncation(self):
        policy=read_policy(self.path); reader=load_legacy(policy)
        reader.logs=lambda *args:iter([{'id':'a'*32}])
        with patch('controller.usage_source.LIMIT',1),patch('controller.usage_source.load_legacy',return_value=reader),patch('controller.usage_source.collect_health',return_value=({'alive':True},None)):
            value=collect_legacy(policy,self.selection)
        self.assertEqual(value['status'],'ok'); self.assertEqual(len(value['records']),1); self.assertEqual(value['errors'],[])
