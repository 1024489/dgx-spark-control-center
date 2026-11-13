"""配置GUI隔离通道拒绝设备动作，丢回执必须绑定本次成功任务。"""
import json
import os
from pathlib import Path
import tempfile
import unittest

from acceptance_bridge import control_command
from configuration_gui_bridge import checked_request, suppress


class ConfigurationGUIBridgeTests(unittest.TestCase):
    def raw(self, method, params=None):
        return json.dumps(dict(version=1,id='configuration-gui',method=method,params=params or {})).encode()

    def test_only_fixed_configuration_reads_and_actions_are_allowed(self):
        for method in ['registry.get','catalog.get','modes.list','modes.get','modes.preflight','tasks.find','tasks.result']:
            self.assertEqual(checked_request(control_command,self.raw(method))['method'],method)
        for action in ['mode_save','mode_clone','mode_archive','registry_save']:
            for method in ['tasks.submit','tasks.withdraw']:
                self.assertEqual(checked_request(control_command,self.raw(method,dict(key='original',action=action,payload={})))['params']['action'],action)

    def test_device_writes_commands_and_malformed_actions_are_rejected(self):
        for action in ['apply_mode','verify_recipe_model','verify_recipe_runtime','download_model','inspect','create_backup',[],None]:
            with self.subTest(action=action),self.assertRaises(ValueError):
                checked_request(control_command,self.raw('tasks.submit',dict(key='one',action=action,payload={})))
        for command in ['sh',control_command+'; id',control_command+' ']:
            with self.assertRaises(ValueError):checked_request(command,self.raw('modes.list'))
        with self.assertRaises(ValueError):checked_request(control_command,self.raw('tasks.cancel',dict(task_id='a'*32)))
        with self.assertRaises(ValueError):checked_request(control_command,b'x'*(1024*1024+1))

    def test_only_original_succeeded_mode_save_consumes_one_marker(self):
        request=checked_request(control_command,self.raw('tasks.submit',dict(key='original',action='mode_save',payload={'document':{}})))
        task=dict(id='a'*32,actor='uid:'+str(os.geteuid()),idem_key='original',action='mode_save',payload={'document':{}},status='succeeded')
        response=dict(version=1,id=request['id'],ok=True,result=task)
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);marker=root/'suppress-next-mode-save';marker.touch()
            for key,value in [('actor','uid:other'),('idem_key','other'),('payload',{}),('status','failed'),('id','invalid')]:
                bad=dict(response,result=dict(task,**{key:value}))
                self.assertFalse(suppress(root,request,bad));self.assertTrue(marker.exists())
            self.assertFalse(suppress(root,request,dict(response,id='another')))
            self.assertTrue(suppress(root,request,response));self.assertFalse(marker.exists())
            self.assertFalse(suppress(root,request,response))
