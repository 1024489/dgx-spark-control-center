#!/usr/bin/python3 -I
"""独立安装为root所有的受限电源辅助程序；开发目录不能直接启用。"""
import fcntl
import hashlib
import json
import math
import os
import re
import sqlite3
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

HELPER = '/usr/local/libexec/sparkmanager-power.py'
POLICY = Path('/etc/sparkmanager-power.json')
STATE = Path('/var/lib/sparkmanager-power')
SCHEMA = '''CREATE TABLE IF NOT EXISTS power_actions(
action_id TEXT PRIMARY KEY, request TEXT NOT NULL, actor_uid INTEGER NOT NULL,
phase TEXT NOT NULL, created_at REAL NOT NULL, created_mono REAL NOT NULL,
boot_id TEXT NOT NULL, unit TEXT NOT NULL UNIQUE, timer_stop_confirmed INTEGER NOT NULL DEFAULT 0);'''
CANCEL_FENCES = '''CREATE TABLE IF NOT EXISTS power_cancel_fences(
action_id TEXT PRIMARY KEY REFERENCES power_actions(action_id));'''


def identifier(value):
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', value) is not None


def number(value):
    return type(value) in (int, float) and 0 <= value <= 253402300799 and math.isfinite(value)


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def boot_identity(value):
    if not isinstance(value, str) or re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', value) is None:
        raise ValueError('启动身份无效')
    return value


def private_object(path, owner, directory=False):
    info = path.lstat()
    if info.st_uid != owner or info.st_mode & 0o077 or not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1):
        raise ValueError('电源记录路径身份或私有权限无效')


