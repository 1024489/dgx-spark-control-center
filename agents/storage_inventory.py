"""登记目录的有界元数据统计与Docker共享层口径；不读取文件内容。"""
import http.client
import json
import math
import os
from pathlib import Path
import re
import stat
import time

from .model_runtime import DockerConnection, JSON_LIMIT, bounded_body, docker_response, remaining

CATEGORIES=('model_weights','node_logs','node_caches')
MAX_INTEGER=2**63-1


def integer(value,minimum=0):return type(value) is int and minimum<=value<=MAX_INTEGER


def validate_roots(roots):
    if not isinstance(roots,dict) or len(roots)>128:raise ValueError('登记存储根目录数量无效')
    for key,spec in roots.items():
        if not isinstance(key,str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}',key) or not isinstance(spec,dict) or set(spec)!={'category','path','identity'}:raise ValueError('登记存储字段无效')
        path=spec['path'];identity=spec['identity']
        if spec['category'] not in CATEGORIES or not isinstance(path,str) or not 1<len(path)<=4096 or Path(path).anchor!='/' or str(Path(path))!=path or '..' in Path(path).parts or any(ord(c)<32 for c in path):raise ValueError('登记存储类别或路径无效')
        if not isinstance(identity,dict) or set(identity)!={'device','inode'} or not all(integer(v) for v in identity.values()):raise ValueError('登记目录身份无效')


