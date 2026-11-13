"""一致性管理备份与只允许离线核验的恢复目录。"""
import hashlib
import io
import json
import os
import sqlite3
import tempfile
import subprocess
import sys
import unittest
import zipfile
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from controller.backups import ManagementBackup
from controller.backups import sync_directory
from controller.backups import table_summary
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

    def test_live_wal_write_during_copy_keeps_one_consistent_snapshot(self):
        connect=sqlite3.connect;anchor=connect(self.root/'control.sqlite')
        anchor.execute('PRAGMA journal_mode=WAL');anchor.execute('PRAGMA wal_autocheckpoint=0')
        owner=self
        class ConcurrentSource:
            def __init__(self,connection):self.connection=connection
            def __getattr__(self,name):return getattr(self.connection,name)
            def backup(self,destination,**options):
                owner.service.tasks.submit('uid:501','concurrent-new','inspect',{})
                return self.connection.backup(destination,**options)
        def wrapped(path,*args,**kwargs):
            connection=connect(path,*args,**kwargs)
            return ConcurrentSource(connection) if str(path).split('?')[0]==(self.root/'control.sqlite').as_uri() else connection
        try:
            with patch('controller.backups.sqlite3.connect',side_effect=wrapped):receipt=self.backups.create('a'*32)
            self.assertEqual(receipt['manifest']['tables']['tasks']['rows'],1)
            self.assertEqual(len(self.service.tasks.list()),2)
            report=self.backups.restore('a'*32,receipt['sha256'],Path(self.tmp.name)/'concurrent-restore')
            self.assertEqual(report['tables']['tasks']['rows'],1)
        finally:anchor.close()

    def test_unknown_archive_member_and_corrupt_contents_reject_before_restore(self):
        receipt=self.backups.create('a'*32);path=self.root/'backups'/('a'*32+'.sparkbackup')
        original=path.read_bytes()
        for extra,corrupt in [(True,False),(False,True)]:
            output=io.BytesIO()
            with zipfile.ZipFile(io.BytesIO(original)) as source,zipfile.ZipFile(output,'w',compression=zipfile.ZIP_STORED) as target:
                for name in source.namelist():target.writestr(name,b'wrong' if corrupt and name=='control.sqlite' else source.read(name))
                if extra:target.writestr('../escaped',b'not allowed')
            path.write_bytes(output.getvalue());digest=hashlib.sha256(path.read_bytes()).hexdigest();destination=Path(self.tmp.name)/'must-not-create'
            with self.assertRaises(ValueError):self.backups.restore('a'*32,digest,destination)
            self.assertFalse(destination.exists());self.assertFalse((Path(self.tmp.name)/'escaped').exists())

    def test_configuration_leaf_sync_failure_does_not_report_verified(self):
        receipt=self.backups.create('a'*32);target=Path(self.tmp.name)/'restore-failed'
        def broken(path):
            if path==target/'original-configuration':raise OSError('配置目录未同步')
            return sync_directory(path)
        with patch('controller.backups.sync_directory',side_effect=broken):
            with self.assertRaises(OSError):self.backups.restore('a'*32,receipt['sha256'],target)
        with self.assertRaises(ValueError):RPCService(target)

    def test_backup_distinguishes_backup_tool_version_from_source_component(self):
        source={'version':'0.17.0','digest':'b'*64}
        engine=ManagementBackup(self.root,source_component=source);source['version']='9.9.9'
        receipt=engine.create('a'*32)
        self.assertEqual(receipt['manifest']['backup_component_version'],'0.23.0')
        self.assertEqual(receipt['manifest']['source_component'],{'version':'0.17.0','digest':'b'*64})
        unknown=self.backups.create('b'*32)
        self.assertIsNone(unknown['manifest']['source_component'])

    def test_process_exit_immediately_after_publication_can_replay_same_backup(self):
        program='''
import os,sys
from pathlib import Path
from unittest.mock import patch
from controller.backups import ManagementBackup
link,rename=os.link,os.rename
def publish_link(*args,**kwargs):
 link(*args,**kwargs);os._exit(42)
def publish_rename(*args,**kwargs):
 rename(*args,**kwargs);os._exit(42)
with patch('controller.backups.os.link',publish_link),patch('controller.backups.os.rename',publish_rename):
 ManagementBackup(Path(sys.argv[1])).create('a'*32)
'''
        result=subprocess.run([sys.executable,'-c',program,str(self.root)],capture_output=True,text=True,timeout=10)
        self.assertEqual(result.returncode,42,result.stderr)
        package=self.root/'backups'/('a'*32+'.sparkbackup');digest=hashlib.sha256(package.read_bytes()).hexdigest()
        replay=self.backups.create('a'*32)
        self.assertEqual(replay['sha256'],digest);self.assertEqual(package.stat().st_nlink,1)

    def test_concurrent_publishers_return_one_original_archive(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            receipts=list(pool.map(lambda _:ManagementBackup(self.root).create('a'*32),range(8)))
        self.assertTrue(all(r==receipts[0] for r in receipts))
        self.assertEqual(len(list((self.root/'backups').glob('*.sparkbackup'))),1)

    def test_publication_lock_symlink_never_touches_external_file(self):
        directory=self.backups.directory();sentinel=Path(self.tmp.name)/'sentinel';sentinel.write_text('unchanged')
        (directory/'.publication.lock').symlink_to(sentinel)
        with self.assertRaises((OSError,ValueError)):self.backups.create('a'*32)
        self.assertEqual(sentinel.read_text(),'unchanged');self.assertFalse((directory/('a'*32+'.sparkbackup')).exists())

    def test_reverify_existing_files_cannot_succeed_without_file_sync(self):
        receipt=self.backups.create('a'*32);target=Path(self.tmp.name)/'resumed'
        self.backups.restore('a'*32,receipt['sha256'],target)
        with patch('controller.backups.sync_file',side_effect=OSError('恢复文件未同步')):
            with self.assertRaises(OSError):self.backups.verify_restore('a'*32,receipt['sha256'],target)
        self.assertTrue(self.backups.verify_restore('a'*32,receipt['sha256'],target)['verified'])

    def test_configuration_changed_during_database_scan_cannot_verify(self):
        receipt=self.backups.create('a'*32);target=Path(self.tmp.name)/'changed-during-scan'
        self.backups.restore('a'*32,receipt['sha256'],target)
        def changed(db):
            result=table_summary(db)
            (target/'original-configuration/control.json').write_bytes(b'{"enabled":false,"changed":true}')
            return result
        with patch('controller.backups.table_summary',side_effect=changed):
            with self.assertRaises(ValueError):self.backups.verify_restore('a'*32,receipt['sha256'],target)

    def test_unknown_member_added_during_scan_cannot_verify(self):
        receipt=self.backups.create('a'*32)
        for index,relative in enumerate(['control.json','original-configuration/extra.json']):
            target=Path(self.tmp.name)/('extra-'+str(index));self.backups.restore('a'*32,receipt['sha256'],target)
            def added(db):
                result=table_summary(db);(target/relative).write_bytes(b'{}');return result
            with patch('controller.backups.table_summary',side_effect=added):
                with self.assertRaises(ValueError):self.backups.verify_restore('a'*32,receipt['sha256'],target)
