"""只读系统版本快照及差异；不据此授权维护或确认业务健康。"""
import hashlib
import json
import math
import re
import struct

SOURCES = {
    'os_id': '/etc/os-release:ID', 'os_version_id': '/etc/os-release:VERSION_ID',
    'dgx_build_version': '/etc/dgx-release:DGX_SWBUILD_VERSION',
    'dgx_ota_version': '/etc/dgx-release:last_DGX_OTA_VERSION',
    'kernel_release': '/proc/sys/kernel/osrelease', 'architecture': 'uname.machine',
    'boot_id': '/proc/sys/kernel/random/boot_id', 'nvidia_driver': '/proc/driver/nvidia/version:NVRM',
    'bios_version': '/sys/class/dmi/id/bios_version', 'system_vendor': '/sys/class/dmi/id/sys_vendor',
    'product_name': '/sys/class/dmi/id/product_name',
}
FIELDS = tuple(SOURCES)
LIMITATIONS = ('point_in_time_version_metadata', 'firmware_is_reported_bios_version',
               'not_update_availability', 'not_business_health', 'not_power_confirmation')


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def snapshot_digest(value):
    # 时间按IEEE754 binary64大端编码，避免JSON的100与100.0差异；不量化原始精度。
    payload = json.loads(canonical(value))
    def bits(number):
        return struct.pack('>d', 0.0 if number == 0 else float(number)).hex()
    payload['received_at'] = bits(payload['received_at'])
    for key in ('sampled_at', 'completed_at'):
        payload['inventory'][key] = bits(payload['inventory'][key])
    return hashlib.sha256(canonical(payload).encode()).hexdigest()


def finite(value):
    return type(value) in (int, float) and 0 <= value <= 253402300799 and math.isfinite(value)


def version_text(value):
    return isinstance(value, str) and 0 < len(value) <= 200 and not any(ord(c) < 32 or ord(c) == 127 for c in value)


def boot_id(value):
    return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', value) is not None


def validate_inventory(value):
    keys = {'schema_version', 'scope', 'sampled_at', 'completed_at', 'boot_consistent', 'values', 'issues', 'sources', 'limitations', 'complete'}
    if not isinstance(value, dict) or set(value) != keys or type(value['schema_version']) is not int or value['schema_version'] != 1 or value['scope'] != 'system_version_metadata':
        raise ValueError('系统版本快照格式或范围无效')
    if not finite(value['sampled_at']) or not finite(value['completed_at']) or not 0 <= value['completed_at'] - value['sampled_at'] <= 15:
        raise ValueError('系统版本采集时间无效或跨度过长')
    values, issues = value['values'], value['issues']
    if not isinstance(values, dict) or set(values) != set(FIELDS) or not isinstance(issues, dict) or set(issues) != {key for key, item in values.items() if item is None}:
        raise ValueError('系统版本字段或未知原因不完整')
    for key, item in values.items():
        if item is not None and (not version_text(item) or key == 'boot_id' and not boot_id(item)):
            raise ValueError('系统版本值无效')
    if any(reason not in ('unavailable', 'invalid', 'boot_changed') or reason == 'boot_changed' and key != 'boot_id' for key, reason in issues.items()):
        raise ValueError('系统版本未知原因无效')
    expected_boot = True if values['boot_id'] is not None else False if issues.get('boot_id') == 'boot_changed' else None
    if value['boot_consistent'] is not expected_boot or type(value['complete']) is not bool or value['complete'] != (not issues and expected_boot is True):
        raise ValueError('系统快照完整性或启动身份状态不符')
    if value['sources'] != SOURCES or value['limitations'] != list(LIMITATIONS):
        raise ValueError('系统快照来源或证据边界无效')
    return value


def make_snapshot(node_id, registry_revision, transport_pin, inventory, received_at):
    if not isinstance(node_id, str) or re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', node_id) is None or type(registry_revision) is not int or not 1 <= registry_revision <= 2**31 - 1:
        raise ValueError('系统快照节点或目录修订无效')
    if not isinstance(transport_pin, str) or re.fullmatch(r'[0-9a-f]{64}', transport_pin) is None:
        raise ValueError('系统快照连接身份无效')
    validate_inventory(inventory)
    if not finite(received_at) or not -5 <= received_at - inventory['completed_at'] <= 30:
        raise ValueError('系统快照来源时间过期或时钟不符')
    value = dict(schema_version=2, node_id=node_id, registry_revision=registry_revision, transport_pin=transport_pin,
                 received_at=received_at, inventory=json.loads(canonical(inventory)))
    return dict(value, sha256=snapshot_digest(value))


def validate_snapshot(value):
    if not isinstance(value, dict) or set(value) != {'schema_version', 'node_id', 'registry_revision', 'transport_pin', 'received_at', 'inventory', 'sha256'} or type(value['schema_version']) is not int or value['schema_version'] != 2:
        raise ValueError('保存的系统快照字段无效')
    expected = make_snapshot(value['node_id'], value['registry_revision'], value['transport_pin'], value['inventory'], value['received_at'])
    if expected != value:
        raise ValueError('保存的系统快照摘要不符；摘要不代表数字签名')
    return value


def compare_snapshots(before, after):
    validate_snapshot(before); validate_snapshot(after)
    if before['node_id'] != after['node_id'] or before['transport_pin'] != after['transport_pin'] or before['received_at'] >= after['received_at'] or before['inventory']['completed_at'] > after['inventory']['sampled_at']:
        raise ValueError('比较必须来自同一节点与连接，且后快照时间晚于前快照')
    if any(snapshot['inventory']['boot_consistent'] is not True for snapshot in (before, after)):
        raise ValueError('采集中启动身份未知或已变化，不能确认比较范围')
    fields = {}
    for key in FIELDS:
        old, new = before['inventory']['values'][key], after['inventory']['values'][key]
        status = 'unknown' if old is None or new is None else 'unchanged' if old == new else 'changed'
        fields[key] = dict(before=old, after=new, status=status)
    complete = all(field['status'] != 'unknown' for field in fields.values())
    return dict(schema_version=1, node_id=before['node_id'], before_sha256=before['sha256'], after_sha256=after['sha256'],
                registry_changed=before['registry_revision'] != after['registry_revision'], fields=fields, complete=complete,
                all_known_equal=complete and all(field['status'] == 'unchanged' for field in fields.values()),
                boot_changed=fields['boot_id']['status'] == 'changed', power_confirmed=False, business_verified=False)
