"""安装本应用自有用户服务；不操作模型、容器、网络或系统权限。"""
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath

MARKER = '# Spark 管理中心自有服务'


def validate_bundle(bundle):
    if not isinstance(bundle, dict) or set(bundle) != {'version', 'digest', 'files'}:
        raise ValueError('组件包字段无效')
    if not isinstance(bundle['version'], str) or not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', bundle['version']):
        raise ValueError('组件版本无效')
    files = bundle['files']
    if not isinstance(files, dict) or not {'controller/daemon.py', 'controller/client.py', 'core/database.py', 'agents/readonly_probe.py'} <= set(files):
        raise ValueError('组件包缺少必要文件')
    for name, content in files.items():
        path = PurePosixPath(name)
        if len(path.parts) != 2 or path.parts[0] not in ('controller', 'core', 'agents') or not re.fullmatch(r'[a-z_]+\.py', path.name):
            raise ValueError('组件路径超出安装范围')
        if not isinstance(content, str) or len(content.encode()) > 200000:
            raise ValueError('组件内容无效或超限')
    encoded = json.dumps(files, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
    if hashlib.sha256(encoded).hexdigest() != bundle['digest']:
        raise ValueError('组件包完整性校验失败')
    return encoded


def write_private(path, content):
    if path.is_symlink():
        raise ValueError('拒绝覆盖符号链接文件')
    with open(path, 'w', opener=lambda p, flags: os.open(p, flags, 0o600)) as stream:
        stream.write(content)
    path.chmod(0o600)


def install_bundle(bundle, home, run=subprocess.run):
    validate_bundle(bundle)
    home = Path(home)
    base = home / '.local/share/sparkmanager'
    unit = home / '.config/systemd/user/spark-manager.service'
    if base.is_symlink() or unit.is_symlink():
        raise ValueError('组件安装目录或服务文件不能为符号链接')
    if unit.exists():
        if not unit.read_text().startswith(MARKER + '\n'):
            raise ValueError('已有服务不是本应用自有服务，拒绝覆盖')
        status = run(['systemctl', '--user', 'is-active', '--quiet', 'spark-manager.service'], capture_output=True, text=True)
        if status.returncode == 0:
            raise ValueError('管理服务仍在运行，请先核对在途任务并停止自有服务后升级')
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    if base.stat().st_uid != os.geteuid() or base.stat().st_mode & 0o077:
        raise ValueError('组件目录必须归当前账号所有且权限为 0700')
    releases = base / 'releases'
    if releases.is_symlink():
        raise ValueError('组件版本目录不能为符号链接')
    releases.mkdir(mode=0o700, exist_ok=True)
    release = releases / (bundle['version'] + '-' + bundle['digest'][:16])
    if release.exists():
        raise ValueError('该组件版本已存在，请先核对，安装器不覆盖已有版本')
    release.mkdir(mode=0o700)
    for name, content in bundle['files'].items():
        path = release / name
        path.parent.mkdir(mode=0o700, exist_ok=True)
        write_private(path, content)
    write_private(release / 'spark_rpc.py', 'from controller.client import main\nmain()\n')
    write_private(release / 'release.json', json.dumps({'version': bundle['version'], 'digest': bundle['digest']}, indent=2))
    current = base / 'current'
    if current.exists() and not current.is_symlink():
        raise ValueError('当前组件入口不是本应用符号链接，拒绝覆盖')
    temporary = base / 'current.next'
    if temporary.exists() or temporary.is_symlink():
        raise ValueError('存在未完成安装入口，请先核对')
    temporary.symlink_to(release.relative_to(base))
    os.replace(temporary, current)
    unit.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_private(unit, MARKER + '''
[Unit]
Description=Spark Manager local control service
After=default.target

[Service]
Type=simple
WorkingDirectory=%h/.local/share/sparkmanager/current
ExecStart=/usr/bin/python3 -B -m controller.daemon
UMask=0077
Nice=10
Restart=on-failure
RestartSec=3
TimeoutStopSec=15
NoNewPrivileges=true

[Install]
WantedBy=default.target
''')
    run(['systemctl', '--user', 'daemon-reload'], check=True, capture_output=True, text=True)
    run(['systemctl', '--user', 'enable', '--now', 'spark-manager.service'], check=True, capture_output=True, text=True)
    return {'version': bundle['version'], 'digest': bundle['digest'], 'production_execution': False}


def main():
    raw = sys.stdin.buffer.read(4 * 1024 * 1024 + 1)
    if len(raw) > 4 * 1024 * 1024:
        raise ValueError('组件包超限')
    result = install_bundle(json.loads(raw), Path.home())
    print(json.dumps(result))


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(json.dumps({'error': str(exc)}), file=sys.stderr)
        sys.exit(1)
