"""下载GUI的本机SSH入口不能开放其他设备操作或任意命令。"""
import json
import unittest
from acceptance_bridge import control_command
from download_gui_bridge import checked_request


class DownloadGUIBridgeTests(unittest.TestCase):
    def raw(self,method,params):return json.dumps(dict(version=1,id='gui',method=method,params=params)).encode()
    def test_download_reads_and_controls_use_only_fixed_entry(self):
        for method,params in [('downloads.catalog',dict(node_id='worker')),('downloads.preview',dict(node_id='worker',root_id='weights',manifest={})),('downloads.resume.preview',dict(task_id='a'*32)),('tasks.submit',dict(key='one',action='download_model',payload={})),('tasks.withdraw',dict(key='two',action='resume_download',payload={})),('tasks.cancel',dict(task_id='a'*32))]:
            with self.subTest(method=method):self.assertEqual(checked_request(control_command,self.raw(method,params))['method'],method)
    def test_non_download_writes_and_arbitrary_commands_are_rejected(self):
        for action in ('inspect','apply_mode','verify_recipe_model','cleanup_backup','create_backup'):
            with self.subTest(action=action),self.assertRaises(ValueError):checked_request(control_command,self.raw('tasks.submit',dict(key='x',action=action,payload={})))
        for command in ('sh','python3 -c anything',''):
            with self.subTest(command=command),self.assertRaises(ValueError):checked_request(command,self.raw('downloads.catalog',dict(node_id='worker')))
        with self.assertRaises(ValueError):checked_request(control_command,b'x'*(1024*1024+1))
