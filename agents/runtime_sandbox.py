"""固定镜像的隔离包导入驱动；调用方须持有共享控制锁并提供写入权守卫。"""
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
import time
from contextlib import contextmanager
from pathlib import Path

from core.database import Database, canonical
from .model_runtime import DockerConnection, bounded_body, read_boot_id

PREFIX = 'SPARK_RUNTIME_PROBE_V1='
PACKAGES = ('vllm', 'torch', 'transformers', 'ray')
SCHEMA = '''CREATE TABLE IF NOT EXISTS runtime_probes(
 action_id TEXT PRIMARY KEY,request TEXT NOT NULL,container_id TEXT,candidate TEXT,result TEXT);'''
PROBE = '''import importlib,json,os,re,signal,sys
def expired(*args): os._exit(124)
signal.signal(signal.SIGALRM,expired); signal.alarm(180)
result={'python':'.'.join(map(str,sys.version_info[:3])),'torch_cuda':None,'packages':{}}
for name in ('vllm','torch','transformers','ray'):
 try:
  module=importlib.import_module(name)
  version=getattr(module,'__version__',None)
  version=version if isinstance(version,str) and re.fullmatch(r'[0-9][A-Za-z0-9.!+_-]{0,95}',version) else None
  path=getattr(module,'__file__',None)
  path=path if isinstance(path,str) and path.startswith('/') and len(path)<=512 and not any(ord(c)<32 for c in path) else None
  result['packages'][name]={'imported':True,'version':version,'module_file':path,'error':None}
  if name=='torch':
   cuda=getattr(getattr(module,'version',None),'cuda',None)
   result['torch_cuda']=cuda if isinstance(cuda,str) and re.fullmatch(r'[0-9]+(?:\\.[0-9]+){1,2}',cuda) else None
 except Exception as error:
  result['packages'][name]={'imported':False,'version':None,'module_file':None,'error':type(error).__name__}
print('SPARK_RUNTIME_PROBE_V1='+json.dumps(result,allow_nan=False),flush=True)
'''


def _matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def decode_probe_output(raw):
    if not isinstance(raw, bytes) or len(raw) > 65536: raise ValueError('隔离导入输出超过上限')
    data = bytearray(); offset = 0
    while offset < len(raw):
        header = raw[offset:offset+8]
        if len(header) != 8 or header[:4] != b'\x01\x00\x00\x00': raise ValueError('隔离导入输出帧无效')
        size = int.from_bytes(header[4:], 'big'); offset += 8
        if size > len(raw)-offset: raise ValueError('隔离导入输出帧不完整')
        data.extend(raw[offset:offset+size]); offset += size
    lines = [line[len(PREFIX):] for line in data.decode('utf-8').splitlines() if line.startswith(PREFIX)]
    if len(lines) != 1: raise ValueError('隔离导入缺少唯一固定回执')
    value = json.loads(lines[0])
    if not isinstance(value, dict) or set(value) != {'python', 'torch_cuda', 'packages'} or not _matches(r'3\.[0-9]+\.[0-9]+', value['python']) or value['torch_cuda'] is not None and not _matches(r'[0-9]+(?:\.[0-9]+){1,2}', value['torch_cuda']):
        raise ValueError('隔离导入解释器或CUDA声明无效')
    if not isinstance(value['packages'], dict) or set(value['packages']) != set(PACKAGES): raise ValueError('隔离导入包集合无效')
    for package in value['packages'].values():
        if not isinstance(package, dict) or set(package) != {'imported', 'version', 'module_file', 'error'} or type(package['imported']) is not bool:
            raise ValueError('隔离导入包回执无效')
        if package['imported']:
            path = package['module_file']
            if package['error'] is not None or package['version'] is not None and not _matches(r'[0-9][A-Za-z0-9.!+_-]{0,95}', package['version']) or path is not None and (not isinstance(path, str) or not path.startswith('/') or len(path) > 512 or any(ord(c) < 32 for c in path)):
                raise ValueError('隔离导入版本或包路径无效')
        elif package['version'] is not None or package['module_file'] is not None or not _matches(r'[A-Za-z_][A-Za-z0-9_]{0,79}', package['error']):
            raise ValueError('隔离导入失败只允许异常类型，不接收消息或环境')
    return value


