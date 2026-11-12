"""有身份和有效期的冻结查询；明细和CSV始终使用同一批已观察元数据。"""
import copy
import csv
import io
import threading
import time
import uuid
from pathlib import Path

from core.usage import UsageSelection, aggregate_usage, ZONE


class UsageQueries:
    def __init__(self, reader=None, *, root=None, clock=time.monotonic):
        self.root=Path(root) if root is not None else None
        self.reader=reader or self.read_source; self.clock=clock; self.snapshots={}
        self.lock=threading.Lock(); self.read_lock=threading.Lock()

    def read_source(self, selection):
        from .usage_source import read_source
        return read_source(self.root,selection)

    def query(self, actor, params):
        selection=UsageSelection.parse(params)
        if not self.read_lock.acquire(blocking=False): raise ValueError('统计读取正在进行，请稍后重试')
        try:
            try: source=self.reader(selection)
            except (OSError,ValueError): source={'id':'spark','status':'unavailable','records':[],'errors':['统计来源未能读取，无法判断是否有调用']}
            data=aggregate_usage(selection,source)
        finally: self.read_lock.release()
        query_id=uuid.uuid4().hex; now=self.clock(); created=time.time(); records=data.pop('records')
        with self.lock:
            self.snapshots={key:value for key,value in self.snapshots.items() if now-value['at']<600}
            while len(self.snapshots)>=4: del self.snapshots[min(self.snapshots,key=lambda key:self.snapshots[key]['at'])]
            snapshot={'actor':actor,'at':now,'data':data,'records':records,'query_id':query_id,'captured_at':created}
            self.snapshots[query_id]=snapshot
            return copy.deepcopy({**data,'query_id':query_id,'captured_at':created,'expires_in':600,
                                  'total_rows':len(records) if data['summary']['requests'] is not None else None,
                                  'recent':records[:100],'next_offset':100 if len(records)>100 else None})

    def _get(self,actor,query_id,offset,limit):
        if not isinstance(query_id,str) or len(query_id)!=32 or any(c not in '0123456789abcdef' for c in query_id): raise ValueError('查询编号无效')
        value=self.snapshots.get(query_id)
        if value is None or self.clock()-value['at']>=600: raise ValueError('统计快照不存在或已过期，请重新查询')
        if value['actor']!=actor: raise ValueError('不能读取其他认证身份的查询快照')
        if type(offset) is not int or not 0<=offset<=len(value['records']) or type(limit) is not int or not 1<=limit<=500: raise ValueError('统计分页范围无效')
        return value

    def page(self,actor,query_id,offset,limit):
        with self.lock:
            value=self._get(actor,query_id,offset,limit); rows=value['records'][offset:offset+limit]
            return copy.deepcopy({'query_id':query_id,'records':rows,'offset':offset,
                                  'total_rows':len(value['records']) if value['data']['summary']['requests'] is not None else None,
                                  'next_offset':offset+len(rows) if offset+len(rows)<len(value['records']) else None})

    def csv_page(self,actor,query_id,offset,limit):
        with self.lock:
            value=self._get(actor,query_id,offset,limit)
            if value['data']['summary']['requests'] is None: raise ValueError('来源不可用或尚未覆盖，不能将未知用量导出为空记录')
            rows=value['records'][offset:offset+limit]; data=value['data']
            fields=('timestamp_beijing','id','kind','route','caller_id','caller','model','outcome','status','duration_ms','input_tokens','output_tokens','total_tokens','source','source_status','coverage_complete')
            output=io.StringIO(newline=''); writer=csv.writer(output)
            if offset==0: writer.writerow(fields)
            def cell(value):
                if value is None: return ''
                if isinstance(value,str) and value.lstrip().startswith(('=','+','-','@')): return "'"+value
                return value
            import datetime as dt
            for row in rows:
                record=dict(row,timestamp_beijing=dt.datetime.fromtimestamp(row['timestamp_ms']/1000,ZONE).isoformat(timespec='milliseconds'),
                            source_status=data['source']['status'],coverage_complete=str(data['complete']).lower())
                writer.writerow([cell(record.get(key)) for key in fields])
            return {'query_id':query_id,'csv':output.getvalue(),'rows':len(rows),'offset':offset,
                    'next_offset':offset+len(rows) if offset+len(rows)<len(value['records']) else None,
                    'metadata':copy.deepcopy({key:data[key] for key in ('selection','timezone','source','complete')})}
