#!/usr/bin/python3
"""构建本地受限电源安装包，不安装或开启任何设备权限。"""
import argparse
import hashlib
import importlib.util
import json
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', required=True, type=Path)
    parser.add_argument('--version', default='0.1.0')
    args = parser.parse_args()
    try:
        spec = importlib.util.spec_from_file_location('power_package_installer', ROOT/'scripts/power_helper_install.py')
        installer = importlib.util.module_from_spec(spec); spec.loader.exec_module(installer)
        bundle = installer.make_bundle((ROOT/'agents/power_worker.py').read_text(), args.version)
        readme = '# Spark 受限电源辅助程序安装包\n\n默认关闭；构建不执行安装或电源动作。SHA仅校验完整性，不认证来源；管理员应将审核包置于root私有目录，核对批准的源码、manifest文件摘要及下列组件摘要后执行。\n\n组件包摘要：' + bundle['digest'] + '\n\nLinux管理员显式安装（替换账号、节点和安装代次）：\n\n```sh\nsudo /usr/bin/python3 -I -B install-power-helper.py install --bundle component.json --expected-digest ' + bundle['digest'] + ' --account 受限控制账号 --node-id 已登记Spark节点 --generation 安装代次\n```\n\n安装保持enabled=false、actions=[]、expires_at=0。不要用安装代替维护窗口授权。升级保留原配置；在途或未核查意图阻止升级/撤销。rollback显式指定已保留旧包及其摘要。verify检查当前关闭安装；recover只恢复原事务。uninstall仅撤销本组件，保留配置、历史及版本包。\n\n本包的构建和隔离安装检查不能代替真实Linux、sudo、systemd、任务排空或电源验收。\n'
        files = {'component.json': installer.canonical(bundle), 'install-power-helper.py': (ROOT/'scripts/power_helper_install.py').read_text(), 'README.md': readme}
        manifest = dict(schema_version=1, component='sparkmanager-power', version=bundle['version'], component_digest=bundle['digest'], files={name: hashlib.sha256(text.encode()).hexdigest() for name,text in files.items()})
        manifest['digest'] = installer.digest(manifest); files['manifest.json'] = installer.canonical(manifest)
        target = args.output_dir.absolute()
        if not target.parent.is_dir(): raise ValueError('请先创建输出父目录')
        if target.is_symlink(): raise ValueError('输出目录不能为符号链接')
        if target.exists():
            if not target.is_dir() or {path.name for path in target.iterdir()} != set(files): raise ValueError('输出目录存在其他文件')
            for name, text in files.items():
                path = target/name; info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or path.read_bytes() != text.encode(): raise ValueError('已有包内容被修改，拒绝覆盖')
        else:
            stage = Path(tempfile.mkdtemp(prefix='.power-package-', dir=target.parent))
            try:
                for name, text in files.items():
                    descriptor = os.open(stage/name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o700 if name == 'install-power-helper.py' else 0o600)
                    with os.fdopen(descriptor, 'w', encoding='utf-8') as stream: stream.write(text); stream.flush(); os.fsync(stream.fileno())
                installer.PowerInstallation.sync(stage); os.rename(stage, target)
            finally:
                if stage.exists(): shutil.rmtree(stage)
        # 相同内容复用也必须补齐此前可能失败的发布同步。
        for name in files:
            descriptor = os.open(target/name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                info = os.fstat(descriptor)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1: raise ValueError('已有包成员身份变化')
                os.fsync(descriptor)
            finally: os.close(descriptor)
        installer.PowerInstallation.sync(target); installer.PowerInstallation.sync(target.parent)
        print(json.dumps(dict(package=str(target), version=bundle['version'], component_digest=bundle['digest'], manifest_digest=manifest['digest']), ensure_ascii=False)); return 0
    except Exception:
        print('安装包未生成或原目录不能安全复用；未安装组件或改动设备权限', file=sys.stderr); return 1


if __name__ == '__main__': sys.exit(main())