class _DockerAPIError(ValueError):
    """完整错误响应仅留状态和摘要；不携带daemon消息，也不证明对象已清理。"""
    def __init__(self,method,path,status,raw):
        super().__init__('隔离Docker返回HTTP '+str(status))
        self.evidence={'version':1,'method':method,'path':path,'status':status,'body_bytes':len(raw),'body_sha256':hashlib.sha256(raw).hexdigest()}
        self.validate(self.evidence)

    @staticmethod
    def validate(value):
        if not isinstance(value,dict) or set(value)!={'version','method','path','status','body_bytes','body_sha256'} or type(value['version']) is not int or value['version']!=1:
            raise ValueError('Docker诊断摘要字段无效')
        if value['method'] not in ('GET','POST','DELETE') or not _matches(r'/[A-Za-z0-9_./?=&:-]{1,250}',value['path']) or type(value['status']) is not int or not 400<=value['status']<=599 or type(value['body_bytes']) is not int or not 1<=value['body_bytes']<=65536 or not _matches(r'[0-9a-f]{64}',value['body_sha256']):
            raise ValueError('Docker诊断摘要内容无效')


class _DockerAPI:
    """仅固定本机Unix socket和本驱动所需路径，不跟随重定向。"""
    def __init__(self, connection_factory=DockerConnection, clock=time.monotonic):
        self.connection_factory, self.clock = connection_factory, clock

    def request(self, method, path, body=None, timeout=30):
        container = r'(?:[0-9a-f]{64}|spark-manager-runtime-[0-9a-f]{32})'
        allowed = {'GET': [r'/images/sha256:[0-9a-f]{64}/json', '/containers/' + container + '/json',
                           r'/containers/[0-9a-f]{64}/logs\?stdout=1&stderr=0&tail=all'],
                   'POST': [r'/containers/create\?name=spark-manager-runtime-[0-9a-f]{32}',
                            r'/containers/[0-9a-f]{64}/start', r'/containers/[0-9a-f]{64}/wait\?condition=not-running'],
                   'DELETE': [r'/containers/[0-9a-f]{64}\?force=1&v=0']}
        if not any(_matches(pattern, path) for pattern in allowed.get(method, [])) or body is not None and not path.startswith('/containers/create?'):
            raise ValueError('隔离驱动只允许固定Docker路径')
        deadline = self.clock()+timeout; connection = self.connection_factory(timeout=timeout); response = None
        try:
            encoded = canonical(body).encode() if body is not None else None
            connection.request(method, path, body=encoded, headers={'Content-Type': 'application/json'})
            transport = connection.sock; response = connection.getresponse()
            if response.status == 404 and method in ('GET', 'DELETE'): return None
            expected = 201 if path.startswith('/containers/create?') else 204 if method == 'DELETE' or path.endswith('/start') else 200
            if response.status != expected:
                if type(response.status) is not int or not 400<=response.status<=599: raise ValueError('隔离Docker请求未确认')
                raw=bounded_body(response,transport,65536,deadline,self.clock)
                if getattr(response,'length',None) not in (None,0): raise ValueError('隔离Docker错误响应不完整')
                error=json.loads(raw)
                if not isinstance(error,dict) or set(error)!={'message'} or not isinstance(error['message'],str): raise ValueError('隔离Docker错误响应无效')
                raise _DockerAPIError(method,path,response.status,raw)
            raw = bounded_body(response, transport, 65536 if '/logs?' in path else 2*1024*1024, deadline, self.clock)
            if expected == 204: return None
            if '/logs?' in path: return raw
            def invalid(value): raise ValueError('隔离Docker回执包含非有限数值')
            result = json.loads(raw, parse_constant=invalid)
            if not isinstance(result, dict): raise ValueError('隔离Docker回执不是对象')
            return result
        finally:
            if response is not None: response.close()
            connection.close()


