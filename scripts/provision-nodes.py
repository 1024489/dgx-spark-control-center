"""通过 Mac 已认证的 SSH 连接引导受限节点；控制安装保持关闭，不复制现有私钥。"""
import argparse
import ast
import fcntl
import hashlib
import importlib.util
import json
import os
import re
import shlex
import subprocess
import stat
import sys
import time
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_guard_spec = importlib.util.spec_from_file_location('spark_mac_legacy_guard', ROOT / 'scripts/legacy_guard.py')
mac_guard = importlib.util.module_from_spec(_guard_spec); _guard_spec.loader.exec_module(mac_guard)
CONTROL_FILES = ('agents/__init__.py', 'agents/control_rpc.py', 'agents/writer_guard.py', 'core/__init__.py', 'core/database.py',
                 'agents/runtime_control.py', 'agents/runtime_sandbox.py', 'agents/model_runtime.py', 'agents/model_inventory.py',
                 'agents/model_control.py', 'agents/model_sandbox.py', 'agents/model_inference.py', 'agents/weight_files.py',
                 'core/model_validation.py', 'core/model_sources.py', 'core/modes.py', 'core/runtime_requirements.py','agents/ingress_control.py','core/ingress_gates.py',
                 'agents/download_control.py','agents/download_network.py','agents/download_worker.py','agents/download_staging.py','agents/storage_inventory.py','core/downloads.py','agents/power_control.py','agents/maintenance_control.py','core/ingress_legacy.py','agents/ingress_migration.py','agents/maintenance_recovery.py')


