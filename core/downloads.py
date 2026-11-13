"""下载来源与完整清单指纹；不操作设备或把文件标记成可部署。"""
import hashlib
import json
import math
import re
from pathlib import PurePosixPath
from urllib.parse import urlsplit

from .database import canonical

MAX_INTEGER=2**63-1
MAX_MANIFEST_BYTES=512*1024
MAX_DOWNLOAD_RECEIPT_BYTES=2*1024*1024


def _receipt_budget(document,total,paths):
    directories={''}
    for name in paths:directories.update(str(parent) for parent in PurePosixPath(name).parents if str(parent)!='.')
    largest=[MAX_INTEGER]*5
    projected=dict(schema_version=1,task_id='0'*32,manifest_sha256='0'*64,source_revision=document['source_revision'],payload_path='/'+'x'*(4*4096)+'/download-'+('0'*32)+'/payload',total_bytes=total,
        files=[{key:file[key] for key in ('path','size','sha256')}|{'identity':largest} for file in document['files']],directories={name:largest for name in directories},download_verified=True,deployable=False)
    if len(canonical(projected).encode())>MAX_DOWNLOAD_RECEIPT_BYTES:raise ValueError('下载清单展开后的完整回执超过协议预算')


def validate_download_policy(value):
    if not isinstance(value,dict) or set(value)!={'enabled','roots','allowed_hosts','reserve_bytes','component_digest'} or type(value['enabled']) is not bool or type(value['reserve_bytes']) is not int or not 1024**3<=value['reserve_bytes']<=MAX_INTEGER or not isinstance(value['component_digest'],str) or not re.fullmatch(r'[0-9a-f]{64}',value['component_digest']):raise ValueError('独立下载策略格式无效')
    roots=value['roots']
    if not isinstance(roots,dict) or len(roots)>16:raise ValueError('下载根登记数量无效')
    if roots or value['allowed_hosts']:download_hosts(value['allowed_hosts'])
    elif value['allowed_hosts']!=[]:raise ValueError('下载来源必须为明确列表')
    for key,spec in roots.items():
        if not isinstance(key,str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}',key) or not isinstance(spec,dict) or set(spec)!={'path','identity'}:raise ValueError('下载根字段无效')
        path=spec['path'];info=spec['identity']
        if not isinstance(path,str) or not 1<len(path)<=4096 or not path.startswith('/') or str(PurePosixPath(path))!=path or '..' in PurePosixPath(path).parts or any(ord(c)<32 or ord(c)==127 for c in path) or not isinstance(info,dict) or set(info)!={'device','inode'} or any(type(v) is not int or v<0 for v in info.values()):raise ValueError('下载根路径或身份无效')
    paths=[PurePosixPath(spec['path']) for spec in roots.values()]
    if any(a.is_relative_to(b) or b.is_relative_to(a) for i,a in enumerate(paths) for b in paths[i+1:]):raise ValueError('下载根不能重叠')


def _file_identity(value,device,size=None):
    if not isinstance(value,list) or len(value)!=5 or any(type(v) is not int or not 0<=v<=MAX_INTEGER for v in value) or value[0]!=device or value[1]==0 or (size is not None and value[2]!=size):raise ValueError('下载回执文件或目录身份无效')