def require_settled(root):
    """调用方须持共享操作锁；未知隔离对象未清理时禁止新增负载。"""
    root=Path(root)
    if not root.exists() and not root.is_symlink(): return
    info=root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid!=os.geteuid() or info.st_mode&0o077: raise ValueError('隔离动作目录身份无效')
    path=root/'runtime.sqlite'
    if not path.exists() and not path.is_symlink(): return
    info=path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_mode&0o077 or info.st_nlink!=1: raise ValueError('隔离动作主记录身份无效')
    try:
        with sqlite3.connect(path.absolute().as_uri()+'?mode=ro',uri=True,timeout=1) as db:
            table=db.execute("SELECT type FROM sqlite_master WHERE lower(name)='runtime_probes'").fetchone()
            if table is None or table[0]!='table':raise ValueError('隔离动作主记录表缺失或类型无效')
            for row in db.execute('SELECT result FROM runtime_probes'):
                value=json.loads(row[0]) if row[0] else None
                if not isinstance(value,dict) or value.get('status') not in ('succeeded','failed') or value.get('cleanup_confirmed') is not True:
                    raise ValueError('隔离动作清理未确认，禁止新增负载')
    except (sqlite3.Error,TypeError,json.JSONDecodeError) as error: raise ValueError('隔离动作主记录无法核对，禁止新增负载') from error