class PowerQueue:
    def __init__(self, state_dir, policy_reader, *, runner=subprocess.run,
                 boot_id=lambda: Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
                 wall_clock=time.time, monotonic=time.monotonic):
        self.root, self.policy_reader = Path(state_dir), policy_reader
        self.runner, self.boot_id, self.wall, self.mono = runner, boot_id, wall_clock, monotonic

    def policy(self):
        value = self.policy_reader()
        fields = {'version', 'node_id', 'generation', 'allowed_uid', 'enabled', 'actions', 'expires_at'}
        if not isinstance(value, dict) or set(value) != fields or type(value['version']) is not int or value['version'] != 1:
            raise ValueError('电源维护授权格式无效')
        if not identifier(value['node_id']) or not identifier(value['generation']) or type(value['enabled']) is not bool or type(value['allowed_uid']) is not int or not 1 <= value['allowed_uid'] <= 2**31 - 1 or not number(value['expires_at']):
            raise ValueError('电源维护身份或授权窗口无效')
        actions = value['actions']
        if not isinstance(actions, list) or not all(isinstance(action, str) and action in ('reboot', 'poweroff') for action in actions) or len(set(actions)) != len(actions):
            raise ValueError('只允许固定重启或关机权限')
        return value

    def validate(self, params, caller_uid, schedule=False):
        fields = {'node_id', 'generation', 'task_id', 'action_id'} | ({'action', 'expected_boot'} if schedule else set())
        if not isinstance(params, dict) or set(params) != fields or any(not identifier(params[key]) for key in ('node_id', 'generation', 'task_id', 'action_id')):
            raise ValueError('电源请求范围或字段无效')
        policy = self.policy()
        if type(caller_uid) is not int or caller_uid != policy['allowed_uid'] or params['node_id'] != policy['node_id']:
            raise ValueError('当前认证账号或设备未获电源权限')
        if schedule:
            if params['action'] not in ('reboot', 'poweroff'): raise ValueError('不支持的电源动作')
            boot_identity(params['expected_boot'])
        return policy

    def authorize(self, params, caller_uid, *, margin=0):
        policy = self.validate(params, caller_uid, schedule=True)
        now = self.wall()
        if not number(now) or not policy['enabled'] or params['generation'] != policy['generation'] or params['action'] not in policy['actions'] or now + margin > policy['expires_at'] or params['expected_boot'] != boot_identity(self.boot_id()):
            raise ValueError('电源窗口、控制代次或启动身份已变化')
        return now

    def describe(self, params, *, caller_uid):
        if not isinstance(params, dict) or set(params) != {'node_id','generation'} or not all(identifier(value) for value in params.values()):
            raise ValueError('授权握手范围无效')
        policy = self.policy(); now = self.wall(); boot = boot_identity(self.boot_id())
        if type(caller_uid) is not int or caller_uid != policy['allowed_uid'] or params['node_id'] != policy['node_id'] or not number(now):
            raise ValueError('授权握手身份或时钟无效')
        reason = 'closed' if not policy['enabled'] else 'generation_mismatch' if params['generation'] != policy['generation'] else 'window_too_short' if now + 90 > policy['expires_at'] else 'ready'
        return dict(protocol_version=1, node_id=policy['node_id'], generation=policy['generation'], allowed_uid=caller_uid,
                    enabled=reason == 'ready', actions=list(policy['actions']) if reason == 'ready' else [], reason=reason,
                    expires_at=policy['expires_at'], sampled_at=now, boot_id=boot, helper_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())

    @contextmanager
    def journal(self, *, wait=False):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True); private_object(self.root, os.geteuid(), directory=True)
        try: descriptor = os.open(self.root / 'power.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        except OSError as error: raise ValueError('电源锁路径未通过校验') from error
        try:
            private_object(self.root / 'power.lock', os.geteuid())
            deadline = time.monotonic() + 30
            while True:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB); break
                except BlockingIOError as error:
                    if not wait or time.monotonic() >= deadline: raise ValueError('本机电源安排、取消或发送正在进行') from error
                    time.sleep(.02)
            path = self.root / 'power.sqlite'
            try: fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            except FileExistsError: pass
            else: os.close(fd)
            private_object(path, os.geteuid())
            db = sqlite3.connect(path, timeout=2); db.row_factory = sqlite3.Row
            try:
                db.execute('PRAGMA synchronous=FULL'); db.execute(SCHEMA); db.execute(CANCEL_FENCES); db.commit()
                yield db
            finally: db.close()
        finally: os.close(descriptor)

    def run(self, args, *, allow_missing=False):
        result = self.runner(args, text=True, capture_output=True, timeout=10,
                             env={'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'LC_ALL': 'C'})
        if not isinstance(result.stdout, str) or len(result.stdout.encode()) > 65536 or result.returncode not in ((0, 4) if allow_missing else (0,)):
            raise ValueError('系统维护回读未通过')
        return result.stdout

    def global_schedule(self):
        raw = self.run(['/usr/bin/busctl', '--system', '--json=short', 'get-property', 'org.freedesktop.login1', '/org/freedesktop/login1', 'org.freedesktop.login1.Manager', 'ScheduledShutdown'])
        value = json.loads(raw)
        data = value.get('data') if isinstance(value, dict) and value.get('type') == '(st)' else None
        if not isinstance(data, list) or len(data) != 2 or not isinstance(data[0], str) or len(data[0]) > 32 or type(data[1]) is not int or not 0 <= data[1] <= 2**64 - 1 or not data[0] and data[1] != 0:
            raise ValueError('系统原电源计划未知')
        return bool(data[0])

    def timer_state(self, unit):
        raw = self.run(['/usr/bin/systemctl', 'show', '--property=Id,LoadState,ActiveState,SubState,Transient', unit + '.timer'], allow_missing=True)
        lines = [line.split('=', 1) for line in raw.splitlines() if line]
        if any(len(line) != 2 for line in lines): raise ValueError('本工具计时单元回读无效')
        value = dict(lines)
        if len(lines) != 5 or set(value) != {'Id', 'LoadState', 'ActiveState', 'SubState', 'Transient'} or value['Id'] != unit + '.timer':
            raise ValueError('本工具计时单元身份不符')
        if value['LoadState'] == 'not-found' and value['ActiveState'] == 'inactive': return None
        if value['LoadState'] != 'loaded' or value['Transient'] != 'yes': raise ValueError('不操作非本工具临时计时单元')
        return value

    @staticmethod
    def phase(db, action_id, phase, *, stopped=False):
        db.execute('UPDATE power_actions SET phase=?,timer_stop_confirmed=? WHERE action_id=?', (phase, int(stopped), action_id)); db.commit()

    def receipt(self, row):
        params = json.loads(row['request'])
        return dict(params, protocol_version=1, phase=row['phase'], unit=row['unit'], created_at=row['created_at'],
                    not_before=row['created_at'] + 60, cancel_before=row['created_at'] + 55, current_boot=boot_identity(self.boot_id()),
                    execution_revoked=row['phase'] == 'cancelled', timer_stop_confirmed=bool(row['timer_stop_confirmed']),
                    power_confirmed=False, business_verified=False)

    @staticmethod
    def row(db, action_id):
        row = db.execute('SELECT * FROM power_actions WHERE action_id=?', (action_id,)).fetchone()
        if row is None: raise ValueError('原电源意图不存在')
        return row

    def original(self, db, params, caller_uid):
        row = self.row(db, params['action_id']); original = json.loads(row['request'])
        if row['actor_uid'] != caller_uid or any(original[key] != value for key, value in params.items()):
            raise ValueError('原电源意图的身份、任务或参数不符')
        return row

    def schedule(self, params, *, caller_uid):
        self.validate(params, caller_uid, schedule=True)
        with self.journal() as db:
            prior = db.execute('SELECT * FROM power_actions WHERE action_id=?', (params['action_id'],)).fetchone()
            if prior is not None: return self.receipt(self.original(db, params, caller_uid))
            now = self.authorize(params, caller_uid, margin=90); boot = boot_identity(self.boot_id())
            if db.execute("SELECT 1 FROM power_actions WHERE boot_id=? AND phase NOT IN ('cancelled','rejected') LIMIT 1", (boot,)).fetchone():
                raise ValueError('本机原电源安排尚未收尾')
            if self.global_schedule(): raise ValueError('管理员已有电源计划，拒绝覆盖')
            now = self.authorize(params, caller_uid, margin=90); mono = self.mono()
            if not number(mono): raise ValueError('本机单调时间未知')
            unit = 'spark-maint-' + hashlib.sha256((params['node_id'] + ':' + params['action_id']).encode()).hexdigest()
            db.execute('INSERT INTO power_actions VALUES (?,?,?,?,?,?,?,?,0)', (params['action_id'], canonical(params), caller_uid, 'prepared', now, mono, boot, unit)); db.commit()
            self.authorize(params, caller_uid, margin=90)
            try:
                self.run(['/usr/bin/systemd-run', '--quiet', '--no-ask-password', '--unit=' + unit, '--on-active=60s', '--timer-property=AccuracySec=1s', '--timer-property=RandomizedDelaySec=0', '--property=Type=oneshot', '--property=RemainAfterExit=yes', '--expand-environment=no', HELPER, '--fire', params['action_id']])
                timer = self.timer_state(unit)
                if timer is None or timer['ActiveState'] != 'active' or timer['SubState'] != 'waiting': raise ValueError('本工具计时安排未确认')
                self.phase(db, params['action_id'], 'arranged')
            except Exception:
                self.phase(db, params['action_id'], 'unconfirmed')
            return self.receipt(self.row(db, params['action_id']))

    def status(self, params, *, caller_uid):
        self.validate(params, caller_uid)
        with self.journal() as db: return self.receipt(self.original(db, params, caller_uid))

    def cancel(self, params, *, caller_uid):
        full=isinstance(params,dict) and set(params)=={'node_id','generation','task_id','action_id','action','expected_boot'}
        self.validate(params, caller_uid, schedule=full)
        with self.journal() as db:
            if db.execute('SELECT 1 FROM power_actions WHERE action_id=?',(params['action_id'],)).fetchone() is None:
                if not full:raise ValueError('未受理意图的撤销需要完整原请求')
                now,mono=self.wall(),self.mono();boot_identity(self.boot_id())
                if not number(now) or not number(mono):raise ValueError('撤销记录时钟无效')
                unit='spark-maint-'+hashlib.sha256((params['node_id']+':'+params['action_id']).encode()).hexdigest()
                # 与原意图原子提交；迟到schedule只能读到cancelled，不能再安排。
                db.execute('INSERT INTO power_actions VALUES (?,?,?,?,?,?,?,?,0)',(params['action_id'],canonical(params),caller_uid,'cancelled',now,mono,params['expected_boot'],unit))
                db.execute('INSERT INTO power_cancel_fences VALUES (?)',(params['action_id'],));db.commit()
            row = self.original(db, params, caller_uid)
            if row['phase']=='rejected' or row['phase']=='cancelled' and row['timer_stop_confirmed']:return self.receipt(row)
            if row['phase']!='cancelled':
                age, elapsed = self.wall() - row['created_at'], self.mono() - row['created_mono']
                if row['phase'] not in ('prepared', 'arranged', 'unconfirmed') or self.boot_id() != row['boot_id'] or not 0 <= age < 55 or not 0 <= elapsed < 55 or abs(age - elapsed) > 5:
                    raise ValueError('电源发送已开始或安全取消窗口未确认')
            # 先持久撤销，计时器并发启动的fire也会在同一排他锁下拒绝发送。
            self.phase(db, params['action_id'], 'cancelled'); stopped = False
            fenced=db.execute('SELECT 1 FROM power_cancel_fences WHERE action_id=?',(params['action_id'],)).fetchone() is not None
            try:
                timer = self.timer_state(row['unit'])
                # 无受理记录的同名单元不能凭名称认领；只等待其消失或已停止证据。
                if timer is not None and not fenced and self.boot_id()==row['boot_id']:self.run(['/usr/bin/systemctl', 'stop', row['unit'] + '.timer'])
                timer = self.timer_state(row['unit']); stopped = timer is None or timer['ActiveState'] == 'inactive'
            except Exception: pass
            self.phase(db, params['action_id'], 'cancelled', stopped=stopped)
            return self.receipt(self.row(db, params['action_id']))

    def fire(self, action_id):
        if not identifier(action_id): raise ValueError('电源意图编号无效')
        with self.journal(wait=True) as db:
            row = self.row(db, action_id)
            if row['phase'] != 'arranged': return self.receipt(row)
            params = json.loads(row['request'])
            def admit():
                if self.global_schedule(): raise ValueError('已有其他电源计划')
                now = self.authorize(params, row['actor_uid']); age, elapsed = now - row['created_at'], self.mono() - row['created_mono']
                if not 59 <= age <= 90 or not 59 <= elapsed <= 90 or abs(age - elapsed) > 5: raise ValueError('计时器已过期或时钟变化')
            try: admit()
            except Exception:
                self.phase(db, action_id, 'rejected'); return self.receipt(self.row(db, action_id))
            # 写盘后的崩溃只能保留firing，不得再次发送非幂等电源动作。
            self.phase(db, action_id, 'firing')
            try: admit()
            except Exception:
                self.phase(db, action_id, 'rejected'); return self.receipt(self.row(db, action_id))
            try:
                self.run(['/usr/sbin/shutdown', '-r' if params['action'] == 'reboot' else '-P', 'now'])
                self.phase(db, action_id, 'sent')
            except Exception:
                self.phase(db, action_id, 'unconfirmed')
            return self.receipt(self.row(db, action_id))


def read_policy():
    private_object(POLICY, 0)
    if POLICY.stat().st_size > 4096: raise ValueError('维护授权文件超限')
    return json.loads(POLICY.read_text())


def main():
    request_id = None
    try:
        if not sys.platform.startswith('linux') or os.getuid() != 0 or os.geteuid() != 0 or str(Path(__file__).absolute()) != HELPER:
            raise ValueError('辅助程序尚未以受限root路径安装')
        for path in (Path(HELPER), Path(HELPER).parent, Path('/usr/local'), Path('/usr'), Path('/')):
            info = path.lstat()
            if info.st_uid != 0 or info.st_mode & 0o022 or stat.S_ISLNK(info.st_mode): raise ValueError('辅助程序安装路径可被非root修改')
        queue = PowerQueue(STATE, read_policy)
        if len(sys.argv) == 3 and sys.argv[1] == '--fire':
            if 'SUDO_UID' in os.environ or os.getppid() != 1 or re.fullmatch(r'[0-9a-f]{32}', os.environ.get('INVOCATION_ID', '')) is None:
                raise ValueError('电源发送只接受系统管理器启动')
            value = queue.fire(sys.argv[2])
        else:
            if len(sys.argv) != 1 or re.fullmatch(r'[0-9]{1,10}', os.environ.get('SUDO_UID', '')) is None: raise ValueError('未取得受限sudo调用身份')
            raw = sys.stdin.buffer.read(8193)
            if len(raw) > 8192: raise ValueError('请求超限')
            request = json.loads(raw)
            if not isinstance(request, dict) or set(request) != {'version', 'id', 'method', 'params'} or type(request['version']) is not int or request['version'] != 1 or not identifier(request['id']) or request['method'] not in ('describe', 'schedule', 'status', 'cancel'):
                raise ValueError('辅助程序固定协议无效')
            request_id = request['id']
            value = getattr(queue, request['method'])(request['params'], caller_uid=int(os.environ['SUDO_UID']))
        print(canonical(dict(version=1, id=request_id, ok=True, result=value))); return 0
    except Exception:
        print(canonical(dict(version=1, id=request_id, ok=False, error=dict(code='power_unconfirmed', message='电源身份、授权、安排或回执未确认；未自动重发')))); return 1


if __name__ == '__main__': sys.exit(main())