def validate_download_receipt(value,spec):
    request=spec['request'];manifest=validate_download_manifest(request['manifest'],allowed_hosts=spec['allowed_hosts']);root=spec['root']
    keys={'schema_version','task_id','manifest_sha256','source_revision','payload_path','total_bytes','files','directories','download_verified','deployable'}
    if not isinstance(value,dict) or set(value)!=keys or type(value['schema_version']) is not int or value['schema_version']!=1 or value['task_id']!=request['task_id'] or value['manifest_sha256']!=manifest['manifest_sha256'] or value['source_revision']!=manifest['document']['source_revision'] or type(value['total_bytes']) is not int or value['total_bytes']!=manifest['total_bytes'] or value['download_verified'] is not True or value['deployable'] is not False:raise ValueError('下载完整候选回执身份或结论不符')
    if value['payload_path']!=root['path']+'/download-'+request['task_id']+'/payload':raise ValueError('下载候选路径超出原任务根')
    if not isinstance(value['files'],list) or len(value['files'])!=manifest['file_count']:raise ValueError('下载最终文件集合不完整')
    directories={''}
    for actual,expected in zip(value['files'],manifest['document']['files']):
        if not isinstance(actual,dict) or set(actual)!={'path','size','sha256','identity'} or any(actual[k]!=expected[k] for k in ('path','size','sha256')) or type(actual['size']) is not int:raise ValueError('下载最终文件与原清单不符')
        _file_identity(actual['identity'],root['identity']['device'],expected['size'])
        directories.update(str(parent) for parent in PurePosixPath(expected['path']).parents if str(parent)!='.')
    if not isinstance(value['directories'],dict) or set(value['directories'])!=directories:raise ValueError('下载最终目录集合不完整')
    seen=set()
    for info in [item['identity'] for item in value['files']]+list(value['directories'].values()):
        _file_identity(info,root['identity']['device'])
        if tuple(info[:2]) in seen:raise ValueError('下载回执文件或目录身份重复')
        seen.add(tuple(info[:2]))
    if len(canonical(value).encode())>MAX_DOWNLOAD_RECEIPT_BYTES:raise ValueError('下载完整回执超过协议预算')
    return json.loads(canonical(value))


def validate_download_report(value,spec,*,verification=False):
    request=spec['request'];manifest=validate_download_manifest(request['manifest'],allowed_hosts=spec['allowed_hosts'])
    common={'schema_version','node_id','generation','task_id','action_id','request_sha256','manifest_sha256','receipt'}
    required=common|{'report_revision'}|({'boot_id','verified_at'} if verification else {'root_id','state','committed_bytes','total_bytes','initialized','reason','updated_at'})
    if not isinstance(value,dict) or set(value)!=required or type(value['schema_version']) is not int or value['schema_version']!=1 or any(value[key]!=request[key] for key in ('node_id','generation','task_id','action_id','manifest_sha256')) or value['request_sha256']!=spec['request_sha256']:raise ValueError('下载节点回执与原请求身份不符')
    stamp=value['verified_at'] if verification else value['updated_at']
    if type(value['report_revision']) is not int or not 1<=value['report_revision']<=MAX_INTEGER:raise ValueError('下载报告持久修订无效')
    if type(stamp) not in (int,float) or not math.isfinite(stamp) or not 0<=stamp<=MAX_INTEGER:raise ValueError('下载回执时间无效')
    if verification:
        if value['boot_id']!=spec['expected_boot']:raise ValueError('下载核验节点启动身份变化')
        validate_download_receipt(value['receipt'],spec)
    else:
        states={'creating','running','paused','needs_attention','cancelled','succeeded'};reasons={'network_or_source_unconfirmed','authority_or_integrity_unconfirmed','insufficient_space','pause_requested','cancel_requested'}
        if value['root_id']!=request['root_id'] or not isinstance(value['state'],str) or value['state'] not in states or type(value['committed_bytes']) is not int or type(value['total_bytes']) is not int or value['total_bytes']!=manifest['total_bytes'] or not 0<=value['committed_bytes']<=value['total_bytes'] or type(value['initialized']) is not bool or (not value['initialized'] and value['committed_bytes']!=0):raise ValueError('下载状态、偏移或总量无效')
        if value['state']=='succeeded':
            if not value['initialized'] or value['reason'] is not None or value['committed_bytes']!=value['total_bytes']:raise ValueError('下载成功状态缺少完整提交')
            validate_download_receipt(value['receipt'],spec)
        elif value['receipt'] is not None or (value['reason'] is not None and (not isinstance(value['reason'],str) or value['reason'] not in reasons)) or (value['state'] in ('creating','running') and value['reason'] is not None):raise ValueError('下载非成功状态包含候选或未知结论')
    return json.loads(canonical(value))