class RuntimeImageProbe:
    def __init__(self, root, *, images, guard, api=None, boot_reader=read_boot_id):
        if not isinstance(images, (list, tuple, set)) or not images or not all(_matches(r'sha256:[0-9a-f]{64}', image) for image in images) or not callable(guard):
            raise ValueError('隔离驱动需要已登记镜像及显式控制权守卫')
        self.root, self.images, self.guard = Path(root), set(images), guard
        self.api, self.boot_reader = api if api is not None else _DockerAPI(), boot_reader

    @contextmanager
    def _locked(self):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.root.stat()
        if self.root.is_symlink() or not self.root.is_dir() or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError('隔离动作目录必须私有且归当前用户所有')
        descriptor = os.open(self.root/'runtime.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1: raise ValueError('隔离动作锁权限无效')
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield Database(self.root/'runtime.sqlite', SCHEMA)
        finally: os.close(descriptor)

    def _check(self, boot):
        if self.guard() is not True or self.boot_reader() != boot: raise ValueError('隔离动作控制权或节点启动身份已变化')

    @staticmethod
    def _body(action_id, image, boot):
        body = {'Image': image, 'Entrypoint': ['python3'], 'Cmd': ['-I', '-B', '-c', PROBE], 'User': '65534:65534', 'Tty': False,
                'WorkingDir': '/tmp', 'Healthcheck': {'Test': ['NONE']}, 'Labels': {'local.sparkmanager.action': action_id},
                'Env': ['NVIDIA_VISIBLE_DEVICES=void', 'HF_HUB_OFFLINE=1', 'TRANSFORMERS_OFFLINE=1', 'HF_HOME=/tmp/hf', 'HOME=/tmp'],
                'HostConfig': {'NetworkMode': 'none', 'Runtime': 'runc', 'IpcMode': 'private', 'PidMode': '', 'UTSMode': '', 'CgroupnsMode': 'private', 'ReadonlyRootfs': True, 'CapDrop': ['ALL'],
                    'SecurityOpt': ['no-new-privileges:true'], 'Privileged': False, 'Memory': 4*1024**3, 'MemorySwap': 4*1024**3,
                    'NanoCpus': 2_000_000_000, 'PidsLimit': 256, 'Devices': [], 'DeviceRequests': [], 'Binds': [], 'Mounts': [],
                    'Tmpfs': {'/tmp': 'rw,nosuid,nodev,size=536870912,mode=1777'}, 'RestartPolicy': {'Name': 'no'}, 'AutoRemove': False,
                    'LogConfig': {'Type': 'json-file', 'Config': {'max-size': '1m', 'max-file': '1'}}}}
        body['Labels']['local.sparkmanager.fingerprint'] = hashlib.sha256(canonical({'boot': boot, 'body': body}).encode()).hexdigest()
        return body

    @staticmethod
    def _save(store, action_id, field, value):
        if field not in ('container_id', 'candidate', 'result'): raise ValueError('隔离动作记录字段无效')
        with store.connect(write=True) as db:
            db.execute('UPDATE runtime_probes SET '+field+'=? WHERE action_id=?', (value if field == 'container_id' else canonical(value), action_id))

    @staticmethod
    def _owned(value, body, name, container_id=None):
        if not isinstance(value, dict) or not _matches(r'[0-9a-f]{64}', value.get('Id')) or container_id is not None and value['Id'] != container_id or value.get('Name') != '/'+name or value.get('Image') != body['Image']:
            raise ValueError('隔离容器身份不符，不操作该对象')
        config, host = value.get('Config'), value.get('HostConfig')
        if not isinstance(config, dict) or not isinstance(host, dict): raise ValueError('隔离容器配置未确认')
        for key in ('Entrypoint', 'Cmd', 'User', 'Tty', 'WorkingDir'):
            if canonical(config.get(key)) != canonical(body[key]): raise ValueError('隔离容器入口或运行配置变化')
        if config.get('Healthcheck', {}).get('Test') != ['NONE'] or any(config.get('Labels', {}).get(key) != expected for key, expected in body['Labels'].items()):
            raise ValueError('隔离容器固定标记或健康检查变化')
        for entry in body['Env']:
            key = entry.split('=', 1)[0]
            if [value for value in config.get('Env', []) if value.startswith(key+'=')] != [entry]: raise ValueError('隔离容器环境保护变化')
        for key, expected in body['HostConfig'].items():
            actual = host.get(key)
            if key in ('Binds', 'Mounts', 'Devices', 'DeviceRequests') and actual is None: actual = []
            if key == 'RestartPolicy' and isinstance(actual, dict) and actual.get('Name') == 'no' and actual.get('MaximumRetryCount', 0) == 0: actual = {'Name': 'no'}
            if key == 'SecurityOpt' and actual in (['no-new-privileges'], ['no-new-privileges=true']): actual = ['no-new-privileges:true']
            if canonical(actual) != canonical(expected): raise ValueError('隔离容器资源或权限保护变化')
        if not isinstance(value.get('Mounts'), list) or any(mount.get('Type') != 'tmpfs' or mount.get('Destination') != '/tmp' or mount.get('Source') not in ('', None) for mount in value['Mounts']):
            raise ValueError('隔离容器出现非预期挂载')
        return value['Id']

    def _cleanup(self, store, action_id, body, name, boot, container_id):
        try:
            self._check(boot)
            value = self.api.request('GET', '/containers/'+(container_id or name)+'/json')
            if value is None: return container_id is not None, container_id
            found = self._owned(value, body, name, container_id)
            if container_id is None: self._save(store, action_id, 'container_id', found)
            self._check(boot)
            try: self.api.request('DELETE', '/containers/'+found+'?force=1&v=0')
            except Exception: pass
            self._check(boot)
            return self.api.request('GET', '/containers/'+found+'/json') is None, found
        except Exception:
            return False, container_id

    def run(self, action_id, image_id, expected_boot):
        return self._run(action_id, image_id, expected_boot, recover_only=False)

    def record_exists(self, action_id):
        if not _matches(r'[0-9a-f]{32}', action_id): raise ValueError('隔离动作编号无效')
        with self._locked() as store, store.connect() as db:
            return db.execute('SELECT 1 FROM runtime_probes WHERE action_id=?', (action_id,)).fetchone() is not None

    def recover(self, action_id, image_id, expected_boot):
        return self._run(action_id, image_id, expected_boot, recover_only=True)

    def _run(self, action_id, image_id, expected_boot, *, recover_only):
        if not _matches(r'[0-9a-f]{32}', action_id) or image_id not in self.images or not _matches(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', expected_boot):
            raise ValueError('隔离动作、固定镜像或启动身份无效')
        name = 'spark-manager-runtime-'+action_id; body = self._body(action_id, image_id, expected_boot)
        request = canonical({'image_id': image_id, 'expected_boot': expected_boot, 'fingerprint': body['Labels']['local.sparkmanager.fingerprint']})
        with self._locked() as store:
            with store.connect() as db: row = db.execute('SELECT * FROM runtime_probes WHERE action_id=?', (action_id,)).fetchone()
            if row is not None:
                if row['request'] != request: raise ValueError('隔离动作编号已被不同参数使用')
                if row['result'] is not None:
                    previous = json.loads(row['result'])
                    if previous['status'] != 'needs_attention': return previous
                container_id = row['container_id']; candidate = json.loads(row['candidate']) if row['candidate'] else {'status': 'failed', 'reason': 'interrupted'}
            else:
                if recover_only: raise ValueError('原隔离动作主记录不存在，恢复不能创建新容器')
                self._check(expected_boot)
                image = self.api.request('GET', '/images/'+image_id+'/json')
                if not isinstance(image, dict) or image.get('Id') != image_id or image.get('Os') != 'linux' or image.get('Architecture') != 'arm64' or image.get('Config', {}).get('Volumes'):
                    raise ValueError('隔离镜像身份、平台或声明卷未通过')
                if self.api.request('GET', '/containers/'+name+'/json') is not None: raise ValueError('容器已存在但没有原隔离意图，拒绝接管')
                self._check(expected_boot)
                with store.connect(write=True) as db: db.execute('INSERT INTO runtime_probes VALUES (?,?,NULL,NULL,NULL)', (action_id, request))
                container_id = None; candidate = {'status': 'failed', 'reason': 'probe_unconfirmed'}
                try:
                    self._check(expected_boot)
                    response = self.api.request('POST', '/containers/create?name='+name, body)
                    if not isinstance(response, dict) or not _matches(r'[0-9a-f]{64}', response.get('Id')): raise ValueError('隔离容器创建身份未确认')
                    container_id = response['Id']; self._save(store, action_id, 'container_id', container_id)
                    if response.get('Warnings') not in (None, []): raise ValueError('Docker未确认隔离资源条件，拒绝启动')
                    self._owned(self.api.request('GET', '/containers/'+container_id+'/json'), body, name, container_id)
                    self._check(expected_boot); self.api.request('POST', '/containers/'+container_id+'/start')
                    stopped = self.api.request('POST', '/containers/'+container_id+'/wait?condition=not-running', timeout=200)
                    self._check(expected_boot)
                    observed = self.api.request('GET', '/containers/'+container_id+'/json'); self._owned(observed, body, name, container_id)
                    if not isinstance(stopped, dict) or type(stopped.get('StatusCode')) is not int or stopped['StatusCode'] != 0 or stopped.get('Error') or observed.get('State', {}).get('Running') is not False or type(observed.get('State', {}).get('ExitCode')) is not int or observed['State']['ExitCode'] != 0:
                        raise ValueError('隔离导入进程未成功结束')
                    payload = decode_probe_output(self.api.request('GET', '/containers/'+container_id+'/logs?stdout=1&stderr=0&tail=all'))
                    complete = all(payload['packages'][key]['imported'] and payload['packages'][key]['version'] and payload['packages'][key]['module_file'] for key in PACKAGES) and payload['torch_cuda'] is not None
                    candidate = dict(payload, status='succeeded' if complete else 'failed', reason=None if complete else 'imports_incomplete')
                except Exception:
                    candidate = {'status': 'failed', 'reason': 'probe_unconfirmed'}
                try: self._save(store, action_id, 'candidate', candidate)
                finally: cleaned, container_id = self._cleanup(store, action_id, body, name, expected_boot, container_id)
                if not cleaned:
                    result = dict(candidate, status='needs_attention', reason='cleanup_unconfirmed')
                else: result = dict(candidate)
                result.update(version=1, origin='isolated_image_imports', action_id=action_id, image_id=image_id, boot_id=expected_boot, container_id=container_id,
                              cleanup_confirmed=cleaned, model_loaded=False, deployment_verified=False, deployable=False)
                self._save(store, action_id, 'result', result)
                return result
            cleaned, container_id = self._cleanup(store, action_id, body, name, expected_boot, container_id)
            result = dict(candidate, status=candidate['status'] if cleaned else 'needs_attention', reason=candidate.get('reason') if cleaned else 'cleanup_unconfirmed',
                          version=1, origin='isolated_image_imports', action_id=action_id, image_id=image_id, boot_id=expected_boot, container_id=container_id,
                          cleanup_confirmed=cleaned, model_loaded=False, deployment_verified=False, deployable=False)
            self._save(store, action_id, 'result', result)
            return result
