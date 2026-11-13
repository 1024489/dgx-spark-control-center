"""电源准入的真实私有文件IO和旧探针结构；root所有权只用元数据夹具。"""
import copy
import hashlib
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from agents import power_control as power
from test_power_worker import BOOT


class PowerLocalEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='power-local-evidence-');self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name).resolve();self.helper=self.root/'helper';self.helper.write_text('# 仅文件身份夹具\n');self.helper.chmod(0o700)
        self.sha=hashlib.sha256(self.helper.read_bytes()).hexdigest();self.file_uid=0;self.bad_parent=False
        lstat=Path.lstat;fstat=os.fstat
        def metadata(info,**changes):
            value={name:getattr(info,name) for name in ('st_dev','st_ino','st_mode','st_uid','st_nlink','st_size','st_mtime_ns','st_ctime_ns')};value.update(changes);return SimpleNamespace(**value)
        def named(path,*args,**kwargs):
            if path==self.helper:return metadata(lstat(path,*args,**kwargs),st_uid=self.file_uid)
            if path in (self.helper.parent,Path('/usr/local'),Path('/usr'),Path('/')):
                return metadata(lstat(Path('/')),st_uid=1 if self.bad_parent else 0)
            return lstat(path,*args,**kwargs)
        for control in (patch.object(power,'HELPER',self.helper),patch.object(Path,'lstat',new=named),patch.object(os,'fstat',side_effect=lambda fd:metadata(fstat(fd),st_uid=self.file_uid))):
            control.start();self.addCleanup(control.stop)
    def test_matching_regular_file_returns_hash_device_inode(self):
        result=power.helper_identity(self.sha);info=self.helper.stat()
        self.assertEqual(result,dict(sha256=self.sha,device=info.st_dev,inode=info.st_ino))
    def test_missing_or_source_mismatched_file_is_rejected(self):
        with self.assertRaises(ValueError):power.helper_identity('f'*64)
        self.helper.unlink()
        with self.assertRaises(OSError):power.helper_identity(self.sha)
    def test_symlink_and_hardlink_are_rejected(self):
        other=self.root/'other';self.helper.rename(other);self.helper.symlink_to(other)
        with self.assertRaises(OSError):power.helper_identity(self.sha)
        self.helper.unlink();os.link(other,self.helper)
        with self.assertRaises(ValueError):power.helper_identity(self.sha)
    def test_fifo_is_rejected_without_waiting_for_a_writer(self):
        self.helper.unlink();os.mkfifo(self.helper,0o600)
        with self.assertRaises(ValueError):power.helper_identity(self.sha)
    def test_foreign_or_writable_or_nonexecutable_source_is_rejected(self):
        self.file_uid=1
        with self.assertRaises(ValueError):power.helper_identity(self.sha)
        self.file_uid=0
        for mode in (0o720,0o600):
            self.helper.chmod(mode)
            with self.subTest(mode=mode),self.assertRaises(ValueError):power.helper_identity(self.sha)
    def test_untrusted_parent_or_source_change_during_read_is_rejected(self):
        self.bad_parent=True
        with self.assertRaises(ValueError):power.helper_identity(self.sha)
        self.bad_parent=False;read=os.read
        def changed(fd,size):
            value=read(fd,size);self.helper.write_text('# 已被外部替换内容\n');return value
        with patch.object(os,'read',side_effect=changed),self.assertRaises(ValueError):power.helper_identity(self.sha)
    def test_real_worker_status_requires_stopped_containers_and_inactive_blocked_video(self):
        (self.root/'manifest.json').write_text(json.dumps(dict(role='worker',containers={'registered-model':{}})))
        raw=dict(role='worker',files_match=True,containers={'registered-model':dict(identity_matches=True,running=False)},engines={'qwen':dict(running=False)},video=dict(active=False,service_state='inactive',blocked=True),resources=dict(boot_id=BOOT))
        node=SimpleNamespace(root=self.root,policy=dict(role='worker'),invoke=lambda _:copy.deepcopy(raw))
        self.assertEqual(power.state(node),dict(boot_id=BOOT,blocked=True,idle=True))
        for change in [dict(active=True),dict(service_state='failed'),dict(error='unknown')]:
            original=copy.deepcopy(raw['video']);raw['video'].update(change)
            with self.subTest(change=change):self.assertFalse(power.state(node)['idle'])
            raw['video']=original
        raw['video']['blocked']=False;self.assertFalse(power.state(node)['blocked'])
        raw['files_match']=False;self.assertFalse(power.state(node)['idle'])
