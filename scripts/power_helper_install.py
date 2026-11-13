#!/usr/bin/python3 -I
"""受限电源辅助程序的root安装器；默认关闭，保留配置与原意图。"""
import argparse
import fcntl
import hashlib
import json
import math
import os
import pwd
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

HELPER = '/usr/local/libexec/sparkmanager-power.py'
MARKER = '# Spark 管理中心受限电源辅助程序\n'


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def identifier(value):
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', value) is not None


def version(value):
    if not isinstance(value, str) or re.fullmatch(r'[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}', value) is None: raise ValueError('组件版本无效')
    return tuple(map(int, value.split('.')))


def make_bundle(source, component_version='0.1.0'):
    version(component_version)
    if not isinstance(source, str) or not 1 <= len(source.encode()) <= 200000 or not source.startswith('#!/usr/bin/python3 -I\n'):
        raise ValueError('辅助程序内容或解释器无效')
    try: compile(source, 'sparkmanager-power.py', 'exec')
    except (SyntaxError, ValueError) as error: raise ValueError('辅助程序语法未通过') from error
    value = dict(schema_version=1, component='sparkmanager-power', version=component_version, protocol_version=1,
                 source=source, sha256=hashlib.sha256(source.encode()).hexdigest())
    return dict(value, digest=digest(value))


def validate_bundle(bundle, expected_digest):
    if not isinstance(bundle, dict) or set(bundle) != {'schema_version', 'component', 'version', 'protocol_version', 'source', 'sha256', 'digest'} or type(bundle['schema_version']) is not int or bundle['schema_version'] != 1 or type(bundle['protocol_version']) is not int or bundle['protocol_version'] != 1 or bundle['component'] != 'sparkmanager-power':
        raise ValueError('组件包结构或协议无效')
    expected = make_bundle(bundle['source'], bundle['version'])
    if bundle != expected or not isinstance(expected_digest, str) or re.fullmatch(r'[0-9a-f]{64}', expected_digest) is None or bundle['digest'] != expected_digest:
        raise ValueError('组件内容或明确批准的包摘要不符；摘要不等于来源签名')
    return bundle


def grant(account, sha256):
    # 固定文件及父目录不可由调用者写入，仅对此命令保留规范脚本路径。
    return MARKER + 'Defaults!' + HELPER + ' fdexec=never\n' + account + ' ALL=(root) NOPASSWD: NOSETENV: sha256:' + sha256 + ' ' + HELPER + ' ""\n'


