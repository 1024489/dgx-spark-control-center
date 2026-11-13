"""SSH 强制命令使用的只读节点入口，不提供任何服务写操作。"""
import hashlib
import http.client
import json
import math
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from .readonly_probe import service_probe
from .model_inventory import collect as collect_inventory
from .model_runtime import collect as collect_runtime, read_docker_json
from .storage_inventory import collect as collect_storage, validate_roots
from .system_inventory import collect as collect_system
from .weight_files import anchor, build_manifest, canonical, hash_busy, _hash_weight_file as hash_weight_file, reader_lease, hash_request, settle_request


def number(value):
    return value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None


class ReadOnlyNode:
    def __init__(self, policy, runner=subprocess.run):
        required={'version', 'node_id', 'kind', 'legacy_root', 'files', 'observers'}
        if not isinstance(policy, dict) or not required<=set(policy)<=required|{'storage_roots'}:
            raise ValueError('节点采样策略字段无效')
        if not isinstance(policy['node_id'], str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', policy['node_id']):
            raise ValueError('节点身份无效')
        if type(policy['version']) is not int or policy['version'] != 1 or policy['kind'] not in ('spark', 'dify'):
            raise ValueError('节点采样策略版本或类型无效')
        root = policy['legacy_root']
        if not isinstance(root, str) or not Path(root).is_absolute() or any(ord(c) < 32 for c in root):
            raise ValueError('固定入口目录无效')
        required = {'remote_agent.py', 'resources.py', 'production_routes.py', 'power_control.py'} if policy['kind'] == 'spark' else {'dify_agent.py'}
        files = policy['files']
        if not isinstance(files, dict) or not required <= set(files) or not all(isinstance(k, str) and re.fullmatch(r'[a-z_]+\.py', k) and isinstance(v, str) and re.fullmatch(r'[0-9a-f]{64}', v) for k, v in files.items()):
            raise ValueError('固定入口源码身份无效')
        if not isinstance(policy['observers'], dict):
            raise ValueError('只读观察对象无效')
        for binding, observer in policy['observers'].items():
            if not isinstance(binding, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', binding):
                raise ValueError('观察绑定无效')
            if not isinstance(observer, dict) or set(observer) != {'container', 'identity', 'probe'}:
                raise ValueError('观察对象字段无效')
            if not isinstance(observer['container'], str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', observer['container']):
                raise ValueError('容器观察名称无效')
            if not isinstance(observer['identity'], dict) or set(observer['identity']) != {'id', 'image', 'config_sha256'}:
                raise ValueError('容器观察身份无效')
            probe = observer['probe']
            if not isinstance(probe, dict) or set(probe) != {'port', 'path'} or type(probe['port']) is not int or not 1 <= probe['port'] <= 65535 or probe['path'] not in ('/health', '/metrics'):
                raise ValueError('容器观察探针无效')
        validate_roots(policy.get('storage_roots',{}))
        self.policy, self.root, self.runner = policy, Path(root), runner

    def invoke(self, args):
        result = self.runner(args, capture_output=True, text=True, timeout=25)
        if result.returncode or len(result.stdout.encode()) > 4 * 1024 * 1024:
            raise ValueError('固定只读入口未返回有效状态')
        value = json.loads(result.stdout)
        if not isinstance(value, (dict, list)):
            raise ValueError('固定只读入口返回格式无效')
        return value

    def check_pins(self):
        for name, digest in self.policy['files'].items():
            if (self.root / name).is_symlink() or hashlib.sha256((self.root / name).read_bytes()).hexdigest() != digest:
                raise ValueError('固定入口源码身份有变化，停止自动采样')

    def inventory(self):
        self.check_pins()
        return collect_inventory(self.policy, runner=self.runner)

    def weight_asset(self, params, *, runner=None):
        binding = params['binding']
        if not isinstance(binding, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}', binding): raise ValueError('权重服务绑定无效')
        value = collect_inventory(self.policy, runner=self.runner if runner is None else runner, binding=binding)
        if len(value['assets']) != 1: raise ValueError('节点未提供登记模型来源')
        asset = next(iter(value['assets'].values()))
        if canonical(anchor(asset)[2]) != canonical(params['expected']): raise ValueError('模型来源身份已变化')
        return asset

    def runtime(self, params):
        if self.policy['kind'] != 'spark' or set(params) != {'binding', 'expected'}:
            raise ValueError('运行时查询只允许登记Spark模型来源')
        deadline=time.monotonic()+24
        def inspect(args, **kwargs):
            if len(args) != 3 or args[:2] != ['docker', 'inspect']: raise ValueError('运行时只允许固定本机容器检查')
            value=read_docker_json('container',args[2],deadline=min(deadline,time.monotonic()+kwargs['timeout']))
            return subprocess.CompletedProcess(args,0,json.dumps([value]),'')
        with reader_lease(Path.home()):
            self.check_pins(); asset=self.weight_asset(params,runner=inspect)
            evidence=collect_runtime(asset)
            self.check_pins(); self.weight_asset(params,runner=inspect)
            if canonical(evidence['source']) != canonical(params['expected']): raise ValueError('运行时证据与登记来源不符')
            return {'node_id':self.policy['node_id'],'online':True,'observed_at':time.time(),'runtime':evidence}

    def weights(self, method, params):
        state = Path.home()/'.local/state/sparkmanager-node'
        base = {'node_id': self.policy['node_id'], 'online': True, 'observed_at': time.time()}
        if method == 'weights.busy':
            self.check_pins()
            if params != {}: raise ValueError('权重读取状态不接受参数')
            return dict(base, busy=hash_busy(state))
        if method == 'weights.settle':
            self.check_pins()
            if set(params) != {'request_id'}: raise ValueError('权重关闭确认字段无效')
            return dict(base, busy=settle_request(state, params['request_id']))
        required = {'binding', 'expected'} | ({'manifest_sha256', 'file_index', 'request_id'} if method == 'weights.hash_file' else set())
        if not isinstance(params, dict) or set(params) != required: raise ValueError('权重查询字段无效')
        if method == 'weights.manifest':
            self.check_pins()
            return dict(base, manifest=build_manifest(self.weight_asset(params)))
        with hash_request(state, params['request_id']), reader_lease(Path.home()):
            self.check_pins(); asset = self.weight_asset(params)
            result = hash_weight_file(asset, params['manifest_sha256'], params['file_index'])
            self.check_pins(); self.weight_asset(params)
            return dict(base, hash=result)

    def status(self):
        self.check_pins()
        is_spark = self.policy['kind'] == 'spark'
        script, operation = ('remote_agent.py', 'status') if is_spark else ('dify_agent.py', 'state')
        data = self.invoke([sys.executable, '-B', str(self.root / script), operation])
        if not isinstance(data, dict) or 'error' in data:
            raise ValueError('既有固定入口状态未通过')
        if not is_spark:
            if type(data.get('blocked')) is not bool or not isinstance(data.get('boot_id'), str) or not data['boot_id'] or any(type(data.get(k)) is not int or data[k] < 0 for k in ('active_workflows', 'db_running')):
                raise ValueError('业务入口状态不完整')
            return {'node_id': self.policy['node_id'], 'online': True, 'observed_at': time.time(), 'services': {},
                    'guard': {k: data[k] for k in ('blocked', 'boot_id', 'active_workflows', 'db_running')}}
        containers = data.get('containers', {})
        engines = data.get('engines')
        if not isinstance(containers, dict) or not isinstance(engines, dict) or not isinstance(data.get('memory'), dict):
            raise ValueError('节点状态结构不完整')
        matched = data.get('files_match') is True and bool(containers) and all(isinstance(c, dict) and c.get('identity_matches') is True for c in containers.values())
        services = {}
        # 分布式从节点未必有 HTTP 引擎端口；单独记录容器参与状态，整体就绪仍须主节点探针通过。
        for name, container in containers.items():
            known = matched and type(container.get('running')) is bool
            running = container.get('running') is True
            services['container.' + name] = {'state': ('running' if running else 'stopped') if known else 'unknown',
                                             'ready': known and running}
        for key, engine in engines.items():
            if not isinstance(engine, dict) or type(engine.get('running')) is not bool or type(engine.get('ready')) is not bool:
                raise ValueError('引擎状态结构无效，不能判断已停止或就绪')
            running = engine.get('running') is True
            counts = {k: number(engine.get(k)) for k in ('num_requests_running', 'num_requests_waiting')}
            models = engine.get('models') or []
            model = {k: models[0].get(k) for k in ('id', 'max_model_len')} if models and isinstance(models[0], dict) else None
            services[key] = dict(counts, state=('running' if running else 'stopped') if matched else 'unknown',
                                 ready=matched and engine.get('ready') is True and all(v is not None for v in counts.values()), model=model)
        video = data.get('video')
        if isinstance(video, dict):
            known = video.get('service_state') in ('active', 'inactive') and not video.get('error')
            active = video.get('active') is True
            services['video'] = {'state': ('running' if active else 'stopped') if known and matched else 'unknown',
                                 'ready': known and matched and active and video.get('gate_loaded') is True,
                                 'running': number(video.get('running')), 'waiting': number(video.get('waiting'))}
        route = data.get('route')
        if isinstance(route, dict):
            known = matched and route.get('verified') is True and route.get('mode') in ('head', 'production')
            services['route'] = {'state': ('running' if route.get('mode') == 'production' else 'stopped') if known else 'unknown', 'ready': known}
        for key, observer in self.policy['observers'].items():
            if key in services: raise ValueError('观察绑定不能覆盖既有节点状态')
            info = self.invoke(['docker', 'inspect', observer['container']])
            if not isinstance(info, list) or len(info) != 1: raise ValueError('容器观察返回格式无效')
            item = info[0]
            identity = {'id': item['Id'], 'image': item['Image'], 'config_sha256': hashlib.sha256(json.dumps([item['Config'], item['HostConfig']], sort_keys=True).encode()).hexdigest()}
            valid = identity == observer['identity']
            running = item['State']['Running'] is True
            probe = service_probe(dict(observer['probe'], name=key)) if running and valid else {}
            ready = probe.get('healthy') is True
            if observer['probe']['path'] == '/metrics':
                ready = ready and all(number(probe.get(k)) is not None for k in ('num_requests_running', 'num_requests_waiting'))
            services[key] = {'state': ('running' if running else 'stopped') if valid else 'unknown', 'ready': valid and running and ready}
        return {'node_id': self.policy['node_id'], 'online': True, 'observed_at': time.time(), 'memory': data.get('memory', {}), 'resources': data.get('resources', {}),
                'services': services, 'guard': {'gates': data.get('gates'), 'video': data.get('video'), 'route': data.get('route')},
                'identity_matches': matched}

    def handle(self, request):
        try:
            if not isinstance(request, dict) or set(request) != {'version', 'method', 'params'} or type(request['version']) is not int or request['version'] != 1 or request['method'] not in ('status', 'inventory', 'storage.inventory', 'system.inventory', 'model.runtime', 'weights.manifest', 'weights.hash_file', 'weights.busy', 'weights.settle') or not isinstance(request['params'], dict):
                raise ValueError('此固定入口只允许已定义的只读查询')
            if request['method'] == 'model.runtime':
                return {'version':1,'ok':True,'result':self.runtime(request['params'])}
            if request['method'].startswith('weights.'):
                return {'version': 1, 'ok': True, 'result': self.weights(request['method'], request['params'])}
            if request['params'] != {}: raise ValueError('固定状态查询不接受参数')
            if request['method']=='system.inventory':
                if self.policy['kind']!='spark': raise ValueError('系统版本采集只支持登记Spark')
                with reader_lease(Path.home()):
                    self.check_pins();value=collect_system();self.check_pins()
                return {'version':1,'ok':True,'result':dict(node_id=self.policy['node_id'],online=True,observed_at=time.time(),system=value)}
            if request['method']=='storage.inventory':
                with reader_lease(Path.home()):
                    self.check_pins();value=collect_storage(self.policy);self.check_pins()
                return {'version':1,'ok':True,'result':dict(node_id=self.policy['node_id'],online=True,observed_at=time.time(),storage=value)}
            return {'version': 1, 'ok': True, 'result': self.inventory() if request['method'] == 'inventory' else self.status()}
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, http.client.HTTPException):
            return {'version': 1, 'ok': False, 'error': {'code': 'readonly_status_failed', 'message': '只读请求、源码身份或节点状态未通过校验'}}


def main():
    try:
        path = Path.home() / '.local/state/sparkmanager-node/policy.json'
        if path.is_symlink() or path.stat().st_uid != os.geteuid() or path.stat().st_mode & 0o077:
            raise ValueError('节点采样策略权限无效')
        policy = json.loads(path.read_text())
        raw = sys.stdin.buffer.read(1024 * 1024 + 1)
        if not raw or len(raw) > 1024 * 1024: raise ValueError('节点请求超限')
        result = ReadOnlyNode(policy).handle(json.loads(raw))
    except (OSError, ValueError):
        result = {'version': 1, 'ok': False, 'error': {'code': 'unavailable', 'message': '节点只读入口未配置或请求无效'}}
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))


if __name__ == '__main__':
    main()
