"""隔离读取已批准统计程序和数据库；不改动原采集服务或业务入口。"""
import hashlib
import json
import os
import re
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import types
import urllib.request
from pathlib import Path

from core.usage import UsageSelection, project_record, text

COLUMNS = ('id','timestamp_ms','kind','route','caller_id','model','outcome','status','duration_ms','input_tokens','output_tokens','total_tokens')
LIMIT = 100000


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl): return None


def private(path):
    info=path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_mode&0o077 or info.st_nlink!=1: raise ValueError('统计策略文件身份或权限无效')


def read_policy(path):
    path=Path(path); private(path)
    if path.stat().st_size>16384: raise ValueError('统计策略超出范围')
    value=json.loads(path.read_text())
    if not isinstance(value,dict) or set(value)!={'version','root','files','source_id','label'} or type(value['version']) is not int or value['version']!=1: raise ValueError('统计策略格式无效')
    if not isinstance(value['root'],str) or not value['root'].startswith('/') or '..' in Path(value['root']).parts or any(ord(c)<32 for c in value['root']): raise ValueError('统计登记根目录无效')
    if not isinstance(value['files'],dict) or set(value['files'])!={'usage_read.py','usage_stats.py'} or any(not isinstance(v,str) or not re.fullmatch(r'[0-9a-f]{64}',v) for v in value['files'].values()): raise ValueError('统计固定程序身份无效')
    text(value['source_id'],128); text(value['label'],80)
    return value


def load_legacy(policy):
    root=Path(policy['root'])
    if root.is_symlink() or not root.is_dir(): raise ValueError('统计登记目录不存在或为链接')
    code={}
    for name,digest in policy['files'].items():
        path=root/name
        descriptor=os.open(path,os.O_RDONLY|os.O_NOFOLLOW)
        with os.fdopen(descriptor,'rb') as stream:
            info=os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_mode&0o022 or not 0<info.st_size<=256*1024: raise ValueError('统计批准程序不是受控普通文件')
            raw=stream.read(256*1024+1)
        if hashlib.sha256(raw).hexdigest()!=digest: raise ValueError('统计固定程序已经变化，需重新核对登记')
        code[name]=raw
    # 只执行已核对字节；导入依赖同样使用批准内容，不让原目录参与模块搜索。
    stats=types.ModuleType('usage_stats'); exec(compile(code['usage_stats.py'],'approved_usage_stats','exec'),stats.__dict__)
    previous=sys.modules.get('usage_stats'); sys.modules['usage_stats']=stats
    try:
        reader=types.ModuleType('approved_usage_reader'); exec(compile(code['usage_read.py'],'approved_usage_reader','exec'),reader.__dict__)
    finally:
        if previous is None: sys.modules.pop('usage_stats',None)
        else: sys.modules['usage_stats']=previous
    if reader.ROOT.resolve()!=root.resolve() or reader.DB!=root/'data/usage.sqlite3' or not isinstance(reader.AUDITS,dict) or set(reader.AUDITS)!={'qwen','deepseek','embedding'} or any(not isinstance(v,str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}',v) for v in reader.AUDITS.values()): raise ValueError('批准统计程序与登记数据范围不符')
    return reader


def collect_health():
    try:
        opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
        with opener.open('http://127.0.0.1:19084/health',timeout=1) as response:
            raw=response.read(16385)
        if len(raw)>16384: raise ValueError('采集健康响应过大')
        health=json.loads(raw)
        if not isinstance(health,dict) or type(health.get('alive')) is not bool: raise ValueError('采集健康状态缺失')
        result={'alive':health['alive']}
        for key in ('started_at','queued','written','dropped','write_errors'):
            value=health.get(key)
            if type(value) in (int,float) and 0<=value<2**53: result[key]=value
        warning='Token采集当前存在遗漏；请求次数已尝试从入口日志补齐' if not result['alive'] or result.get('dropped',0)>0 or result.get('write_errors',0)>0 else None
        return result,warning
    except (OSError,ValueError): return {},'Token采集健康当前不可达；历史记录不据此变成零调用'


def collect_legacy(policy,selection):
    reader=load_legacy(policy); root=Path(policy['root']); first,last=selection.bounds; now=int(time.time()*1000)
    scope=json.loads((root/'scope.json').read_text())
    coverage=scope.get('started_at_ms')
    if type(coverage) is not int or coverage<0: raise ValueError('采集起点未登记')
    records={}; fallback=set(); errors=[]; db=None
    try:
        path=root/'data/usage.sqlite3'
        if path.is_symlink(): raise ValueError('统计数据库不能为链接')
        db=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=1); db.row_factory=sqlite3.Row
        db.execute('PRAGMA query_only=ON'); deadline=time.monotonic()+5
        db.set_progress_handler(lambda:int(time.monotonic()>deadline),10000)
        values=db.execute('SELECT '+','.join(COLUMNS)+' FROM requests WHERE timestamp_ms>=? AND timestamp_ms<? LIMIT ?', (first,min(last,now+1),LIMIT+1)).fetchall()
        if len(values)>LIMIT: errors.append('所选区间超过十万条查询上限，结果不完整')
        records={row['id']:dict(row) for row in values[:LIMIT]}
    except (OSError,ValueError,sqlite3.Error): errors.append('Token请求元数据不可读，无法确认完整统计')
    try:
        for route,container in reader.AUDITS.items():
            if max(first,coverage)>=min(last,now+1): continue
            try:
                count=0
                for value in reader.logs(container,max(first,coverage),min(last,now+1)):
                    count+=1
                    if count>LIMIT: raise ValueError('入口日志超过查询上限')
                    record=reader.audit_record(value,route)
                    if not record or record['id'] in records: continue
                    if len(records)>=LIMIT: raise ValueError('入口记录超过查询上限')
                    stored=None
                    if db is not None:
                        stored=db.execute('SELECT '+','.join(COLUMNS)+' FROM requests WHERE id=?',(record['id'],)).fetchone()
                    records[record['id']]=dict(stored) if stored else record
                    if stored is None: fallback.add(record['id'])
            except (OSError,ValueError,KeyError,sqlite3.Error,subprocess.SubprocessError,RuntimeError): errors.append(route+'入口日志不完整或不可达')
    finally:
        if db is not None: db.close()
    projected=[]
    for record in records.values():
        try:
            value=dict(record,caller=reader.caller_name(record['caller_id'])+' · '+record['caller_id'],fallback=record['id'] in fallback)
            projected.append(project_record(value,policy['source_id']))
        except (ValueError,KeyError): errors.append('部分请求元数据格式不完整')
    collector,warning=collect_health()
    return {'id':policy['source_id'],'label':policy['label'],'status':'partial' if errors else 'ok','records':projected,
            'coverage_start_ms':coverage,'as_of_ms':now,'retention_verified':False,
            'retention_note':'数据库写入与故障补录范围沿用既有采集源；历史日志保留尚未完整验证。',
            'scope':'已登记千问、DeepSeek及向量入口；不含绕过入口的直连或视频，共享IP不代表个人',
            'collector':collector,'collection_warning':warning,'errors':list(dict.fromkeys(errors))[:16]}


