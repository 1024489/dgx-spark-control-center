"""协调端核对节点存储投影，不把未配置和读取失败当作零容量。"""
import math
from pathlib import Path
import re

KINDS=('model_weights','node_logs','node_caches')
COUNTS={'observed_logical_bytes','observed_allocated_bytes','observed_files'}


def fields(value,keys):
    if not isinstance(value,dict) or set(value)!=set(keys):raise ValueError('节点存储字段缺失或版本不支持')


def integer(value,maximum=2**63-1):
    if type(value) is not int or not 0<=value<=maximum:raise ValueError('节点存储整数无效')


def label(value,pattern=r'[a-z][a-z0-9_]{0,127}'):
    if not isinstance(value,str) or not re.fullmatch(pattern,value):raise ValueError('节点存储标识无效')


def counts(value,unknown):
    for key in COUNTS:
        if unknown:
            if value[key] is not None:raise ValueError('未取得的节点容量不能表示为零')
        else:integer(value[key],20000 if key=='observed_files' else 2**63-1)
    if not unknown and value['observed_files']==0 and (value['observed_logical_bytes']!=0 or value['observed_allocated_bytes']!=0):raise ValueError('无文件时不能报告已观察字节')


def validate_storage(value):
    fields(value,{'schema_version','scope','sampled_at','supported','complete','roots','categories','filesystems','unique_registered_files','docker_images','limitations'})
    if type(value['schema_version']) is not int or value['schema_version']!=1 or value['scope']!='registered_roots_and_docker_images' or type(value['supported']) is not bool or type(value['complete']) is not bool:raise ValueError('节点存储范围无效')
    at=value['sampled_at']
    if type(at) not in (int,float) or not math.isfinite(at) or not 0<=at<=253402300799:raise ValueError('节点采样时间无效')
    roots=value['roots'];categories=value['categories'];systems=value['filesystems'];images=value['docker_images'];total=value['unique_registered_files']
    if not isinstance(roots,dict) or len(roots)>128 or not isinstance(categories,dict) or not isinstance(systems,list) or len(systems)>128:raise ValueError('节点目录或文件系统范围超限')
    limitations=value['limitations']
    if not isinstance(limitations,list) or not 1<=len(limitations)<=32 or not all(isinstance(v,str) for v in limitations) or len(set(limitations))!=len(limitations):raise ValueError('节点存储覆盖限制缺失或重复')
    for item in limitations:label(item)
    fields(images,{'status','layers_bytes','items','complete'})
    if images['status'] not in ('available','partial','unavailable','unsupported') or type(images['complete']) is not bool or images['complete']!=(images['status']=='available') or not isinstance(images['items'],list) or len(images['items'])>4096:raise ValueError('Docker存储状态无效')
    if images['layers_bytes'] is not None:integer(images['layers_bytes'])
    seen=set()
    for image in images['items']:
        fields(image,{'id','logical_bytes','shared_bytes','unique_bytes','container_references'});label(image['id'],r'sha256:[0-9a-f]{64}')
        if image['id'] in seen:raise ValueError('镜像身份重复')
        seen.add(image['id']);integer(image['logical_bytes'])
        if image['shared_bytes'] is None:
            if image['unique_bytes'] is not None or images['complete']:raise ValueError('镜像共享容量未知时不能推断独占容量')
        else:
            integer(image['shared_bytes'],image['logical_bytes']);integer(image['unique_bytes'])
            if image['unique_bytes']!=image['logical_bytes']-image['shared_bytes']:raise ValueError('镜像共享容量不一致')
        if image['container_references'] is None:
            if images['complete']:raise ValueError('镜像引用未知')
        else:integer(image['container_references'])
    if images['complete'] and images['layers_bytes'] is None:raise ValueError('Docker层容量缺失')
    if images['status'] in ('unavailable','unsupported') and (images['items'] or images['layers_bytes'] is not None):raise ValueError('Docker未取得状态与容量矛盾')
    if not value['supported']:
        if roots or categories or systems or total is not None or images['status']!='unsupported' or value['complete']:raise ValueError('不支持节点不能报告已统计容量')
        return value
    if set(categories)!=set(KINDS) or images['status']=='unsupported':raise ValueError('节点分类范围不符')
    for key,root in roots.items():
        label(key,r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}')
        fields(root,COUNTS|{'category','path','identity','status','complete','reasons','overlap_detected'})
        path=root['path'];identity=root['identity'];status=root['status']
        if root['category'] not in KINDS or not isinstance(path,str) or not 1<len(path)<=4096 or Path(path).anchor!='/' or str(Path(path))!=path or '..' in Path(path).parts or any(ord(c)<32 for c in path):raise ValueError('节点目录声明无效')
        fields(identity,{'device','inode'})
        for n in identity.values():integer(n)
        if status not in ('available','partial','unavailable') or type(root['complete']) is not bool or root['complete']!=(status=='available') or type(root['overlap_detected']) is not bool:raise ValueError('节点目录状态无效')
        reasons=root['reasons']
        if not isinstance(reasons,list) or len(reasons)>32 or not all(isinstance(v,str) for v in reasons) or len(set(reasons))!=len(reasons) or bool(reasons)==root['complete']:raise ValueError('节点目录不完整原因无效')
        for reason in reasons:label(reason)
        counts(root,status=='unavailable')
    for kind,category in categories.items():
        fields(category,COUNTS|{'status','complete','root_count'});selected=[r for r in roots.values() if r['category']==kind]
        available=[r for r in selected if r['status']!='unavailable'];status='not_configured' if not selected else 'unavailable' if not available else 'available' if all(r['complete'] for r in selected) else 'partial'
        if category['status']!=status or type(category['complete']) is not bool or category['complete']!=(status=='available') or type(category['root_count']) is not int or category['root_count']!=len(selected):raise ValueError('节点分类状态或范围不符')
        counts(category,not available)
        if available and any(not max(r[k] for r in available)<=category[k]<=sum(r[k] for r in available) for k in COUNTS):raise ValueError('节点分类去重容量不在已观察目录范围')
    devices=set()
    for system in systems:
        fields(system,{'device','total_bytes','available_bytes'})
        for n in system.values():integer(n)
        if system['device'] in devices or system['available_bytes']>system['total_bytes']:raise ValueError('节点文件系统重复或容量矛盾')
        devices.add(system['device'])
    available=[r for r in roots.values() if r['status']!='unavailable']
    if not devices<={r['identity']['device'] for r in available} or any(r['identity']['device'] not in devices for r in available if r['complete']):raise ValueError('节点文件系统与已核对目录设备不符')
    if available:
        fields(total,COUNTS|{'overlap_detected','nonexclusive_files'});counts(total,False);integer(total['nonexclusive_files'],total['observed_files'])
        if type(total['overlap_detected']) is not bool or any(not max(r[k] for r in available)<=total[k]<=sum(r[k] for r in available) for k in COUNTS):raise ValueError('节点去重总量不符')
        known=[c for c in categories.values() if c['status'] in ('available','partial')]
        if any(not max(c[k] for c in known)<=total[k]<=sum(c[k] for c in known) for k in COUNTS):raise ValueError('节点去重总量与分类并集不符')
    elif total is not None:raise ValueError('未取得目录不能报告总容量')
    if value['complete']!=(all(r['complete'] for r in roots.values()) and images['complete']):raise ValueError('节点总体完整性与分项不一致')
    return value
