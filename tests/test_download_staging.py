"""真实私有文件和SQLite提交意图验证；不访问正式节点或已有模型目录。"""
import copy
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from agents.download_staging import DownloadStaging


class DownloadStagingTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name).resolve();os.chmod(self.root,0o700);info=self.root.stat()
        self.spec=dict(path=str(self.root),identity=dict(device=info.st_dev,inode=info.st_ino))
        self.manifest=dict(schema_version=1,source_revision='a'*40,files=[dict(path='model/weights.bin',url='https://models.example.org/file',size=8,sha256=hashlib.sha256(b'abcdefgh').hexdigest()),dict(path='config.json',url='https://models.example.org/config',size=0,sha256=hashlib.sha256(b'').hexdigest())])
        self.binding=dict(node_id='worker',generation='generation1',registry_sha256='b'*64,actor_key_sha256='c'*64)
        self.task='1'*32;self.folder=self.root/('download-'+self.task);self.file=self.folder/'payload/model/weights.bin'

    def session(self,*,create=False,**changes):
        values=dict(spec=self.spec,task_id=self.task,manifest=self.manifest,allowed_hosts=['models.example.org'],binding=self.binding,create=create,block_size=4,rate=0);values.update(changes)
        return DownloadStaging(**values)

    def reply(self,offset=0,*,data=None,**changes):
        result=dict(data=(b'abcd' if offset==0 else b'efgh') if data is None else data,offset=offset,total_size=8,source_host='models.example.org',etag='"v1"',resume_supported=True);result.update(changes);return result

    def first(self):
        with self.session(create=True) as session:
            self.assertEqual(session.recover_file(0)['committed_bytes'],0);session.append(0,self.reply())

    def test_reopen_recovers_same_prefix_and_atomically_marks_complete_asset(self):
        self.first()
        with self.session() as session:
            self.assertEqual(session.recover_file(0)['committed_bytes'],4);session.append(0,self.reply(4));session.recover_file(1)
            receipt=session.publish();self.assertTrue(receipt['download_verified']);self.assertFalse(receipt['deployable']);self.assertEqual(receipt['total_bytes'],8)
            self.assertEqual(session.publish(),receipt)
        self.assertEqual(self.file.read_bytes(),b'abcdefgh');self.assertEqual((self.folder/'payload/config.json').read_bytes(),b'')
        with self.session() as session:self.assertEqual(session.publish(),receipt)

    def test_existing_directory_is_never_adopted_by_create(self):
        self.folder.mkdir(mode=0o700);sentinel=self.folder/'existing';sentinel.write_bytes(b'preserve')
        with self.assertRaises((ValueError,FileExistsError)):
            with self.session(create=True):pass
        self.assertEqual(sentinel.read_bytes(),b'preserve')

    def test_manifest_node_generation_actor_root_and_block_binding_cannot_change(self):
        self.first();changed=copy.deepcopy(self.manifest);changed['files'][0]['sha256']='d'*64
        cases=[dict(manifest=changed),dict(binding=dict(self.binding,generation='generation2')),dict(binding=dict(self.binding,actor_key_sha256='d'*64)),dict(block_size=2),dict(spec=dict(self.spec,identity=dict(device=0,inode=0)))]
        for changes in cases:
            with self.subTest(changes=changes),self.assertRaises(ValueError):
                with self.session(**changes):pass
        self.assertEqual(self.file.read_bytes(),b'abcd')

    def test_unverified_prefix_or_wrong_reply_never_appends(self):
        self.first()
        with self.session() as session:
            with self.assertRaises(ValueError):session.append(0,self.reply(4))
            session.recover_file(0)
            for reply in [self.reply(0),self.reply(4,etag='"changed"'),self.reply(4,data=b'efg'),self.reply(4,source_host='other.example.org')]:
                with self.subTest(reply=reply),self.assertRaises(ValueError):session.append(0,reply)
        self.assertEqual(self.file.read_bytes(),b'abcd')

    def test_source_without_strong_range_validator_never_writes_partial_file(self):
        with self.session(create=True) as session:
            session.recover_file(0)
            with self.assertRaises(ValueError):session.append(0,self.reply(etag=None,resume_supported=False))
        self.assertEqual(self.file.read_bytes(),b'')

    def test_incomplete_and_bad_final_digest_never_publish(self):
        self.first()
        with self.session() as session:
            with self.assertRaises(ValueError):session.publish()
            session.recover_file(0);session.append(0,self.reply(4,data=b'xxxx'))
            with self.assertRaises(ValueError):session.publish()
            self.assertFalse(session.progress()['published'])

    def test_tampered_committed_prefix_is_preserved_and_not_truncated(self):
        self.first();self.file.write_bytes(b'xxxx')
        with self.session() as session:
            with self.assertRaises(ValueError):session.recover_file(0)
        self.assertEqual(self.file.read_bytes(),b'xxxx')

    def test_unknown_tail_without_original_intent_is_not_trimmed(self):
        self.first()
        with self.file.open('ab') as stream:stream.write(b'unknown')
        with self.session() as session:
            with self.assertRaises(ValueError):session.recover_file(0)
        self.assertEqual(self.file.read_bytes(),b'abcdunknown')

    def test_pending_tail_is_trimmed_only_after_original_prefix_hash_passes(self):
        self.first()
        def crash(phase):
            if phase=='data_synced':raise RuntimeError('合成中断')
        with self.session(checkpoint=crash) as session:
            session.recover_file(0)
            with self.assertRaises(RuntimeError):session.append(0,self.reply(4))
        self.assertEqual(self.file.read_bytes(),b'abcdefgh')
        with self.session() as session:
            self.assertEqual(session.recover_file(0)['committed_bytes'],4);self.assertEqual(self.file.read_bytes(),b'abcd');session.append(0,self.reply(4));session.publish()

    def test_pending_intent_does_not_authorize_trimming_a_changed_prefix(self):
        self.first()
        def crash(phase):
            if phase=='data_synced':raise RuntimeError('合成中断')
        with self.session(checkpoint=crash) as session:
            session.recover_file(0)
            with self.assertRaises(RuntimeError):session.append(0,self.reply(4))
        self.file.write_bytes(b'xxxxefgh')
        with self.session() as session:
            with self.assertRaises(ValueError):session.recover_file(0)
        self.assertEqual(self.file.read_bytes(),b'xxxxefgh')

    def test_symlink_hardlink_fifo_directory_or_journal_replacement_is_refused(self):
        for kind in ['symlink','hardlink','fifo','directory','journal']:
            with self.subTest(kind=kind):
                self.task=hashlib.md5(kind.encode()).hexdigest();self.folder=self.root/('download-'+self.task);self.file=self.folder/'payload/model/weights.bin';self.first()
                if kind=='journal':
                    journal=self.folder/'state.sqlite';journal.rename(self.folder/'old-state.sqlite');journal.write_bytes((self.folder/'old-state.sqlite').read_bytes());os.chmod(journal,0o600)
                else:
                    self.file.unlink()
                    if kind=='symlink':self.file.symlink_to('/dev/null')
                    elif kind=='hardlink':
                        external=self.root/(kind+'-external');external.write_bytes(b'abcd');os.chmod(external,0o600);os.link(external,self.file)
                    elif kind=='fifo':os.mkfifo(self.file,0o600)
                    else:self.file.mkdir(mode=0o700)
                with self.assertRaises((ValueError,OSError)):
                    with self.session() as session:session.recover_file(0)

    def test_root_lock_prevents_a_second_session(self):
        with self.session(create=True):
            with self.assertRaises(ValueError):
                with self.session():pass

    def test_denied_policy_does_not_create_root_lock_or_task(self):
        with self.assertRaises(ValueError):
            with self.session(create=True,guard=lambda:False):pass
        self.assertEqual(list(self.root.iterdir()),[])

    def test_policy_cancellation_between_data_and_commit_leaves_recoverable_intent(self):
        self.first();allowed=[True]
        def checkpoint(phase):
            if phase=='data_synced':allowed[0]=False
        with self.session(guard=lambda:allowed[0],checkpoint=checkpoint) as session:
            session.recover_file(0)
            with self.assertRaises(ValueError):session.append(0,self.reply(4))
        with self.session() as session:self.assertEqual(session.recover_file(0)['committed_bytes'],4)

    def test_disk_write_failure_keeps_original_committed_bytes_and_intent(self):
        self.first()
        with self.session() as session:
            session.recover_file(0)
            with patch('agents.download_staging.os.pwrite',side_effect=OSError(28,'磁盘空间不足')),self.assertRaises(OSError):session.append(0,self.reply(4))
        with self.session() as session:self.assertEqual(session.recover_file(0)['committed_bytes'],4)

    def test_unknown_payload_member_prevents_publication(self):
        self.first()
        with self.session() as session:
            session.recover_file(0);session.append(0,self.reply(4));(self.folder/'payload/unknown').write_bytes(b'other')
            with self.assertRaises(ValueError):session.publish()

    def test_member_added_after_final_scan_cannot_publish_verified_asset(self):
        self.first()
        with self.session() as session:
            session.recover_file(0);session.append(0,self.reply(4));original=session._payload_members;calls=[0]
            def scan():
                result=original();calls[0]+=1
                if calls[0]==2:(self.folder/'payload/unknown-after-scan').write_bytes(b'other')
                return result
            with patch.object(session,'_payload_members',side_effect=scan),self.assertRaises(ValueError):session.publish()
            self.assertIsNone(session.db.execute("SELECT value FROM metadata WHERE name='published'").fetchone()[0])

    def test_member_added_after_publication_invalidates_current_progress(self):
        self.first()
        with self.session() as session:
            session.recover_file(0);session.append(0,self.reply(4));session.publish();(self.folder/'payload/unknown-after-publication').write_bytes(b'other')
            with self.assertRaises(ValueError):session.progress()

    def test_sql_wait_permission_or_content_change_never_delivers_publication(self):
        for kind in ['exclusive_guard','commit_guard','commit_content']:
            with self.subTest(kind=kind):
                self.task=hashlib.md5(kind.encode()).hexdigest();self.folder=self.root/('download-'+self.task);self.file=self.folder/'payload/model/weights.bin';self.first();allowed=[True]
                with self.session(guard=lambda:allowed[0]) as session:
                    session.recover_file(0);session.append(0,self.reply(4));original=session._payload_members;calls=[0];ready=threading.Event();committing=threading.Event();errors=[];threads=[]
                    def hold():
                        try:
                            with sqlite3.connect(self.folder/'state.sqlite',timeout=1) as db:
                                db.execute('BEGIN EXCLUSIVE' if kind=='exclusive_guard' else 'BEGIN');db.execute('SELECT * FROM metadata').fetchall();ready.set()
                                if kind=='exclusive_guard':time.sleep(.1)
                                elif not committing.wait(timeout=2):raise AssertionError('未到达COMMIT等待窗口')
                                if kind=='commit_content':self.file.write_bytes(b'XXXXXXXX')
                                else:allowed[0]=False
                                db.rollback()
                        except BaseException as error:errors.append(error);ready.set()
                    def scan():
                        result=original();calls[0]+=1
                        if calls[0]==2:
                            thread=threading.Thread(target=hold);threads.append(thread);thread.start();self.assertTrue(ready.wait(timeout=2))
                        return result
                    session.db.set_trace_callback(lambda sql:committing.set() if sql=='COMMIT' else None)
                    try:
                        with patch.object(session,'_payload_members',side_effect=scan),self.assertRaises(ValueError):session.publish()
                    finally:
                        for thread in threads:thread.join(timeout=3);self.assertFalse(thread.is_alive())
                    self.assertEqual(errors,[]);self.assertIsNone(session.db.execute("SELECT value FROM metadata WHERE name='published'").fetchone()[0])
