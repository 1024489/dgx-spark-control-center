"""一致性管理备份与只允许离线核验的恢复目录。"""
import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
import zipfile
from unittest.mock import patch
from pathlib import Path

from controller.backups import ManagementBackup
from controller.backups import sync_directory
from controller.rpc import RPCService


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name).resolve()/'source';self.root.mkdir(mode=0o700)
        self.service=RPCService(self.root)
        self.task=self.service.tasks.submit('uid:501','old-task','inspect',{})
        self.service.tasks.claim(self.task['id'],['node:worker'])
        self.service.tasks.transition(self.task['id'],'needs_attention','保留原锁')
        self.control=b'{"enabled":true,"generation":"original"}'
        (self.root/'control.json').write_bytes(self.control);(self.root/'control.json').chmod(0o600)
        (self.root/'ssh').mkdir(mode=0o700)
        for name,data in [('control_ed25519',b'PRIVATE KEY NOT INCLUDED'),('readonly_ed25519',b'OTHER PRIVATE KEY'),('known_hosts',b'spark ssh-ed25519 public-host-key\n')]:
            (self.root/'ssh'/name).write_bytes(data);(self.root/'ssh'/name).chmod(0o600)
        self.backups=ManagementBackup(self.root)

    def test_full_database_backup_has_manifest_and_excludes_credentials(self):
        receipt=self.backups.create('a'*32)
        self.assertEqual(receipt['backup_id'],'a'*32);self.assertFalse(receipt['credentials_included'])
        path=self.root/'backups'/('a'*32+'.sparkbackup')
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(),receipt['sha256'])
        self.assertEqual(path.stat().st_mode&0o777,0o600)
        with zipfile.ZipFile(path) as archive:
            self.assertEqual(set(archive.namelist()),{'manifest.json','control.sqlite','configuration/control.json','configuration/known_hosts'})
            manifest=json.loads(archive.read('manifest.json'))
            self.assertEqual(manifest['tables']['resource_locks']['rows'],1)
            self.assertEqual(archive.read('configuration/control.json'),self.control)
            self.assertNotIn(b'PRIVATE KEY',path.read_bytes())

    def test_restore_preserves_old_rows_locks_and_original_configuration_offline(self):
        receipt=self.backups.create('a'*32);target=Path(self.tmp.name)/'restored'
        report=self.backups.restore('a'*32,receipt['sha256'],target)
        self.assertTrue(report['verified']);self.assertFalse(report['services_restored'])
        self.assertEqual((target/'original-configuration/control.json').read_bytes(),self.control)
        self.assertFalse((target/'control.json').exists());self.assertFalse((target/'fleet.json').exists())
        self.assertTrue((target/'RESTORE_OFFLINE.json').is_file())
        with sqlite3.connect(target/'control.sqlite') as db:
            self.assertEqual(db.execute('select status from tasks where id=?',(self.task['id'],)).fetchone()[0],'needs_attention')
            self.assertEqual(db.execute('select count(*) from resource_locks').fetchone()[0],1)
        with self.assertRaises(ValueError):RPCService(target)

    def test_replay_reuses_same_archive_and_refuses_changed_digest(self):
        first=self.backups.create('a'*32);again=self.backups.create('a'*32)
        self.assertEqual(first,again)
        with self.assertRaises(ValueError):self.backups.restore('a'*32,'0'*64,Path(self.tmp.name)/'wrong')
        self.assertFalse((Path(self.tmp.name)/'wrong').exists())

    def test_existing_restore_destination_is_never_overwritten(self):
        receipt=self.backups.create('a'*32);target=Path(self.tmp.name)/'existing';target.mkdir();(target/'sentinel').write_text('keep')
        with self.assertRaises((ValueError,FileExistsError)):self.backups.restore('a'*32,receipt['sha256'],target)
        self.assertEqual((target/'sentinel').read_text(),'keep')

    def test_symlink_or_hardlinked_database_is_rejected_without_copy(self):
        source=self.root/'control.sqlite';original=self.root/'original.sqlite';source.rename(original);source.symlink_to(original)
        with self.assertRaises(ValueError):self.backups.create('a'*32)
        source.unlink();os.link(original,source)
        with self.assertRaises(ValueError):self.backups.create('a'*32)

    def test_symlink_configuration_and_output_directories_are_rejected(self):
        outside=Path(self.tmp.name)/'outside';outside.mkdir();p=self.root/'control.json';p.unlink();p.symlink_to(outside/'missing')
        with self.assertRaises(ValueError):self.backups.create('a'*32)
        p.unlink();(self.root/'backups').mkdir(exist_ok=True);(self.root/'backups').rmdir();(self.root/'backups').symlink_to(outside,target_is_directory=True)
        with self.assertRaises(ValueError):self.backups.create('a'*32)
        self.assertEqual(list(outside.iterdir()),[])

    def test_invalid_id_and_non_private_root_are_rejected(self):
        for value in ['../outside','a'*31,'A'*32,None]:
            with self.subTest(value=value),self.assertRaises(ValueError):self.backups.create(value)
        self.root.chmod(0o755)
        with self.assertRaises(ValueError):ManagementBackup(self.root)

    def test_wal_logical_database_limit_is_checked_before_copy_and_full_scan(self):
        connection=sqlite3.connect(self.root/'control.sqlite')
        try:
            connection.execute('PRAGMA journal_mode=WAL');connection.execute('PRAGMA wal_autocheckpoint=0')
            main_size=(self.root/'control.sqlite').stat().st_size
            connection.execute('CREATE TABLE bulk(value BLOB)');connection.execute('INSERT INTO bulk VALUES (?)',(b'x'*524288,));connection.commit()
            self.assertEqual((self.root/'control.sqlite').stat().st_size,main_size)
            with patch('controller.backups.MAX_DATABASE',main_size+65536),patch('controller.backups.table_summary',side_effect=AssertionError('越界副本进入全表扫描')):
                with self.assertRaises(ValueError):self.backups.create('a'*32)
            self.assertFalse((self.root/'backups'/('a'*32+'.sparkbackup')).exists())
        finally:connection.close()

    def test_replay_cannot_report_success_until_publication_directory_is_synced(self):
        directory=self.backups.directory()
        def broken(path):
            if path==directory:raise OSError('目录同步失败')
            return sync_directory(path)
        with patch('controller.backups.sync_directory',side_effect=broken):
            with self.assertRaises(OSError):self.backups.create('a'*32)
            self.assertTrue((directory/('a'*32+'.sparkbackup')).exists())
            original=self.backups.inspect('a'*32)
            with self.assertRaises(OSError):self.backups.create('a'*32)
        self.assertEqual(self.backups.create('a'*32),original)

    def test_restore_syncs_leaf_then_target_then_parent_before_success(self):
        paths=[]
        def traced(path):paths.append(path);return sync_directory(path)
        with patch('controller.backups.sync_directory',side_effect=traced):
            receipt=self.backups.create('a'*32)
            self.assertIn(self.root,paths)
            target=Path(self.tmp.name)/'synced'
            self.backups.restore('a'*32,receipt['sha256'],target)
        self.assertEqual(paths[-3:],[target/'original-configuration',target,target.parent])

    def test_relative_restore_path_is_rejected_before_creating_anything(self):
        receipt=self.backups.create('a'*32);previous=Path.cwd()
        try:
            os.chdir(self.tmp.name)
            with self.assertRaises(ValueError):self.backups.restore('a'*32,receipt['sha256'],Path('relative'))
            self.assertFalse(Path('relative').exists())
        finally:os.chdir(previous)