def open_directory(path):
    directory=os.open('/',os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        for name in Path(path).parts[1:]:
            child=os.open(name,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=directory)
            os.close(directory);directory=child
        return directory
    except BaseException:os.close(directory);raise


def pair(info):return dict(device=info.st_dev,inode=info.st_ino)


def read_docker_usage(*,deadline,clock=time.monotonic,connection_factory=DockerConnection):
    with docker_response('GET','/system/df',deadline,clock,connection_factory) as (response,transport):
        if response.status!=200:raise ValueError('Docker存储只读请求未通过')
        value=json.loads(bounded_body(response,transport,JSON_LIMIT,deadline,clock))
        if not isinstance(value,dict):raise ValueError('Docker存储格式无效')
        return value


def docker_projection(value):
    if not isinstance(value,dict) or not isinstance(value.get('Images'),list) or len(value['Images'])>4096:raise ValueError('镜像空间清单缺失或超限')
    layers=value.get('LayersSize');complete=integer(layers);items=[];seen=set()
    for image in value['Images']:
        if not isinstance(image,dict) or not isinstance(image.get('Id'),str) or not re.fullmatch(r'sha256:[0-9a-f]{64}',image['Id']) or image['Id'] in seen or not integer(image.get('Size')):raise ValueError('镜像身份或逻辑大小无效')
        seen.add(image['Id']);shared=image.get('SharedSize');containers=image.get('Containers')
        known=integer(shared) and shared<=image['Size'];used=integer(containers)
        complete=complete and known and used
        items.append(dict(id=image['Id'],logical_bytes=image['Size'],shared_bytes=shared if known else None,unique_bytes=image['Size']-shared if known else None,container_references=containers if used else None))
    return dict(status='available' if complete else 'partial',layers_bytes=layers if integer(layers) else None,items=sorted(items,key=lambda x:x['id']),complete=complete)


class ScanBudget:
    def __init__(self,deadline,clock,maximum):self.deadline=deadline;self.clock=clock;self.maximum=maximum;self.entries=0
    def check(self,entry=False):
        if self.clock()>=self.deadline:raise ValueError('time_budget_exceeded')
        if entry:
            if self.entries>=self.maximum:raise ValueError('entry_budget_exceeded')
            self.entries+=1


def metrics(records):
    logical=sum(r[0] for r in records.values());allocated=sum(r[1] for r in records.values())
    if logical>MAX_INTEGER or allocated>MAX_INTEGER:raise ValueError('metadata_overflow')
    return dict(observed_logical_bytes=logical,observed_allocated_bytes=allocated,observed_files=len(records))


def scan_root(spec,budget,global_files,category_files,filesystems):
    reasons=set();files={};directories=set();fd=None;started=False;overlap=False
    def walk(directory,depth):
        nonlocal overlap
        before=os.fstat(directory);key=(before.st_dev,before.st_ino)
        if key in directories:reasons.add('directory_overlap');return
        directories.add(key)
        with os.scandir(directory) as entries:
            for entry in entries:
                budget.check(entry=True)
                try:
                    info=os.stat(entry.name,dir_fd=directory,follow_symlinks=False)
                    if stat.S_ISLNK(info.st_mode):reasons.add('symlink_skipped');continue
                    if info.st_dev!=spec['identity']['device']:reasons.add('nested_mount_skipped');continue
                    if stat.S_ISDIR(info.st_mode):
                        if depth>=32:reasons.add('depth_budget_exceeded');continue
                        child=os.open(entry.name,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=directory)
                        try:
                            if pair(os.fstat(child))!=pair(info):reasons.add('directory_changed');continue
                            walk(child,depth+1)
                        finally:os.close(child)
                    elif stat.S_ISREG(info.st_mode):
                        allocated=info.st_blocks*512
                        if not integer(info.st_size) or not integer(allocated) or info.st_nlink<1:reasons.add('invalid_file_metadata');continue
                        key=(info.st_dev,info.st_ino);record=(info.st_size,allocated,info.st_mtime_ns,info.st_ctime_ns,info.st_nlink)
                        if key in global_files:
                            overlap=True
                            if global_files[key]!=record:reasons.add('file_changed');continue
                        files[key]=record;global_files[key]=record;category_files[key]=record
                    else:reasons.add('special_file_skipped')
                except OSError:reasons.add('entry_unavailable')
        after=os.fstat(directory)
        if (before.st_mtime_ns,before.st_ctime_ns)!=(after.st_mtime_ns,after.st_ctime_ns):reasons.add('directory_changed')
    try:
        budget.check();fd=open_directory(spec['path']);info=os.fstat(fd)
        if pair(info)!=spec['identity']:raise ValueError('root_identity_changed')
        started=True;usage=os.fstatvfs(fd)
        filesystems[info.st_dev]=dict(device=info.st_dev,total_bytes=usage.f_blocks*usage.f_frsize,available_bytes=usage.f_bavail*usage.f_frsize)
        walk(fd,0);budget.check()
        current=open_directory(spec['path'])
        try:
            if pair(os.fstat(current))!=spec['identity']:raise ValueError('root_identity_changed')
        finally:os.close(current)
    except OSError:reasons.add('root_unavailable')
    except ValueError as error:reasons.add(str(error))
    finally:
        if fd is not None:os.close(fd)
    counts=metrics(files) if started else dict(observed_logical_bytes=None,observed_allocated_bytes=None,observed_files=None)
    return dict(category=spec['category'],path=spec['path'],identity=spec['identity'],status=('partial' if reasons else 'available') if started else 'unavailable',complete=not reasons,reasons=sorted(reasons),overlap_detected=overlap,**counts)


def collect(policy,*,docker_reader=None,clock=time.monotonic,max_entries=20000):
    roots=policy.get('storage_roots',{});validate_roots(roots)
    if type(max_entries) is not int or not 1<=max_entries<=20000:raise ValueError('目录统计预算无效')
    observed=time.time();deadline=clock()+8;budget=ScanBudget(deadline,clock,max_entries)
    if policy['kind']!='spark':return dict(schema_version=1,scope='registered_roots_and_docker_images',sampled_at=observed,supported=False,complete=False,roots={},categories={},filesystems=[],unique_registered_files=None,docker_images=dict(status='unsupported',layers_bytes=None,items=[],complete=False),limitations=['node_kind_unsupported'])
    global_files={};category_files={kind:{} for kind in CATEGORIES};filesystems={};reports={}
    for key,spec in sorted(roots.items()):reports[key]=scan_root(spec,budget,global_files,category_files[spec['category']],filesystems)
    categories={}
    for kind in CATEGORIES:
        selected=[r for r in reports.values() if r['category']==kind];available=[r for r in selected if r['status']!='unavailable'];done=bool(selected) and all(r['complete'] for r in selected)
        status='not_configured' if not selected else 'unavailable' if not available else 'available' if done else 'partial'
        counts=metrics(category_files[kind]) if available else dict(observed_logical_bytes=None,observed_allocated_bytes=None,observed_files=None)
        categories[kind]=dict(status=status,complete=done,root_count=len(selected),**counts)
    try:
        remaining(deadline,clock);reader=read_docker_usage if docker_reader is None else docker_reader
        images=docker_projection(reader(deadline=min(deadline,clock()+3),clock=clock));remaining(deadline,clock)
    except (OSError,ValueError,TypeError,http.client.HTTPException):images=dict(status='unavailable',layers_bytes=None,items=[],complete=False)
    totals=None
    if any(r['status']!='unavailable' for r in reports.values()):
        totals=dict(metrics(global_files),overlap_detected=any(r['overlap_detected'] for r in reports.values()),nonexclusive_files=sum(r[4]>1 for r in global_files.values()))
    return dict(schema_version=1,scope='registered_roots_and_docker_images',sampled_at=observed,supported=True,complete=all(r['complete'] for r in reports.values()) and images['complete'],roots=reports,categories=categories,filesystems=sorted(filesystems.values(),key=lambda x:x['device']),unique_registered_files=totals,docker_images=images,limitations=['metadata_is_not_atomic_snapshot','allocated_bytes_are_not_exclusive_reclaimable_bytes','image_sizes_include_shared_layers','category_totals_can_overlap','directory_and_docker_metrics_may_overlap','docker_build_cache_volumes_and_container_writable_layers_not_included'])
