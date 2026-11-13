"""电源root授权只读握手，不建意图、不查询或操作systemd。"""
import copy
import hashlib
import tempfile
import unittest
from pathlib import Path
from agents import power_worker


class PowerDescribeTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name)/'unused-state'
        self.policy=dict(version=1,node_id='worker',generation='window-1',allowed_uid=501,enabled=True,actions=['reboot','poweroff'],expires_at=1300)
        self.now=1000.;self.boot='11111111-1111-4111-8111-111111111111'
        self.queue=power_worker.PowerQueue(self.root,lambda:copy.deepcopy(self.policy),runner=lambda *_a,**_k:(_ for _ in ()).throw(AssertionError('握手不得调用系统命令')),boot_id=lambda:self.boot,wall_clock=lambda:self.now)
        self.params=dict(node_id='worker',generation='window-1')
    def describe(self,params=None,uid=501):return self.queue.describe(self.params if params is None else params,caller_uid=uid)
    def test_ready_handshake_binds_identity_window_boot_and_exact_helper_source(self):
        value=self.describe();self.assertTrue(value['enabled']);self.assertEqual(value['actions'],['reboot','poweroff'])
        self.assertEqual(value['node_id'],'worker');self.assertEqual(value['generation'],'window-1');self.assertEqual(value['allowed_uid'],501)
        self.assertEqual(value['boot_id'],self.boot);self.assertEqual(value['sampled_at'],1000.);self.assertEqual(value['expires_at'],1300)
        self.assertEqual(value['helper_sha256'],hashlib.sha256(Path(power_worker.__file__).read_bytes()).hexdigest());self.assertEqual(value['protocol_version'],1)
        self.assertEqual(value['reason'],'ready');self.assertFalse(self.root.exists())
    def test_closed_generation_mismatch_and_short_window_are_explicitly_unavailable(self):
        self.policy['enabled']=False;value=self.describe();self.assertFalse(value['enabled']);self.assertEqual(value['reason'],'closed');self.assertEqual(value['actions'],[])
        self.policy['enabled']=True;value=self.describe(dict(self.params,generation='other'));self.assertFalse(value['enabled']);self.assertEqual(value['reason'],'generation_mismatch')
        self.policy['expires_at']=1089;value=self.describe();self.assertFalse(value['enabled']);self.assertEqual(value['reason'],'window_too_short');self.assertFalse(self.root.exists())
    def test_uid_scope_extra_fields_and_types_do_not_get_authorization(self):
        for params,uid in [(self.params,502),(self.params,True),(dict(self.params,node_id='head'),501),(dict(self.params,path='/'),501),({},501),(dict(self.params,generation=[]),501)]:
            with self.subTest(params=params,uid=uid),self.assertRaises(ValueError):self.describe(params,uid)
        self.assertFalse(self.root.exists())
    def test_bad_clock_boot_or_policy_cannot_be_ready(self):
        self.now=float('nan')
        with self.assertRaises(ValueError):self.describe()
        self.now=1000.;self.boot='invalid'
        with self.assertRaises(ValueError):self.describe()
        self.boot='11111111-1111-4111-8111-111111111111';self.policy['enabled']='yes'
        with self.assertRaises(ValueError):self.describe()
        self.assertFalse(self.root.exists())
