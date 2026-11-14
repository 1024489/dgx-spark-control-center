"""本地候选命令保持原文件、私有输出及非部署边界。"""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest

from test_ingress_gates import configuration

SCRIPT=Path(__file__).resolve().parents[1]/'scripts/prepare-ingress-gates.py'


class LocalIngressGateCandidateTests(unittest.TestCase):
    def setUp(self):
        spec=importlib.util.spec_from_file_location('local_ingress_candidate',SCRIPT)
        self.module=importlib.util.module_from_spec(spec);spec.loader.exec_module(self.module)
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.root=Path(self.temp.name)
        self.source=self.root/'source.conf';self.output=self.root/'candidate.json';self.raw=configuration()+b'# fixture-private-must-not-be-stdout\n';self.source.write_bytes(self.raw)
        self.sha=hashlib.sha256(self.raw).hexdigest()

    def build(self,**changes):
        values=dict(service='qwen',source=self.source,expected_sha256=self.sha,output=self.output);values.update(changes)
        return self.module.prepare_local_candidate(**values)

    def test_private_candidate_contains_exact_backup_and_does_not_modify_source(self):
        before=self.source.stat();summary=self.build();value=json.loads(self.output.read_text())
        self.assertEqual(value['before'].encode(),self.raw);self.assertEqual(self.source.read_bytes(),self.raw)
        self.assertEqual((before.st_mtime_ns,before.st_ino),(self.source.stat().st_mtime_ns,self.source.stat().st_ino))
        self.assertEqual(stat.S_IMODE(self.output.stat().st_mode),0o600)
        self.assertEqual(summary['candidate_sha256'],value['sha256']);self.assertIs(summary['installed'],False)
        self.assertNotIn('before',summary);self.assertNotIn('after',summary)

    def test_existing_output_is_never_overwritten(self):
        self.output.write_text('existing-fixture')
        with self.assertRaises(FileExistsError):self.build()
        self.assertEqual(self.output.read_text(),'existing-fixture')

    def test_output_symlink_cannot_overwrite_its_target(self):
        target=self.root/'sentinel';target.write_text('kept');self.output.symlink_to(target)
        with self.assertRaises(FileExistsError):self.build()
        self.assertEqual(target.read_text(),'kept');self.assertTrue(self.output.is_symlink())

    def test_input_link_fifo_and_directory_refused_before_output(self):
        link=self.root/'linked.conf';link.symlink_to(self.source);fifo=self.root/'fifo';os.mkfifo(fifo)
        for source in (link,fifo,self.root):
            with self.subTest(source=source.name),self.assertRaises((OSError,ValueError)):self.build(source=source)
            self.assertFalse(self.output.exists())

    def test_stale_source_sha_and_oversize_refused_before_output(self):
        with self.assertRaises(ValueError):self.build(expected_sha256='f'*64)
        self.assertFalse(self.output.exists())
        self.source.write_bytes(self.raw+b'x'*131072)
        with self.assertRaises(ValueError):self.build(expected_sha256=hashlib.sha256(self.source.read_bytes()).hexdigest())
        self.assertFalse(self.output.exists())

    def test_cli_only_prints_candidate_summary(self):
        command=[sys.executable,str(SCRIPT),'--service','qwen','--source',str(self.source),'--sha256',self.sha,'--output',str(self.output)]
        result=subprocess.run(command,capture_output=True,text=True,timeout=5)
        self.assertEqual(result.returncode,0,result.stderr);summary=json.loads(result.stdout)
        self.assertEqual(summary['service'],'qwen');self.assertIs(summary['installed'],False)
        self.assertNotIn('fixture-private',result.stdout+result.stderr)
        self.assertEqual(self.source.read_bytes(),self.raw)

    def test_cli_failure_does_not_claim_success_or_print_configuration(self):
        result=subprocess.run([sys.executable,str(SCRIPT),'--service','qwen','--source',str(self.source),'--sha256','f'*64,'--output',str(self.output)],capture_output=True,text=True,timeout=5)
        self.assertEqual(result.returncode,1);self.assertEqual(result.stdout,'')
        self.assertIn('候选未生成',result.stderr);self.assertNotIn('fixture-private',result.stderr);self.assertFalse(self.output.exists())