def control_source():
    files = {name: (ROOT / name).read_text() for name in CONTROL_FILES}
    return files, hashlib.sha256(json.dumps(files, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def ssh_arguments(node):
    for key, value, pattern in [('host', node.get('host'), r'[A-Za-z0-9][A-Za-z0-9.:-]{0,252}'),
                                 ('user', node.get('user'), r'[A-Za-z_][A-Za-z0-9_-]{0,63}'),
                                 ('alias', node.get('ssh_alias') or node.get('host'), r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,252}'),
                                 ('python', node.get('python', 'python3'), r'python3(?:\.[0-9]+)?|(?:/[A-Za-z0-9_.-]+)+')]:
        if not isinstance(value, str) or not re.fullmatch(pattern, value): raise ValueError('连接字段无效：' + key)
    port = node.get('ssh_port', 22)
    if type(port) is not int or not 1 <= port <= 65535: raise ValueError('连接端口无效')
    command = ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes', '-o', 'ForwardAgent=no',
               '-o', 'ClearAllForwardings=yes', '-o', 'ConnectTimeout=8', '-o', 'Hostname=' + node['host'],
               '-p', str(port), '-l', node['user']]
    identity = node.get('identity_file')
    if identity:
        if not isinstance(identity, str) or any(ord(c) < 32 for c in identity): raise ValueError('密钥引用无效')
        command += ['-i', str(Path(identity).expanduser()), '-o', 'IdentitiesOnly=yes']
    return command + [node.get('ssh_alias') or node['host']]


def remote(node, request):
    program = (ROOT / 'scripts/node_setup_remote.py').read_text()
    command = ssh_arguments(node) + [shlex.join([node.get('python', 'python3'), '-B', '-c', program])]
    result = subprocess.run(command, input=json.dumps(request, ensure_ascii=False), capture_output=True, text=True, timeout=60)
    if result.returncode: raise RuntimeError('节点引导未完成：' + node['id'] + ' ' + result.stderr[-1500:])
    if len(result.stdout.encode()) > 4 * 1024 * 1024: raise ValueError('节点引导响应超限')
    response = json.loads(result.stdout)
    if not isinstance(response, dict) or 'error' in response: raise ValueError('节点引导返回无效')
    return response


def validate_config(config):
    if not isinstance(config, dict) or set(config) != {'version', 'coordinator', 'nodes'} or type(config['version']) is not int or config['version'] != 1 or not isinstance(config['nodes'], list) or not 1 <= len(config['nodes']) <= 32:
        raise ValueError('引导配置格式无效')
    nodes = config['nodes']; ids = set(); endpoints = set()
    for node in nodes:
        if not isinstance(node, dict) or not isinstance(node.get('id'), str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', node['id']) or node['id'] in ids or node.get('kind') not in ('spark', 'dify') or not isinstance(node.get('observers'), dict):
            raise ValueError('引导节点重复或字段无效')
        ssh_arguments(node)
        endpoint = (node['host'], node.get('ssh_port', 22), node['user'])
        if endpoint in endpoints: raise ValueError('同一节点不能重复引导')
        ids.add(node['id']); endpoints.add(endpoint)
    if config['coordinator'] not in ids: raise ValueError('协调节点未登记')
    head = next(node for node in nodes if node['id'] == config['coordinator'])
    if head['kind'] != 'spark': raise ValueError('协调节点须为 Spark')
    return nodes, head


def provision(config, invoke=remote, discover_only=False):
    nodes, head = validate_config(config)
    discovered = {}
    for node in nodes:
        value = invoke(node, {'action': 'discover', 'node_id': node['id'], 'kind': node['kind'], 'observers': node['observers']})
        if value.get('policy', {}).get('node_id') != node['id'] or not isinstance(value.get('host_key'), str) or not value['host_key'].startswith('ssh-ed25519 '):
            raise ValueError('已认证连接返回的节点策略或主机公钥无效')
        discovered[node['id']] = value
        if 'storage_roots' in node:
            requested=node['storage_roots'];reply=invoke(node,{'action':'discover_storage_roots','roots':requested})
            roots=reply.get('roots') if isinstance(reply,dict) else None
            if not isinstance(requested,dict) or not isinstance(roots,dict) or set(roots)!=set(requested):raise ValueError('存储根目录发现范围不符')
            for key,spec in roots.items():
                if not isinstance(spec,dict) or set(spec)!={'category','path','identity'} or {k:spec[k] for k in ('category','path')}!=requested[key] or not isinstance(spec['identity'],dict) or set(spec['identity'])!={'device','inode'} or not all(type(v) is int and v>=0 for v in spec['identity'].values()):raise ValueError('存储目录发现身份不符')
            discovered[node['id']]['policy']['storage_roots']=roots
    if discover_only: return {'stage': 'discovered', 'discoveries': discovered}
    files = {name: (ROOT / name).read_text() for name in ('agents/node_rpc.py', 'agents/readonly_probe.py', 'agents/model_inventory.py', 'agents/weight_files.py', 'agents/model_runtime.py', 'agents/storage_inventory.py', 'agents/system_inventory.py', 'core/__init__.py', 'core/system_versions.py')}
    digest = hashlib.sha256(json.dumps(files, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
    for node in nodes:
        bundle = {'version': '0.11.1', 'digest': digest, 'files': files, 'policy': discovered[node['id']]['policy']}
        receipt = invoke(node, {'action': 'install', 'bundle': bundle})
        if receipt.get('node_id') != node['id'] or receipt.get('readonly') is not True or receipt.get('digest') != digest:
            raise ValueError('节点安装身份与只读能力未通过')
    public = invoke(head, {'action': 'reader_key'})['public_key']
    fleet = {'version': 1, 'local_node': head['id'], 'peers': {}}; host_lines = []; authorizations = {}
    for node in nodes:
        if node['id'] == head['id']: continue
        authorization = invoke(node, {'action': 'authorize', 'public_key': public})
        if authorization.get('restricted') is not True: raise ValueError('只读公钥授权未通过')
        authorizations[node['id']] = authorization
        port = node.get('ssh_port', 22)
        fleet['peers'][node['id']] = {'host': node['host'], 'user': node['user'], 'port': port}
        host = node['host'] if port == 22 else '[' + node['host'] + ']:' + str(port)
        host_lines.append(host + ' ' + discovered[node['id']]['host_key'])
    result = invoke(head, {'action': 'configure', 'fleet': fleet, 'host_lines': host_lines})
    if result.get('configured') is not True: raise ValueError('协调节点只读连接配置未完成')
    return {'nodes': [node['id'] for node in nodes], 'digest': digest, 'readonly': True, 'discoveries': discovered, 'authorizations': authorizations}


def validate_control(config, control):
    nodes, head = validate_config(config)
    identifier = lambda value: isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', value)
    if not isinstance(control, dict) or not {'version', 'enabled', 'generation', 'roles'} <= set(control) or set(control) - {'version', 'enabled', 'generation', 'roles', 'runtime_probes','model_probes','downloads','power_maintenance','ingress_migration','completion_recovery'} or type(control['version']) is not int or control['version'] != 1 or control['enabled'] is not False or any(control.get(field,False) is not False for field in ('runtime_probes','model_probes','downloads','power_maintenance','ingress_migration','completion_recovery')) or not identifier(control['generation']):
        raise ValueError('控制引导必须提供关闭状态和控制权版本')
    roles = control['roles']; by_id = {node['id']: node for node in nodes}
    if not isinstance(roles, dict) or set(roles) != {'head', 'worker', 'business'} or not all(identifier(value) and value in by_id for value in roles.values()) or len(set(roles.values())) != 3 or roles['head'] != head['id']:
        raise ValueError('控制角色必须绑定已登记的不同节点及协调节点')
    if any(by_id[node]['kind'] != ('dify' if role == 'business' else 'spark') for role, node in roles.items()):
        raise ValueError('控制角色与节点类型不匹配')
    return [node for node in nodes if node['id'] in roles.values()], head


def check_controller(status, nodes, head):
    if status.get('execute_modes') is not False or status.get('verify_recipe_runtime', False) is not False or status.get('verify_recipe_model',False) is not False or status.get('download_models',False) is not False or status.get('power_maintenance',False) is not False or status.get('ingress_migration',False) is not False or type(status.get('nonterminal_tasks')) is not int or status['nonterminal_tasks'] != 0 or status.get('worker_alive') is not True:
        raise ValueError('协调服务未保持关闭、存在未完成任务或工作线程未就绪')
    fleet = status.get('fleet', {})
    if fleet.get('local_node') != head['id'] or not isinstance(fleet.get('peers'), dict):
        raise ValueError('协调端连接目录与引导节点不匹配')
    for node in nodes:
        if node['id'] != head['id'] and fleet['peers'].get(node['id']) != {'host': node['host'], 'user': node['user'], 'port': node.get('ssh_port', 22)}:
            raise ValueError('协调端实际连接与引导地址不同：' + node['id'])
    return status


def provision_controls(config, control, invoke=remote, discover_only=False):
    nodes, head = validate_control(config, control); roles = control['roles']

    def preflight():
        status = invoke(head, {'action': 'control_preflight'})
        return check_controller(status, nodes, head)

    before = preflight(); discovered = {}
    for node in nodes:
        role = next(role for role, node_id in roles.items() if node_id == node['id'])
        value = invoke(node, {'action': 'discover_control', 'node_id': node['id'], 'role': role, 'generation': control['generation']})
        policy = value.get('policy', {})
        if value.get('node_id') != node['id'] or policy.get('node_id') != node['id'] or policy.get('role') != role or policy.get('generation') != control['generation'] or policy.get('enabled') is not False:
            raise ValueError('控制发现的身份、角色或关闭状态未通过')
        discovered[node['id']] = value
    files, digest = control_source()
    if str(ROOT) not in sys.path:sys.path.insert(0,str(ROOT))
    from agents.download_control import validate_policy
    power=dict(enabled=False,helper_sha256=hashlib.sha256((ROOT/'agents/power_worker.py').read_bytes()).hexdigest())
    for node in nodes:
        options=node.get('downloads',{})
        if not isinstance(options,dict) or set(options)-{'roots','allowed_hosts','reserve_bytes'}:raise ValueError('下载引导只接受根、来源和空间保留配置')
        requested=options.get('roots',{})
        if not isinstance(requested,dict) or any(not isinstance(spec,dict) or set(spec)!={'path'} for spec in requested.values()) or (requested and node['kind']!='spark'):raise ValueError('下载根只支持明确的Spark独立私有目录')
        proposed=dict(enabled=False,roots={key:dict(spec,identity=dict(device=0,inode=0)) for key,spec in requested.items()},allowed_hosts=options.get('allowed_hosts',[]),reserve_bytes=options.get('reserve_bytes',8*1024**3),component_digest=digest)
        validate_policy(proposed)
        if requested:
            reply=invoke(node,dict(action='discover_download_roots',roots=requested));roots=reply.get('roots') if isinstance(reply,dict) else None
            if not isinstance(roots,dict) or set(roots)!=set(requested) or any(not isinstance(spec,dict) or set(spec)!={'path','identity'} or spec['path']!=requested[key]['path'] for key,spec in roots.items()):raise ValueError('下载目录发现范围或路径不符')
            proposed['roots']=roots;validate_policy(proposed)
        discovered[node['id']]['policy']['downloads']=proposed
        discovered[node['id']]['policy']['power']=dict(power)
    if discover_only: return {'stage': 'discovered', 'control_enabled': False, 'discoveries': discovered, 'preflight': before}
    installed = {}
    for node in nodes:
        bundle = {'version': '0.16.0', 'files': files, 'digest': digest, 'policy': discovered[node['id']]['policy']}
        receipt = invoke(node, {'action': 'install_control', 'bundle': bundle})
        if receipt.get('node_id') != node['id'] or receipt.get('control_enabled') is not False or receipt.get('digest') != digest or receipt.get('version') != bundle['version']:
            raise ValueError('控制组件安装身份或关闭状态未通过')
        installed[node['id']] = receipt
    public = invoke(head, {'action': 'control_key'})['public_key']; authorizations = {}
    for node in nodes:
        if node['id'] == head['id']: continue
        receipt = invoke(node, {'action': 'authorize_control', 'public_key': public})
        if receipt.get('restricted') is not True: raise ValueError('独立控制公钥授权未通过')
        authorizations[node['id']] = receipt
    configured = invoke(head, {'action': 'configure_control', 'control': control})
    if configured.get('configured') is not True or configured.get('enabled') is not False:
        raise ValueError('协调节点关闭状态配置未通过')
    after = preflight()
    return {'nodes': [node['id'] for node in nodes], 'digest': digest, 'control_enabled': False, 'discoveries': discovered,
            'installed': installed, 'authorizations': authorizations, 'control': control, 'before': before, 'after': after}


@contextmanager
def legacy_switch_lock(root):
    root = Path(root)
    if root.is_symlink(): raise ValueError('旧工具目录不能为符号链接')
    root = root.resolve(); runtime = root / 'runtime'; sources = {}
    for name in ('spark_modes.py', 'fleet_control.py'):
        path = root / name
        if path.is_symlink() or not path.is_file() or path.stat().st_uid != os.geteuid(): raise ValueError('旧控制器源码身份未通过')
        sources[name] = path.read_bytes()
    try: tree = ast.parse(sources['spark_modes.py'])
    except SyntaxError as exc: raise ValueError('旧控制器源码无法识别') from exc
    assignments = {node.targets[0].id: node.value for node in tree.body if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)}
    for name, expression in (('ROOT', 'Path(__file__).resolve().parent'), ('RUNTIME', "ROOT / 'runtime'"), ('LOCK', "RUNTIME / 'switch.lock'")):
        if name not in assignments or ast.dump(assignments[name]) != ast.dump(ast.parse(expression, mode='eval').body): raise ValueError('旧控制器锁布局不受支持')
    if runtime.is_symlink() or runtime.stat().st_uid != os.geteuid() or runtime.stat().st_mode & 0o077: raise ValueError('旧运行目录必须私有且归当前账号所有')
    path = runtime / 'switch.lock'; descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1: raise ValueError('旧切换锁身份无效')
        try: fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc: raise ValueError('旧驾驶舱仍有模式或维护操作，拒绝保护准备') from exc
        state = runtime / 'state.json'
        if state.exists():
            if state.is_symlink(): raise ValueError('旧操作记录不能为符号链接')
            value = json.loads(state.read_text()); pending = value.get('power_pending_until', 0)
            if value.get('status') not in ('completed', 'paused', 'rolled_back') or type(pending) not in (int, float) or not 0 <= pending <= time.time(): raise ValueError('旧操作未完成、待核查或仍有电源安排')
        yield {name: hashlib.sha256(source).hexdigest() for name, source in sources.items()}
        current = path.lstat()
        if path.is_symlink() or (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino): raise ValueError('旧切换锁发生外部替换')
    finally: os.close(descriptor)


def prepare_writers(config, control, legacy_root, invoke=remote, restore=False):
    with legacy_switch_lock(legacy_root) as legacy_sources:
        before = provision_controls(config, control, invoke, discover_only=True)
        _, digest = control_source(); receipts = {}
        for node in config['nodes']:
            if node['id'] not in control['roles'].values(): continue
            action = 'restore_writer' if restore else 'prepare_writer'
            request = {'action': action, 'node_id': node['id'], 'generation': control['generation']}
            if not restore: request['component_digest'] = digest
            receipt = invoke(node, request)
            if receipt.get('node_id') != node['id'] or receipt.get('generation') != control['generation'] or receipt.get('restored' if restore else 'prepared') is not True or (not restore and receipt.get('owner') != 'legacy'):
                raise ValueError('旧入口保护准备或撤销结果未确认：' + node['id'])
            receipts[node['id']] = receipt
        after = provision_controls(config, control, invoke, discover_only=True)
    return {'stage': 'writers-restored' if restore else 'writers-prepared', 'nodes': list(receipts), 'control_enabled': False,
            'owner': 'legacy', 'legacy_sources': legacy_sources, 'receipts': receipts, 'before': before, 'discoveries': after['discoveries']}


def transition_writers(config, control, legacy_root, expected_owner, owner, invoke=remote):
    if (expected_owner, owner) not in (('legacy', 'handoff'), ('manager', 'handoff'), ('handoff', 'manager'), ('handoff', 'legacy')):
        raise ValueError('多节点控制权必须显式经过双方禁止写入的交接阶段')
    nodes, head = validate_control(config, control)
    def preflight():
        status = check_controller(invoke(head, {'action': 'ownership_preflight', 'control': control}), nodes, head)
        actual = status.get('control')
        validate_control(config, actual)
        if dict(actual, runtime_probes=False, model_probes=False,downloads=False,power_maintenance=False,ingress_migration=False,completion_recovery=False) != dict(control, runtime_probes=False, model_probes=False,downloads=False,power_maintenance=False,ingress_migration=False,completion_recovery=False):
            raise ValueError('协调端实际控制配置未关闭或身份不匹配')
        return status
    with legacy_switch_lock(legacy_root) as legacy_sources:
        current = mac_guard.resume_owner_update(legacy_root, control['generation'], ('handoff', owner))
        if current['owner'] not in (expected_owner, owner, 'handoff'): raise ValueError('Mac入口与本次交接阶段不匹配')
        # 节点交接或回执失败后仍保留禁写，只有全部确认归还才解除。
        mac_guard.set_owner(legacy_root, control['generation'], 'handoff')
        before = preflight(); _, digest = control_source(); receipts = {}
        for node in nodes:
            result = invoke(node, {'action': 'check_writer_transition', 'node_id': node['id'], 'generation': control['generation'],
                'component_digest': digest, 'expected_owner': expected_owner, 'owner': owner})
            if result.get('node_id') != node['id'] or result.get('prepared') is not True or result.get('owner') not in (expected_owner, owner) or result.get('generation') != control['generation'] or type(result.get('enabled')) is not bool or result.get('component_digest') != digest or result.get('ready_for_owner') != owner:
                raise ValueError('节点尚未就绪，未开始交接：' + node['id'])
        for node in nodes:
            result = invoke(node, {'action': 'transition_writer', 'node_id': node['id'], 'generation': control['generation'],
                'component_digest': digest, 'expected_owner': expected_owner, 'owner': owner})
            if result.get('node_id') != node['id'] or result.get('prepared') is not True or result.get('owner') != owner or result.get('generation') != control['generation'] or result.get('enabled') is not (owner == 'manager') or result.get('component_digest') != digest:
                raise ValueError('节点交接未确认，请保持协调执行关闭：' + node['id'])
            receipts[node['id']] = result
        after = preflight()
        mac_guard.set_owner(legacy_root, control['generation'], owner)
    return {'stage': 'writers-' + owner, 'owner': owner, 'control_enabled': False, 'nodes': list(receipts),
            'legacy_sources': legacy_sources, 'receipts': receipts, 'before': before, 'after': after}


def prepare_mac_guard(config, control, legacy_root):
    validate_control(config, control)
    with legacy_switch_lock(legacy_root) as sources:
        result = mac_guard.prepare(legacy_root, control['generation'])
    return {'stage': 'mac-guard-prepared', 'owner': result['owner'], 'control_enabled': False, 'nodes': [], 'legacy_sources': sources}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--receipt', type=Path, required=True)
    parser.add_argument('--discover-only', action='store_true')
    parser.add_argument('--control-config', type=Path, help='显式安装关闭状态的独立控制组件；不启用模型管控')
    operations = parser.add_mutually_exclusive_group()
    operations.add_argument('--writer-operation', choices=('prepare', 'restore'), help='在旧工具切换锁内准备或撤销固定入口保护，不交接控制权')
    operations.add_argument('--writer-transition', choices=('handoff', 'manager', 'legacy'), help='交接节点控制权，保持协调执行关闭')
    operations.add_argument('--prepare-mac-guard', action='store_true', help='旧CLI和HTTP安装持久保护，要求旧进程已结束')
    parser.add_argument('--expected-owner', choices=('handoff', 'manager', 'legacy'), help='节点交接前预期归属；重试同一阶段保留原值')
    parser.add_argument('--legacy-root', type=Path, help='原Mac运行模式工具目录')
    args = parser.parse_args()
    if (args.writer_operation or args.writer_transition or args.prepare_mac_guard) and (not args.control_config or not args.legacy_root or args.discover_only): raise ValueError('保护准备/交接需要控制配置和旧工具目录，且不能同时只读发现')
    if bool(args.writer_transition) != bool(args.expected_owner): raise ValueError('交接必须指定原归属与目标归属')
    if args.legacy_root and not (args.writer_operation or args.writer_transition or args.prepare_mac_guard): raise ValueError('旧工具目录仅用于保护准备/交接')
    if args.config.is_symlink() or args.config.stat().st_uid != os.geteuid() or args.config.stat().st_mode & 0o077:
        raise ValueError('引导配置须归当前账号所有且权限为 0600')
    if args.receipt.is_symlink(): raise ValueError('回执路径不能为符号链接')
    config = json.loads(args.config.read_text())
    if args.control_config:
        if args.control_config.is_symlink() or args.control_config.stat().st_uid != os.geteuid() or args.control_config.stat().st_mode & 0o077:
            raise ValueError('控制引导配置须归当前账号所有且权限为 0600')
        control = json.loads(args.control_config.read_text())
        if args.prepare_mac_guard: receipt = prepare_mac_guard(config, control, args.legacy_root)
        elif args.writer_transition: receipt = transition_writers(config, control, args.legacy_root, args.expected_owner, args.writer_transition)
        elif args.writer_operation: receipt = prepare_writers(config, control, args.legacy_root, restore=args.writer_operation == 'restore')
        else: receipt = provision_controls(config, control, discover_only=args.discover_only)
    else:
        receipt = provision(config, discover_only=args.discover_only)
    args.receipt.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(args.receipt, 'w', opener=lambda path, flags: os.open(path, flags, 0o600)) as stream:
        json.dump(receipt, stream, ensure_ascii=False, indent=2)
    args.receipt.chmod(0o600)
    stage = receipt.get('stage', 'discovered' if args.discover_only else ('controls-provisioned-disabled' if args.control_config else 'provisioned'))
    print(json.dumps({'stage': stage, 'nodes': len(receipt.get('nodes', receipt.get('discoveries', {}))), 'receipt': str(args.receipt)}, ensure_ascii=False))


if __name__ == '__main__':
    main()
