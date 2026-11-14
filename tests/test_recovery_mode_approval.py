"""恢复审批针对具体修订与内容，保存模式本身不代表获批。"""
import copy
import unittest
from core.modes import recovery_mode_fingerprint, require_recovery_mode_approval


def mode(index=1):
    return dict(id='mode-'+str(index),revision=1,catalog_revision=4,name='新增模式 '+str(index),description='',scope=['head','worker'],desired={'chat':'running'})


def approval(value):
    return dict(approval_id='approval-1',purpose='maintenance_recovery',mode_id=value['id'],revision=value['revision'],mode_sha256=recovery_mode_fingerprint(value),catalog_revision=value['catalog_revision'],approved_by='uid:501',status='approved')


class RecoveryModeApprovalTests(unittest.TestCase):
    def check(self,value,evidence,**kwargs):
        return require_recovery_mode_approval(value,latest_revision=kwargs.get('latest_revision',value['revision']),archived=kwargs.get('archived',False),catalog_revision=kwargs.get('catalog_revision',4),approval=evidence)
    def test_arbitrary_modes_require_individual_matching_approval(self):
        for index in range(1,6):
            value=mode(index)
            with self.assertRaises(ValueError):self.check(value,None)
            self.assertEqual(self.check(value,approval(value)),recovery_mode_fingerprint(value))
        with self.assertRaises(ValueError):self.check(mode(2),approval(mode(1)))
    def test_revocation_archive_new_revision_or_changed_catalog_fail_closed(self):
        value=mode();evidence=approval(value)
        for change in (dict(status='revoked'),dict(purpose='apply_mode')):
            with self.assertRaises(ValueError):self.check(value,dict(evidence,**change))
        for params in (dict(archived=True),dict(latest_revision=2),dict(catalog_revision=5)):
            with self.assertRaises(ValueError):self.check(value,evidence,**params)
    def test_content_change_or_forged_identity_is_rejected(self):
        value=mode();evidence=approval(value);modified=copy.deepcopy(value);modified['desired']['chat']='stopped'
        with self.assertRaises(ValueError):self.check(modified,evidence)
        for patch in (dict(approved_by=''),dict(revision=True),dict(approval_id=''),dict(mode_sha256='x'*64)):
            with self.assertRaises(ValueError):self.check(value,dict(evidence,**patch))

if __name__=='__main__':unittest.main()
