"""系统版本快照的严格格式、来源绑定和未知差异合约。"""
import copy
import unittest
from core.system_versions import FIELDS, SOURCES, LIMITATIONS, validate_inventory, make_snapshot, validate_snapshot, compare_snapshots, snapshot_digest


def inventory(at=100):
    values={field:'known-'+field for field in FIELDS};values['boot_id']='11111111-1111-4111-8111-111111111111'
    return dict(schema_version=1,scope='system_version_metadata',sampled_at=at,completed_at=at+1,boot_consistent=True,values=values,issues={},sources=dict(SOURCES),limitations=list(LIMITATIONS),complete=True)


class SystemVersionTests(unittest.TestCase):
    def snapshot(self,at=100):return make_snapshot('head',1,'a'*64,inventory(at),at+2)
    def test_complete_snapshot_roundtrip_has_bound_source_and_digest(self):
        value=self.snapshot();self.assertEqual(validate_snapshot(value),value);self.assertEqual(value['node_id'],'head');self.assertEqual(len(value['sha256']),64)
    def test_native_json_integer_spelling_preserves_equivalent_time_and_digest(self):
        original=make_snapshot('head',1,'a'*64,inventory(100.0),102.0)
        returned=copy.deepcopy(original)
        returned['received_at']=102;returned['inventory']['sampled_at']=100;returned['inventory']['completed_at']=101
        self.assertEqual(validate_snapshot(returned),original)
        self.assertEqual(original['schema_version'],2)
    def test_timestamp_hash_does_not_round_away_submicrosecond_difference(self):
        before=make_snapshot('head',1,'a'*64,inventory(100.0000001),102)
        after=make_snapshot('head',1,'a'*64,inventory(100.0000002),102)
        self.assertNotEqual(before['sha256'],after['sha256'])
    def test_out_of_calendar_integer_times_cannot_alias_after_binary64_conversion(self):
        huge=2**53
        forged=self.snapshot();forged['received_at']=huge+2;forged['inventory'].update(sampled_at=huge,completed_at=huge+1)
        body={k:v for k,v in forged.items() if k!='sha256'};forged['sha256']=snapshot_digest(body)
        forged['inventory']['sampled_at']=huge+1
        with self.assertRaises(ValueError):validate_snapshot(forged)
        for stamp in [2**53,2**53+1,10**1000]:
            with self.subTest(stamp=stamp),self.assertRaises(ValueError):make_snapshot('head',1,'a'*64,inventory(stamp),stamp+2)
        validate_snapshot(make_snapshot('head',1,'a'*64,inventory(253402300797),253402300799))
    def test_unknown_is_not_equal_even_when_both_values_missing(self):
        a=inventory();a['values']['bios_version']=None;a['issues']['bios_version']='unavailable';a['complete']=False;validate_inventory(a)
        b=copy.deepcopy(a);b.update(sampled_at=110,completed_at=111)
        result=compare_snapshots(make_snapshot('head',1,'a'*64,a,102),make_snapshot('head',1,'a'*64,b,112))
        self.assertEqual(result['fields']['bios_version']['status'],'unknown');self.assertFalse(result['complete']);self.assertFalse(result['all_known_equal'])
    def test_boot_change_is_observation_not_power_or_business_success(self):
        before=self.snapshot();after=inventory(110);after['values']['boot_id']='22222222-2222-4222-8222-222222222222';after['values']['kernel_release']='next-kernel'
        result=compare_snapshots(before,make_snapshot('head',2,'a'*64,after,112))
        self.assertEqual(result['fields']['boot_id']['status'],'changed');self.assertTrue(result['boot_changed']);self.assertTrue(result['registry_changed']);self.assertFalse(result['power_confirmed']);self.assertFalse(result['business_verified'])
    def test_equal_versions_do_not_confirm_update_or_health(self):
        result=compare_snapshots(self.snapshot(),self.snapshot(110));self.assertTrue(result['all_known_equal']);self.assertFalse(result['boot_changed']);self.assertFalse(result['power_confirmed'])
    def test_cross_node_connection_or_time_order_is_rejected(self):
        original=self.snapshot();later=inventory(110)
        for node,pin,at in [('worker','a'*64,112),('head','b'*64,112),('head','a'*64,102)]:
            after=make_snapshot(node,1,pin,later if at>102 else inventory(),at)
            with self.subTest(node=node,pin=pin,at=at),self.assertRaises(ValueError):compare_snapshots(original,after)
    def test_snapshot_tampering_or_extra_private_field_is_rejected(self):
        for change in ['node_id','sha256','extra','values']:
            data=self.snapshot()
            if change=='extra':data['secret']='private'
            elif change=='values':data['inventory']['values']['kernel_release']='replaced'
            else:data[change]='b'*64
            with self.subTest(change=change),self.assertRaises(ValueError):validate_snapshot(data)
    def test_unknown_fields_types_sources_and_clock_are_not_accepted(self):
        cases=[('schema_version',True),('complete',1),('scope','all_system_files'),('sampled_at',float('nan')),('completed_at',99),('boot_consistent',False),('sources',{}),('limitations',[]),('extra','sensitive')]
        for field,value in cases:
            data=inventory();data[field]=value
            with self.subTest(field=field),self.assertRaises(ValueError):validate_inventory(data)
        for changed in [{},dict(inventory()['values'],serial='never'),dict(inventory()['values'],boot_id='not-boot'),dict(inventory()['values'],os_id='bad\nline')]:
            data=inventory();data['values']=changed
            with self.assertRaises(ValueError):validate_inventory(data)
    def test_partial_unknown_and_boot_evidence_must_be_consistent(self):
        original=inventory()
        for change in [{'issues':{'os_id':'unavailable'}},{'values':dict(original['values'],os_id=None)},{'complete':False},{'boot_consistent':None}]:
            data=dict(original,**change)
            with self.subTest(change=change),self.assertRaises(ValueError):validate_inventory(data)
        data=inventory();data['values']['boot_id']=None;data.update(issues={'boot_id':'boot_changed'},complete=False,boot_consistent=False);validate_inventory(data)
        with self.assertRaises(ValueError):compare_snapshots(make_snapshot('head',1,'a'*64,data,102),self.snapshot(110))
    def test_source_age_and_metadata_are_bounded(self):
        for node,revision,pin,received in [('',1,'a'*64,102),('head',True,'a'*64,102),('head',1,'x',102),('head',1,'a'*64,200),('head',1,'a'*64,90),('head',1,'a'*64,float('inf'))]:
            with self.subTest(node=node,revision=revision,received=received),self.assertRaises(ValueError):make_snapshot(node,revision,pin,inventory(),received)
