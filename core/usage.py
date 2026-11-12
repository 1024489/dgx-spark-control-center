"""API元数据的北京时间聚合；缺失、未覆盖和实际零值分别保留。"""
import datetime as dt
import math
import re
from dataclasses import dataclass

ZONE = dt.timezone(dt.timedelta(hours=8))
OUTCOMES = ('success', 'error', 'canceled', 'unknown')
TOKENS = ('input_tokens', 'output_tokens', 'total_tokens')


def day_bounds(day):
    if not isinstance(day, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', day): raise ValueError('日期格式应为YYYY-MM-DD')
    date = dt.date.fromisoformat(day); start = dt.datetime.combine(date, dt.time(), ZONE)
    return int(start.timestamp()*1000), int((start+dt.timedelta(days=1)).timestamp()*1000)


def text(value, maximum=512, empty=False):
    if not isinstance(value, str) or len(value)>maximum or (not empty and not value) or any(ord(c)<32 for c in value): raise ValueError('统计字段格式无效')
    return value


@dataclass(frozen=True)
class UsageSelection:
    date_from: str
    date_to: str
    kind: str = 'all'
    caller_id: str = ''
    model: str = ''
    outcome: str = 'all'

    @classmethod
    def parse(cls, params, today=None):
        if not isinstance(params, dict) or not {'date_from','date_to'}<=set(params) or set(params)-{'date_from','date_to','kind','caller_id','model','outcome'}: raise ValueError('统计参数缺失或包含不支持字段')
        first,last=params['date_from'],params['date_to']; start,_=day_bounds(first); _,end=day_bounds(last)
        if not 0<end-start<=31*86400000 or last>(today or dt.datetime.now(ZONE).date()).isoformat(): raise ValueError('统计区间须为过去或今天的连续1至31日')
        value=cls(**params)
        if value.kind not in ('all','chat','embedding') or value.outcome not in ('all',*OUTCOMES): raise ValueError('统计类型或结果筛选无效')
        text(value.caller_id,320,True); text(value.model,512,True)
        return value

    @property
    def bounds(self): return day_bounds(self.date_from)[0],day_bounds(self.date_to)[1]


def nonnegative(value): return type(value) in (int,float) and math.isfinite(value) and value>=0


def project_record(row, source_id):
    if not isinstance(row,dict) or type(row.get('timestamp_ms')) is not int or not 0<=row['timestamp_ms']<=2**53-1 or row.get('kind') not in ('chat','embedding') or row.get('outcome') not in OUTCOMES:
        raise ValueError('请求元数据不完整')
    result={key:text(row.get(key),128 if key=='id' else 512) for key in ('id','caller_id','caller','model','route')}
    result.update(timestamp_ms=row['timestamp_ms'],kind=row['kind'],outcome=row['outcome'],source=source_id,
                  status=row.get('status') if type(row.get('status')) is int and 100<=row['status']<=599 else None,
                  duration_ms=row.get('duration_ms') if nonnegative(row.get('duration_ms')) else None,
                  fallback=row.get('fallback') is True)
    for key in TOKENS: result[key]=row.get(key) if type(row.get(key)) is int and 0<=row[key]<=2**53-1 else None
    return result


def summarize(rows, observed):
    durations=sorted(row['duration_ms'] for row in rows if row['duration_ms'] is not None)
    result={'requests':len(rows) if observed else None,**{key:sum(row['outcome']==key for row in rows) if observed else None for key in OUTCOMES},
            'duration_known':len(durations),'avg_ms':sum(durations)/len(durations) if durations else None,
            'p95_ms':durations[math.ceil(len(durations)*.95)-1] if durations else None,
            'first_ms':min((row['timestamp_ms'] for row in rows),default=None),'last_ms':max((row['timestamp_ms'] for row in rows),default=None)}
    for key in TOKENS:
        values=[row[key] for row in rows if row[key] is not None]
        result[key]=sum(values) if values else None; result[key+'_known']=len(values)
    return result


def aggregate_usage(selection, source):
    start,end=selection.bounds
    metadata={key:source[key] for key in ('id','label','status','scope','coverage_start_ms','as_of_ms','retention_verified','retention_note','errors','collection_warning','collector') if key in source}
    if metadata.get('status') not in ('ok','partial','unavailable','not_configured'): raise ValueError('统计来源状态无效')
    source_id=text(metadata.get('id'),128); rows=[]; seen=set(); invalid=False
    raw=source.get('records',[])
    if not isinstance(raw,list) or len(raw)>100000: raise ValueError('元数据数量超出单次查询范围')
    if metadata['status'] in ('ok','partial'):
        for value in raw:
            try: row=project_record(value,source_id)
            except ValueError: invalid=True; continue
            if row['id'] in seen: continue
            seen.add(row['id'])
            if not start<=row['timestamp_ms']<end: continue
            as_of=metadata.get('as_of_ms')
            if type(as_of) is int and row['timestamp_ms']>as_of: continue
            if selection.kind!='all' and row['kind']!=selection.kind: continue
            if selection.outcome!='all' and row['outcome']!=selection.outcome: continue
            if selection.caller_id and row['caller_id']!=selection.caller_id: continue
            if selection.model and row['model']!=selection.model: continue
            rows.append(row)
    if invalid:
        metadata['status']='partial'; metadata['errors']=[*metadata.get('errors',[]),'部分请求元数据格式不完整']
    coverage=metadata.get('coverage_start_ms'); as_of=metadata.get('as_of_ms')
    def covered(first,last):
        return metadata['status']=='ok' and type(coverage) is int and type(as_of) is int and coverage<=first and as_of>=first
    complete=covered(start,end) and metadata.get('retention_verified') is True and coverage<=start and as_of>=end
    def groups(key,label):
        batches={}
        for row in rows: batches.setdefault(row[key],[]).append(row)
        values=[{'id':key,'name':batch[-1][label],**summarize(batch,True)} for key,batch in batches.items()]
        return sorted(values,key=lambda value:(-value['requests'],value['id']))
    by_hour={}; by_day={}
    for row in rows:
        by_hour.setdefault((row['timestamp_ms']-start)//3600000,[]).append(row)
        by_day.setdefault((row['timestamp_ms']-start)//86400000,[]).append(row)
    hourly=[]; daily=[]
    for index in range((end-start)//3600000):
        first=start+index*3600000; batch=by_hour.get(index,[])
        hourly.append({'timestamp_ms':first,**summarize(batch,bool(batch) or covered(first,first+3600000))})
    for index in range((end-start)//86400000):
        first=start+index*86400000; batch=by_day.get(index,[])
        daily.append({'date':dt.datetime.fromtimestamp(first/1000,ZONE).date().isoformat(),**summarize(batch,bool(batch) or covered(first,first+86400000))})
    callers,models=groups('caller_id','caller'),groups('model','model')
    return {'selection':selection.__dict__,'timezone':'Asia/Shanghai','complete':complete,'source':metadata,
            'summary':summarize(rows,bool(rows) or covered(start,end)),'hourly':hourly,'daily':daily,
            'callers':callers[:200],'models':models[:200],'group_limit':200,
            'callers_omitted':max(0,len(callers)-200),'models_omitted':max(0,len(models)-200),
            'records':sorted(rows,key=lambda row:(row['timestamp_ms'],row['id']),reverse=True)}
