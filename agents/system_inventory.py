"""固定本机版本文件投影；不执行包管理器、shell、固件或电源命令。"""
import os
from pathlib import Path
import re
import shlex
import stat
import time

from core.system_versions import FIELDS, SOURCES, LIMITATIONS, boot_id, version_text, validate_inventory


def read_text(path):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise ValueError('版本来源不是普通文件')
        data = os.read(fd, 16385)
        after = os.fstat(fd)
        if len(data) > 16384 or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise ValueError('版本来源超限或读取期间变化')
        return data.decode('utf-8').strip()
    finally:
        os.close(fd)


def assignments(text, names):
    result = {}
    for line in text.splitlines():
        key, separator, value = line.partition('=')
        if not separator or key not in names:
            continue
        try:
            parts = shlex.split(value, comments=False, posix=True)
            result[key] = parts[0] if len(parts) == 1 and version_text(parts[0]) else None
        except ValueError:
            result[key] = None
    return result


def collect(*, root=Path('/'), architecture=None, wall=time.time):
    root = Path(root); started = wall(); values = {key: None for key in FIELDS}; issues = {key: 'unavailable' for key in FIELDS}
    def record(key, value):
        if version_text(value) and (key != 'boot_id' or boot_id(value)):
            values[key] = value; issues.pop(key, None)
        else:
            values[key] = None; issues[key] = 'invalid'
    def read(path):
        try:
            return read_text(root / path)
        except (OSError, ValueError, UnicodeError):
            return None
    first_boot = read('proc/sys/kernel/random/boot_id')
    for path, mapping in [('etc/os-release', {'ID': 'os_id', 'VERSION_ID': 'os_version_id'}),
                          ('etc/dgx-release', {'DGX_SWBUILD_VERSION': 'dgx_build_version', 'DGX_OTA_VERSION': 'dgx_ota_version'})]:
        content = read(path)
        if content is not None:
            for key, value in assignments(content, mapping).items():
                record(mapping[key], value)
    for key, path in [('kernel_release', 'proc/sys/kernel/osrelease'), ('bios_version', 'sys/class/dmi/id/bios_version'),
                      ('system_vendor', 'sys/class/dmi/id/sys_vendor'), ('product_name', 'sys/class/dmi/id/product_name')]:
        content = read(path)
        if content is not None:
            record(key, content)
    try:
        record('architecture', (architecture or (lambda: os.uname().machine))())
    except OSError:
        pass
    driver = read('proc/driver/nvidia/version')
    if driver is not None:
        match = re.search(r'^NVRM version:.*?\s([0-9]{3,4}\.[0-9]+(?:\.[0-9]+)?)\b', driver, re.MULTILINE)
        record('nvidia_driver', match.group(1) if match else None)
    second_boot = read('proc/sys/kernel/random/boot_id'); consistent = None
    if boot_id(first_boot) and boot_id(second_boot):
        consistent = first_boot == second_boot
        if consistent:
            record('boot_id', first_boot)
        else:
            issues['boot_id'] = 'boot_changed'
    elif first_boot is not None or second_boot is not None:
        issues['boot_id'] = 'invalid'
    value = dict(schema_version=1, scope='system_version_metadata', sampled_at=started, completed_at=wall(),
                 boot_consistent=consistent, values=values, issues=issues, sources=dict(SOURCES),
                 limitations=list(LIMITATIONS), complete=not issues and consistent is True)
    return validate_inventory(value)
