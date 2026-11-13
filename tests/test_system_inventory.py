"""固定本机文件有界读取；不调用shell或输出原始系统文件。"""
from pathlib import Path
import json,os,tempfile,unittest
from unittest.mock import patch
from agents.system_inventory import collect
from core.system_versions import validate_inventory


class SystemInventoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='system-inventory-');self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name)
        self.put('etc/os-release','ID=ubuntu\nVERSION_ID="24.04"\nPRIVATE_TOKEN=never-return\n')
        self.put('etc/dgx-release','DGX_SWBUILD_VERSION="7.2.3"\nDGX_SERIAL_NUMBER="private-serial"\nDGX_OTA_VERSION="7.4.0"\nDGX_OTA_VERSION="7.5.0"\n')
        self.put('proc/sys/kernel/random/boot_id','11111111-1111-4111-8111-111111111111\n');self.put('proc/sys/kernel/osrelease','6.11.0-test\n')
        self.put('proc/driver/nvidia/version','NVRM version: NVIDIA UNIX Open Kernel Module for aarch64 580.95.05 Release Build\nGCC version: private-path\n')
        for name,value in [('bios_version','1.11.1'),('sys_vendor','NVIDIA'),('product_name','DGX Spark')]:self.put('sys/class/dmi/id/'+name,value+'\n')
    def put(self,name,text):
        p=self.root/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_text(text);return p
    def collect(self,**kwargs):return collect(root=self.root,architecture=lambda:'aarch64',wall=lambda:100,**kwargs)
    def test_only_allowed_values_are_returned_and_last_ota_is_separate(self):
        with patch('subprocess.run',side_effect=AssertionError('禁止命令')),patch('subprocess.Popen',side_effect=AssertionError('禁止命令')):value=self.collect()
        validate_inventory(value);self.assertTrue(value['complete']);self.assertEqual(value['values']['dgx_build_version'],'7.2.3');self.assertEqual(value['values']['dgx_ota_version'],'7.5.0');self.assertEqual(value['values']['nvidia_driver'],'580.95.05')
        for private in ['never-return','private-serial','private-path','DGX_SERIAL_NUMBER']:self.assertNotIn(private,json.dumps(value))
    def test_os_release_symlink_is_supported_without_executing_assignments(self):
        p=self.root/'etc/os-release';p.unlink();target=self.put('usr/lib/os-release','ID=ubuntu\nVERSION_ID="$(touch NEVER)"\n');p.symlink_to(target)
        value=self.collect();self.assertEqual(value['values']['os_version_id'],'$(touch NEVER)');self.assertFalse((self.root/'NEVER').exists())
    def test_missing_versions_are_unknown_and_not_zero(self):
        (self.root/'proc/driver/nvidia/version').unlink();(self.root/'etc/dgx-release').unlink();value=self.collect();validate_inventory(value);self.assertFalse(value['complete']);self.assertIsNone(value['values']['nvidia_driver']);self.assertIsNone(value['values']['dgx_ota_version']);self.assertEqual(value['issues']['nvidia_driver'],'unavailable')
    def test_oversize_files_and_control_characters_do_not_leak(self):
        self.put('etc/os-release','ID=ubuntu\nVERSION_ID='+('a'*17000));self.put('sys/class/dmi/id/sys_vendor','private\x00secret');value=self.collect();validate_inventory(value);self.assertIsNone(value['values']['os_id']);self.assertIsNone(value['values']['system_vendor']);self.assertNotIn('secret',str(value))
    def test_fifo_and_directory_are_not_read_as_version_files(self):
        p=self.root/'etc/dgx-release';p.unlink();os.mkfifo(p);p=self.root/'sys/class/dmi/id/bios_version';p.unlink();p.mkdir();value=self.collect();validate_inventory(value);self.assertIsNone(value['values']['dgx_build_version']);self.assertIsNone(value['values']['bios_version'])
    def test_boot_change_keeps_no_confirmed_boot_identity(self):
        from agents import system_inventory
        original=system_inventory.read_text;calls=[]
        def read(path):
            text=original(path)
            if str(path).endswith('/boot_id'):
                calls.append(path)
                if len(calls)==2:return '22222222-2222-4222-8222-222222222222'
            return text
        with patch.object(system_inventory,'read_text',side_effect=read):value=self.collect()
        validate_inventory(value);self.assertFalse(value['boot_consistent']);self.assertIsNone(value['values']['boot_id']);self.assertEqual(value['issues']['boot_id'],'boot_changed')
    def test_unavailable_boot_and_bad_wall_time_are_explicit(self):
        self.put('proc/sys/kernel/random/boot_id','bad-boot');value=self.collect();validate_inventory(value);self.assertIsNone(value['boot_consistent']);self.assertIsNone(value['values']['boot_id'])
        with self.assertRaises(ValueError):collect(root=self.root,architecture=lambda:'aarch64',wall=iter([100,99]).__next__)
    def test_malformed_selected_assignment_does_not_fall_back_to_earlier_ota(self):
        self.put('etc/dgx-release','DGX_SWBUILD_VERSION=7.2\nDGX_OTA_VERSION=7.4\nDGX_OTA_VERSION="unterminated\n');value=self.collect();self.assertEqual(value['values']['dgx_build_version'],'7.2');self.assertIsNone(value['values']['dgx_ota_version'])