def download_hosts(values):
    if not isinstance(values,(list,tuple)) or not 1<=len(values)<=32:raise ValueError('下载需要明确登记的来源域名')
    for host in values:
        if not isinstance(host,str) or len(host)>253 or host!=host.lower() or '.' not in host or not all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?',part) for part in host.split('.')) or host.split('.')[-1].isdigit():raise ValueError('下载域名不支持地址、通配或非规范形式')
    if len(set(values))!=len(values):raise ValueError('下载域名重复')
    return tuple(values)


def parse_download_url(url,allowed_hosts,*,redirect=False):
    hosts=download_hosts(allowed_hosts)
    if not isinstance(url,str) or not 1<=len(url)<=4096 or any(not 33<=ord(c)<=126 for c in url) or '\\' in url or re.search(r'%(?![0-9a-fA-F]{2})',url):raise ValueError('下载地址格式无效')
    parsed=urlsplit(url)
    if parsed.scheme!='https' or parsed.hostname not in hosts or parsed.port not in (None,443) or parsed.username is not None or parsed.password is not None or '#' in url or (not redirect and '?' in url):raise ValueError('下载地址必须为已登记HTTPS来源且不含认证或片段')
    target=(parsed.path or '/')+('?' + parsed.query if parsed.query else '')
    return dict(host=parsed.hostname,target=target)


def download_path(value):
    if not isinstance(value,str) or not value or len(value.encode())>1024 or '\\' in value or any(ord(c)<32 or ord(c)==127 for c in value):raise ValueError('下载相对路径无效')
    path=PurePosixPath(value)
    if path.is_absolute() or str(path)!=value or '..' in path.parts or not 1<=len(path.parts)<=16 or any(len(part.encode())>255 for part in path.parts):raise ValueError('下载路径不能越界、归一化或超限')
    return path


def validate_download_manifest(value,*,allowed_hosts):
    download_hosts(allowed_hosts)
    if not isinstance(value,dict) or set(value)!={'schema_version','source_revision','files'} or type(value['schema_version']) is not int or value['schema_version']!=1:raise ValueError('下载清单字段或版本不支持')
    revision=value['source_revision']
    if not isinstance(revision,str) or re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})',revision) is None:raise ValueError('下载清单必须固定来源修订')
    files=value['files']
    if not isinstance(files,list) or not 1<=len(files)<=512:raise ValueError('下载清单文件数量无效')
    paths=set();total=0
    for file in files:
        if not isinstance(file,dict) or set(file)!={'path','url','size','sha256'}:raise ValueError('下载文件字段缺失或不支持')
        path=download_path(file['path'])
        if str(path) in paths:raise ValueError('下载路径重复')
        paths.add(str(path));parse_download_url(file['url'],allowed_hosts)
        size=file['size'];digest=file['sha256']
        if type(size) is not int or not 0<=size<=MAX_INTEGER or not isinstance(digest,str) or re.fullmatch(r'[0-9a-f]{64}',digest) is None:raise ValueError('下载文件缺少确切大小及SHA-256')
        if size==0 and digest!=hashlib.sha256(b'').hexdigest():raise ValueError('空文件摘要不符')
        total+=size
        if total>MAX_INTEGER:raise ValueError('下载总字节数超过支持范围')
    for name in paths:
        if any(str(parent) in paths for parent in PurePosixPath(name).parents if str(parent)!='.'):raise ValueError('下载文件与目录路径冲突')
    encoded=canonical(value).encode()
    if len(encoded)>MAX_MANIFEST_BYTES:raise ValueError('下载清单超过协议大小上限')
    _receipt_budget(value,total,paths)
    return dict(manifest_sha256=hashlib.sha256(encoded).hexdigest(),total_bytes=total,file_count=len(files),document=json.loads(encoded))