def read_source(root,selection):
    path=Path(root)/'usage-source.json'
    if not path.exists() and not path.is_symlink(): return {'id':'spark','status':'not_configured','records':[],'errors':['尚未登记API统计源']}
    try:
        read_policy(path)
        with tempfile.TemporaryFile() as output:
            with subprocess.Popen([sys.executable,'-B','-m','controller.usage_source',str(path)],cwd=Path(__file__).resolve().parents[1],
                                  stdin=subprocess.PIPE,stdout=output,stderr=subprocess.DEVNULL,text=True,start_new_session=True) as process:
                try: process.communicate(json.dumps(selection.__dict__),timeout=12)
                except subprocess.TimeoutExpired:
                    try: os.killpg(process.pid,signal.SIGKILL)
                    except ProcessLookupError: pass
                    process.communicate(); raise ValueError('统计源读取超过预算')
                if process.returncode: raise ValueError('统计源未返回完整响应')
            if output.tell()>64*1024*1024: raise ValueError('统计源响应超过范围')
            output.seek(0); value=json.load(output)
            if not isinstance(value,dict): raise ValueError('统计源响应格式无效')
            return value
    except (OSError,ValueError,subprocess.SubprocessError): return {'id':'spark','status':'unavailable','records':[],'errors':['已登记统计源读取未完成，不能判断是否没有调用']}


def main():
    import resource
    resource.setrlimit(resource.RLIMIT_FSIZE,(64*1024*1024,64*1024*1024))
    selection=UsageSelection.parse(json.loads(sys.stdin.buffer.read(16385)))
    value=collect_legacy(read_policy(Path(sys.argv[1])),selection)
    print(json.dumps(value,ensure_ascii=False,allow_nan=False))


if __name__=='__main__': main()
