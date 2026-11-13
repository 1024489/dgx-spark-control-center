"""下载来源与完整清单指纹；不操作设备或把文件标记成可部署。"""
import hashlib
import json
import re
from pathlib import PurePosixPath
from urllib.parse import urlsplit

from .database import canonical

MAX_INTEGER=2**63-1
MAX_MANIFEST_BYTES=512*1024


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
    return dict(manifest_sha256=hashlib.sha256(encoded).hexdigest(),total_bytes=total,file_count=len(files),document=json.loads(encoded))