class PowerInstallation:
    def __init__(self, root=Path('/'), *, runner=subprocess.run, lookup=pwd.getpwnam,
                 boot_id=lambda:Path('/proc/sys/kernel/random/boot_id').read_text().strip()):
        self.root = Path(root).absolute(); self.runner, self.lookup, self.owner = runner, lookup, os.geteuid()
        self.boot_id=boot_id
        self.state = self.root/'var/lib/sparkmanager-power'
        self.paths = dict(helper=self.root/HELPER.lstrip('/'), policy=self.root/'etc/sparkmanager-power.json',
                          sudoers=self.root/'etc/sudoers.d/sparkmanager-power', manifest=self.state/'installation.json')
        self.modes = dict(helper=0o755, policy=0o600, sudoers=0o440, manifest=0o600)

    def current_boot(self):
        value=self.boot_id()
        if not isinstance(value,str) or re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}',value) is None:raise ValueError('安装器启动身份未知')
        return value

    def directory(self, path, *, create=False, private=False):
        if create:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            if self.root.parent != self.root: self.sync(self.root.parent)
        current = self.root
        for part in (None, *path.relative_to(self.root).parts):
            if part is not None: current = current/part
            try: info = current.lstat()
            except FileNotFoundError:
                if not create: return False
                current.mkdir(mode=0o700 if current == self.state or private and current == path else 0o755); info = current.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != self.owner or info.st_mode & 0o022 or (current == self.state or private and current == path) and info.st_mode & 0o077:
                raise ValueError('安装目录身份或权限未通过')
            if create and part is not None: self.sync(current.parent)
        return True

    def read(self, path, mode):
        if not self.directory(path.parent): return None
        try: descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError: return None
        except OSError as error: raise ValueError('组件文件不是可读取普通文件') from error
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != self.owner or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != mode or info.st_size > 1024*1024:
                raise ValueError('组件文件身份、权限或长度无效')
            with os.fdopen(descriptor, 'r', encoding='utf-8', closefd=False) as stream: return stream.read()
        except UnicodeError as error: raise ValueError('组件文件编码无效') from error
        finally: os.close(descriptor)

    def write(self, path, content, mode):
        self.directory(path.parent, create=True)
        descriptor, temporary = tempfile.mkstemp(prefix='.spark-install-', dir=path.parent)
        try:
            with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
                os.fchmod(stream.fileno(), mode); stream.write(content); stream.flush(); os.fsync(stream.fileno())
            os.replace(temporary, path); self.sync(path.parent)
        finally:
            if Path(temporary).exists(): Path(temporary).unlink()

    @staticmethod
    def sync(directory):
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try: os.fsync(descriptor)
        finally: os.close(descriptor)

    def remove(self, path):
        path.unlink(); self.sync(path.parent)

    def durable(self, path, mode):
        if not self.directory(path.parent): return
        self.directory(path.parent, create=True)
        try: descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            self.sync(path.parent); return
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != self.owner or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != mode: raise ValueError('待同步组件身份或权限不符')
            os.fsync(descriptor)
        finally: os.close(descriptor)
        self.sync(path.parent)

    def clear_intent(self, path, content):
        try: self.remove(path)
        except Exception:
            # unlink后的目录同步也可能失败，须重新留下可核对的原意图。
            if self.read(path, 0o600) is None: self.write(path, content, 0o600)
            raise

    @contextmanager
    def locked(self):
        self.directory(self.state, create=True, private=True)
        try: descriptor = os.open(self.state/'power.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        except OSError as error: raise ValueError('电源排他锁无效') from error
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != self.owner or info.st_nlink != 1 or info.st_mode & 0o077: raise ValueError('电源排他锁身份或权限无效')
            try: fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error: raise ValueError('本机电源操作或另一安装正在进行') from error
            yield
        finally: os.close(descriptor)

    def snapshot(self):
        return {key: self.read(path, self.modes[key]) for key, path in self.paths.items()}

    def policy(self, text, metadata):
        try: value = json.loads(text)
        except (ValueError, TypeError) as error: raise ValueError('原授权配置不能确认') from error
        keys = {'version', 'node_id', 'generation', 'allowed_uid', 'enabled', 'actions', 'expires_at'}
        if not isinstance(value, dict) or set(value) != keys or type(value['version']) is not int or value['version'] != 1 or value['node_id'] != metadata['node_id'] or value['allowed_uid'] != metadata['allowed_uid'] or type(value['allowed_uid']) is not int or not identifier(value['generation']) or value['enabled'] is not False:
            raise ValueError('原电源授权未明确关闭或身份不符')
        if type(value['expires_at']) not in (int, float) or not 0 <= value['expires_at'] <= 253402300799 or not math.isfinite(value['expires_at']) or not isinstance(value['actions'], list) or not all(isinstance(action, str) and action in ('reboot', 'poweroff') for action in value['actions']) or len(set(value['actions'])) != len(value['actions']):
            raise ValueError('原电源授权内容无效')
        return value

    def installed(self, files):
        if files['manifest'] is None:
            if any(value is not None for key, value in files.items() if key != 'manifest') or (self.state/'power.sqlite').exists(): raise ValueError('已有文件或记录未登记为本应用组件，拒绝接管')
            return None
        try: meta = json.loads(files['manifest'])
        except ValueError as error: raise ValueError('安装记录无效') from error
        keys = {'schema_version', 'component', 'version', 'digest', 'sha256', 'account', 'allowed_uid', 'node_id', 'installed'}
        if not isinstance(meta, dict) or set(meta) != keys or type(meta['schema_version']) is not int or meta['schema_version'] != 1 or meta['component'] != 'sparkmanager-power' or type(meta['installed']) is not bool or not identifier(meta['node_id']) or not isinstance(meta['account'], str) or re.fullmatch(r'[a-z_][a-z0-9_-]{0,31}', meta['account']) is None or type(meta['allowed_uid']) is not int or not 1 <= meta['allowed_uid'] <= 2**31-1 or any(not isinstance(meta[key], str) or re.fullmatch(r'[0-9a-f]{64}', meta[key]) is None for key in ('digest', 'sha256')):
            raise ValueError('安装记录字段无效')
        version(meta['version']); self.policy(files['policy'], meta)
        if meta['installed']:
            if files['helper'] is None or files['sudoers'] != grant(meta['account'], meta['sha256']) or make_bundle(files['helper'], meta['version'])['digest'] != meta['digest'] or hashlib.sha256(files['helper'].encode()).hexdigest() != meta['sha256']:
                raise ValueError('已登记组件或sudo规则已被修改')
        elif files['helper'] is not None or files['sudoers'] is not None: raise ValueError('撤销后出现未登记组件文件')
        return meta

    def idle(self, metadata):
        path = self.state/'power.sqlite'
        if not path.exists() and not path.is_symlink(): return []
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != self.owner or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600: raise ValueError('电源历史库身份无效')
        try:
            boot=self.current_boot()
            with sqlite3.connect(path.as_uri()+'?mode=ro', uri=True, timeout=2) as db:
                db.row_factory = sqlite3.Row
                if [row[0] for row in db.execute('PRAGMA integrity_check')] != ['ok'] or db.execute('PRAGMA foreign_key_check').fetchall(): raise ValueError('电源历史库校验失败')
                if {row[1] for row in db.execute('PRAGMA table_info(power_actions)')} != {'action_id','request','actor_uid','phase','created_at','created_mono','boot_id','unit','timer_stop_confirmed'}: raise ValueError('电源历史库结构不兼容')
                rows = list(db.execute('SELECT * FROM power_actions'))
                fenced=set()
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='power_cancel_fences'").fetchone():
                    if {row[1] for row in db.execute('PRAGMA table_info(power_cancel_fences)')}!={'action_id'}:raise ValueError('撤销屏障结构不兼容')
                    fenced={row[0] for row in db.execute('SELECT action_id FROM power_cancel_fences')}
                    if not fenced<={row['action_id'] for row in rows}:raise ValueError('撤销屏障原意图缺失')
            units = []
            for row in rows:
                params = json.loads(row['request'])
                if not isinstance(params, dict) or params.get('node_id') != metadata['node_id'] or row['actor_uid'] != metadata['allowed_uid'] or not identifier(row['action_id']) or params.get('action_id') != row['action_id'] or row['unit'] != 'spark-maint-'+hashlib.sha256((params['node_id']+':'+row['action_id']).encode()).hexdigest(): raise ValueError('原电源记录身份不符')
                if row['phase'] not in ('cancelled','rejected') or row['phase'] == 'cancelled' and row['timer_stop_confirmed'] != 1: raise ValueError('原电源意图或计时安排仍未收尾')
                if not isinstance(row['boot_id'],str) or re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}',row['boot_id']) is None:raise ValueError('原电源记录启动身份未知')
                if row['action_id'] not in fenced and row['boot_id']==boot:units.append((row['unit'],boot))
            if self.current_boot()!=boot:raise ValueError('核对电源历史期间启动身份变化')
            return sorted(set(units))
        except (sqlite3.Error, ValueError, TypeError) as error: raise ValueError('原电源意图或历史库不能确认为空闲') from error

    def unit_state(self, name):
        props = 'Id,LoadState,ActiveState,Transient' + (',MainPID' if name.endswith('.service') else '')
        value = self.runner(['/usr/bin/systemctl', 'show', '--property='+props, name], capture_output=True, text=True, timeout=10)
        data = dict(line.split('=', 1) for line in value.stdout.splitlines() if '=' in line)
        if value.returncode not in (0, 4) or data.get('Id') != name: raise ValueError('本应用旧单元身份未知')
        if data.get('LoadState') == 'not-found' and data.get('ActiveState') == 'inactive': return None
        if data.get('LoadState') != 'loaded' or data.get('Transient') != 'yes': raise ValueError('拒绝操作非本应用临时单元')
        return data

    def cleanup(self, units):
        for base,boot in units:
            for suffix in ('.timer', '.service'):
                name = base+suffix
                if self.current_boot()!=boot:raise ValueError('清理原单元前启动身份变化')
                original=self.unit_state(name)
                if self.current_boot()!=boot:raise ValueError('单元回读后启动身份变化')
                if original is not None:
                    result = self.runner(['/usr/bin/systemctl', 'stop', name], capture_output=True, text=True, timeout=10)
                    if result.returncode: raise ValueError('旧计时单元未确认停止')
                state = self.unit_state(name)
                if self.current_boot()!=boot:raise ValueError('单元停止回读期间启动身份变化')
                if state is not None and (state.get('ActiveState') != 'inactive' or suffix == '.service' and state.get('MainPID') != '0'): raise ValueError('旧计时单元仍活动，未更换组件')

    def check_sudoers(self, text):
        descriptor, name = tempfile.mkstemp(prefix='sudoers-check-', dir=self.state)
        try:
            with os.fdopen(descriptor, 'w') as stream: os.fchmod(stream.fileno(), 0o600); stream.write(text)
            result = self.runner(['/usr/sbin/visudo', '-c', '-f', name], capture_output=True, text=True, timeout=10)
            if result.returncode: raise ValueError('本应用sudo规则未通过visudo')
        finally: Path(name).unlink(missing_ok=True)

    def archive(self, bundle):
        path = self.state/'releases'/(bundle['digest']+'.json'); self.directory(path.parent, create=True, private=True)
        text = canonical(bundle); existing = self.read(path, 0o600)
        if existing is not None and existing != text: raise ValueError('已归档组件包被修改')
        if existing is None: self.write(path, text, 0o600)
        else: self.durable(path, 0o600)

    def apply(self, target, allowed):
        for key in ('policy', 'helper', 'manifest', 'sudoers'):
            path = self.paths[key]; current = self.read(path, self.modes[key])
            if current not in allowed[key]: raise ValueError('组件文件在安装期间已被另行修改')
            if current == target[key]:
                self.durable(path, self.modes[key]); continue
            if target[key] is None: self.remove(path)
            else: self.write(path, target[key], self.modes[key])

    def recover_locked(self):
        path = self.state/'pending-install.json'; raw = self.read(path, 0o600)
        if raw is None: return dict(recovered=False)
        try: value = json.loads(raw)
        except ValueError as error: raise ValueError('原安装意图损坏') from error
        if not isinstance(value, dict) or set(value) != {'schema_version','before','after','digest'} or type(value['schema_version']) is not int or value['schema_version'] != 1 or value['digest'] != digest({key:item for key,item in value.items() if key != 'digest'}): raise ValueError('原安装意图摘要无效')
        for stage in ('before','after'):
            if not isinstance(value[stage], dict) or set(value[stage]) != set(self.paths) or any(item is not None and (not isinstance(item, str) or len(item.encode()) > 250000) for item in value[stage].values()): raise ValueError('原安装意图范围无效')
        allowed = {key: (value['before'][key], value['after'][key]) for key in self.paths}
        current = self.snapshot()
        if any(current[key] not in allowed[key] for key in self.paths): raise ValueError('原事务文件已被另行修改，保留现场')
        policy_text = value['before']['policy'] or value['after']['policy']; policy = json.loads(policy_text)
        self.policy(policy_text, policy); self.idle(policy)
        self.apply(value['before'], allowed)
        if self.snapshot() != value['before']: raise ValueError('安装恢复回读不符')
        self.clear_intent(path, raw); return dict(recovered=True)

    def transaction(self, before, after):
        if self.snapshot() != before: raise ValueError('发布前原文件已变化')
        value = dict(schema_version=1, before=before, after=after); value['digest'] = digest(value)
        path = self.state/'pending-install.json'; self.write(path, canonical(value), 0o600)
        try:
            self.apply(after, {key:(before[key], after[key]) for key in self.paths})
            if self.snapshot() != after: raise ValueError('安装后文件回读不符')
            self.clear_intent(path, canonical(value))
        except Exception as error:
            try:
                recovered = self.recover_locked()
                if recovered.get('recovered') is not True or self.snapshot() != before: raise ValueError('原文件尚未确认恢复')
            except Exception as restore: raise ValueError('组件发布或恢复未确认，保留原安装意图') from restore
            raise ValueError('组件发布未完成，已恢复原文件') from error

    def identity(self, account, node_id, generation):
        if not isinstance(account, str) or re.fullmatch(r'[a-z_][a-z0-9_-]{0,31}', account) is None or not identifier(node_id) or not identifier(generation): raise ValueError('安装账号、设备或代次无效')
        try: user = self.lookup(account)
        except KeyError as error: raise ValueError('安装账号不存在') from error
        if user.pw_name != account or type(user.pw_uid) is not int or not 1 <= user.pw_uid <= 2**31-1: raise ValueError('安装账号UID无效或为root')
        return dict(account=account, allowed_uid=user.pw_uid, node_id=node_id)

    def install(self, bundle, *, expected_digest, account, node_id, generation, rollback=False):
        validate_bundle(bundle, expected_digest); identity = self.identity(account, node_id, generation)
        with self.locked():
            if self.read(self.state/'pending-install.json', 0o600) is not None: raise ValueError('原安装事务尚未恢复')
            before = self.snapshot(); previous = self.installed(before)
            if previous is not None and any(previous[key] != value for key,value in identity.items()): raise ValueError('原安装身份不能静默更换')
            if previous is not None and version(bundle['version']) < version(previous['version']) and not rollback: raise ValueError('降级需要显式rollback')
            units = self.idle(identity); self.check_sudoers(grant(account, bundle['sha256'])); self.cleanup(units)
            if self.snapshot() != before: raise ValueError('校验或清理期间组件配置已变化')
            if previous is not None and previous['installed']: self.archive(make_bundle(before['helper'], previous['version']))
            self.archive(bundle)
            meta = dict(schema_version=1, component='sparkmanager-power', version=bundle['version'], digest=bundle['digest'], sha256=bundle['sha256'], installed=True, **identity)
            policy = before['policy'] if previous else canonical(dict(version=1, node_id=node_id, generation=generation, allowed_uid=identity['allowed_uid'], enabled=False, actions=[], expires_at=0))
            after = dict(helper=bundle['source'], policy=policy, sudoers=grant(account, bundle['sha256']), manifest=canonical(meta))
            self.transaction(before, after); return dict(meta, policy_enabled=False)

    def uninstall(self):
        with self.locked():
            if self.read(self.state/'pending-install.json', 0o600) is not None: raise ValueError('原安装事务尚未恢复')
            before = self.snapshot(); meta = self.installed(before)
            if meta is None: return dict(installed=False)
            self.cleanup(self.idle(meta))
            if self.snapshot() != before: raise ValueError('撤销前配置已变化')
            if meta['installed']: self.archive(make_bundle(before['helper'], meta['version']))
            after = dict(before, helper=None, sudoers=None, manifest=canonical(dict(meta, installed=False)))
            self.transaction(before, after); return dict(meta, installed=False, policy_enabled=False)

    def recover(self):
        with self.locked(): return self.recover_locked()

    def verify(self):
        if not self.state.exists(): return dict(installed=False)
        with self.locked():
            if self.read(self.state/'pending-install.json', 0o600) is not None: raise ValueError('原安装事务尚未恢复')
            meta = self.installed(self.snapshot())
            if meta is None: return dict(installed=False)
            self.idle(meta); return dict(meta, policy_enabled=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=['install','rollback','uninstall','recover','verify'])
    parser.add_argument('--bundle', type=Path); parser.add_argument('--expected-digest')
    parser.add_argument('--account'); parser.add_argument('--node-id'); parser.add_argument('--generation')
    args = parser.parse_args()
    try:
        if not sys.platform.startswith('linux') or os.getuid() != 0 or os.geteuid() != 0: raise ValueError('安装器只能由Linux管理员显式运行')
        installer = PowerInstallation()
        if args.operation in ('install','rollback'):
            if args.bundle is None or args.bundle.stat().st_size > 300000: raise ValueError('安装包缺失或超限')
            value = installer.install(json.loads(args.bundle.read_text()), expected_digest=args.expected_digest, account=args.account, node_id=args.node_id, generation=args.generation, rollback=args.operation=='rollback')
        else: value = getattr(installer, args.operation)()
        print(canonical(dict(ok=True, result=value))); return 0
    except Exception:
        print(canonical(dict(ok=False, error='安装、撤销或恢复未确认，请核对原事务；未自动开放电源权限'))); return 1


if __name__ == '__main__': sys.exit(main())
