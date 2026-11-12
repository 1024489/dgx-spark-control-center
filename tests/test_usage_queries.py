"""调用元数据保持北京时间、缺值与冻结分页，不读取业务正文。"""
import csv
import io
import tempfile
import unittest
from pathlib import Path

from core.usage import UsageSelection, aggregate_usage, day_bounds
from controller.usage import UsageQueries
from controller.rpc import Principal, RPCService


def selection(**values):
    return UsageSelection.parse(dict(date_from='2026-11-10', date_to='2026-11-11', **values))


def row(identity='a', **values):
    return {'id':identity,'timestamp_ms':day_bounds('2026-11-10')[0],'kind':'chat','route':'qwen','caller_id':'192.0.2.1',
            'caller':'共享入口','model':'local-model','outcome':'success','status':200,'duration_ms':1000,
            'input_tokens':10,'output_tokens':20,'total_tokens':30,**values}


def source(rows=(), **changes):
    return {'id':'spark','label':'已登记入口','status':'ok','records':list(rows),'coverage_start_ms':day_bounds('2026-11-09')[0],
            'as_of_ms':day_bounds('2026-11-12')[0],'retention_verified':False,'scope':'不含绕过入口的直连或视频','errors':[],**changes}


class UsageAggregateTests(unittest.TestCase):
    def test_half_open_beijing_range_and_deduplication(self):
        start,_=day_bounds('2026-11-10'); _,end=day_bounds('2026-11-11')
        rows=[row('before',timestamp_ms=start-1),row(),row(),row('last',timestamp_ms=end-1),row('next',timestamp_ms=end)]
        result=aggregate_usage(selection(),source(rows))
        self.assertEqual(result['summary']['requests'],2); self.assertEqual(len(result['hourly']),48)
        self.assertEqual(result['hourly'][0]['requests'],1); self.assertEqual(result['hourly'][-1]['requests'],1)
        self.assertEqual(result['timezone'],'Asia/Shanghai'); self.assertFalse(result['complete'])

    def test_unreported_tokens_and_unknown_latency_are_not_zero(self):
        result=aggregate_usage(selection(),source([row(),row('b',total_tokens=None,duration_ms=None)]))
        self.assertEqual(result['summary']['total_tokens'],30); self.assertEqual(result['summary']['total_tokens_known'],1)
        self.assertEqual(result['summary']['duration_known'],1)
        missing=aggregate_usage(selection(),source([row(total_tokens=None,input_tokens=None,output_tokens=None,duration_ms=None)]))
        self.assertIsNone(missing['summary']['total_tokens']); self.assertIsNone(missing['summary']['avg_ms'])
        zero=aggregate_usage(selection(),source([row(total_tokens=0)]))
        self.assertEqual(zero['summary']['total_tokens'],0); self.assertEqual(zero['summary']['total_tokens_known'],1)

    def test_source_missing_or_precoverage_never_claims_zero_requests(self):
        for value in (source(status='unavailable'),source(status='not_configured'),source(status='partial'),
                      source(coverage_start_ms=day_bounds('2026-11-12')[0])):
            with self.subTest(status=value['status']):
                result=aggregate_usage(selection(),value)
                self.assertIsNone(result['summary']['requests']); self.assertIsNone(result['hourly'][0]['requests'])
                self.assertFalse(result['complete'])
        self.assertEqual(aggregate_usage(selection(),source())['summary']['requests'],0)

    def test_filters_and_stream_error_http200_keep_original_meaning(self):
        rows=[row('a',outcome='error'),row('b',kind='embedding',route='embedding'),row('c',caller_id='192.0.2.2')]
        result=aggregate_usage(selection(kind='chat',caller_id='192.0.2.1',outcome='error'),source(rows))
        self.assertEqual(result['summary']['requests'],1); self.assertEqual(result['summary']['error'],1)
        self.assertEqual(result['summary']['success'],0); self.assertEqual(result['records'][0]['status'],200)
        self.assertEqual(len(result['callers']),1)

    def test_metadata_projection_discards_body_secrets_and_marks_invalid_records_partial(self):
        leaked=row(); leaked.update(prompt='must-not-return',answer='must-not-return',api_key='must-not-return',backend='secret-url')
        result=aggregate_usage(selection(),source([leaked,{'id':'broken'}]))
        self.assertNotIn('must-not-return',str(result)); self.assertNotIn('secret-url',str(result))
        self.assertEqual(result['source']['status'],'partial'); self.assertEqual(result['summary']['requests'],1)
        self.assertFalse(result['complete'])

    def test_complete_requires_retention_and_entire_period_observed(self):
        self.assertTrue(aggregate_usage(selection(),source(retention_verified=True))['complete'])
        self.assertFalse(aggregate_usage(selection(),source(retention_verified=True,as_of_ms=day_bounds('2026-11-11')[0]))['complete'])

    def test_empty_interval_starting_before_collection_keeps_unknown_in_partial_bucket(self):
        start=day_bounds('2026-11-10')[0]
        value=aggregate_usage(selection(),source(coverage_start_ms=start+10*3600000+30*60000))
        self.assertIsNone(value['summary']['requests']); self.assertIsNone(value['daily'][0]['requests'])
        self.assertIsNone(value['hourly'][10]['requests']); self.assertEqual(value['hourly'][11]['requests'],0)

    def test_percentile_and_same_label_callers_stay_separate(self):
        rows=[row(str(index),duration_ms=index*100,caller_id='shared:'+str(index%2)) for index in range(1,21)]
        result=aggregate_usage(selection(),source(rows))
        self.assertEqual(result['summary']['p95_ms'],1900); self.assertEqual(result['summary']['avg_ms'],1050)
        self.assertEqual(len(result['callers']),2)

    def test_invalid_dates_range_and_unrecognized_filter_fields_rejected(self):
        for changes in ({'date_from':'2026-11-10; reboot'},{'date_to':'2026-02-29'},{'date_from':'2026-09-01'},
                        {'date_to':'2099-01-01'},{'date_from':'2026-11-12'},{'kind':'shell'},{'path':'/private'},
                        {'model':'bad\nvalue'},{'outcome':'anything'}):
            params={'date_from':'2026-11-10','date_to':'2026-11-11',**changes}
            with self.subTest(changes=changes),self.assertRaises(ValueError): UsageSelection.parse(params)


class UsageQueryTests(unittest.TestCase):
    def setUp(self):
        self.rows=[row(str(i),timestamp_ms=day_bounds('2026-11-10')[0]+i) for i in range(205)]
        self.now=100
        self.queries=UsageQueries(lambda _:source(self.rows),clock=lambda:self.now)
        self.params={'date_from':'2026-11-10','date_to':'2026-11-11'}

    def test_usage_capability_is_readable_without_enabling_device_control(self):
        with tempfile.TemporaryDirectory() as folder:
            service=RPCService(folder,read_only=True)
            response=service.handle({'version':1,'id':'u','method':'system.capabilities','params':{}},Principal('uid:501','viewer'))
            self.assertTrue(response['result']['usage_query']); self.assertFalse(response['result']['execute_modes'])

    def test_snapshot_pagination_freezes_records_and_orders_equal_times(self):
        result=self.queries.query('uid:501',self.params)
        self.assertEqual(result['total_rows'],205); self.assertEqual(len(result['recent']),100)
        self.rows.append(row('late'))
        page=self.queries.page('uid:501',result['query_id'],100,100)
        last=self.queries.page('uid:501',result['query_id'],200,100)
        ids=[value['id'] for value in result['recent']+page['records']+last['records']]
        self.assertEqual(len(ids),205); self.assertEqual(len(set(ids)),205); self.assertNotIn('late',ids)
        self.assertIsNone(last['next_offset'])

    def test_expired_or_other_identity_cannot_follow_snapshot(self):
        result=self.queries.query('uid:501',self.params)
        with self.assertRaises(ValueError): self.queries.page('uid:502',result['query_id'],0,10)
        self.now+=601
        with self.assertRaisesRegex(ValueError,'过期'): self.queries.page('uid:501',result['query_id'],0,10)

    def test_csv_uses_same_snapshot_and_escapes_formula_cells(self):
        self.rows[:]=[row('formula',model=' =1+1',total_tokens=None)]
        result=self.queries.query('uid:501',self.params)
        self.rows[:]=[]
        exported=self.queries.csv_page('uid:501',result['query_id'],0,500)
        rows=list(csv.DictReader(io.StringIO(exported['csv'])))
        self.assertEqual(len(rows),1); self.assertEqual(rows[0]['model'],"' =1+1")
        self.assertEqual(rows[0]['total_tokens'],''); self.assertEqual(rows[0]['coverage_complete'],'false')
        self.assertIsNone(exported['next_offset']); self.assertEqual(exported['query_id'],result['query_id'])

    def test_unavailable_source_is_visible_and_cannot_export_empty_unknown_usage(self):
        self.queries.reader=lambda _:source(status='unavailable')
        result=self.queries.query('uid:501',self.params)
        self.assertIsNone(result['total_rows']); self.assertIsNone(result['summary']['requests'])
        with self.assertRaises(ValueError): self.queries.csv_page('uid:501',result['query_id'],0,100)

    def test_reader_error_does_not_break_other_management_reads(self):
        with tempfile.TemporaryDirectory() as folder:
            service=RPCService(Path(folder)); service.usage_queries=self.queries
            self.queries.reader=lambda _:(_ for _ in ()).throw(OSError('private detail'))
            request={'version':1,'id':'u','method':'usage.query','params':self.params}
            result=service.handle(request,Principal('uid:501','viewer'))
            self.assertTrue(result['ok'],result); self.assertIsNone(result['result']['summary']['requests'])
            self.assertNotIn('private detail',str(result))
            request.update(method='system.capabilities',params={})
            self.assertTrue(service.handle(request,Principal('uid:501','viewer'))['ok'])

    def test_rpc_read_methods_validate_fields_and_share_actor_bound_snapshots(self):
        with tempfile.TemporaryDirectory() as folder:
            service=RPCService(folder); service.usage_queries=self.queries
            request={'version':1,'id':'u','method':'usage.query','params':self.params}
            result=service.handle(request,Principal('uid:501','viewer')); self.assertTrue(result['ok'],result)
            query_id=result['result']['query_id']
            request.update(method='usage.page',params={'query_id':query_id,'offset':100,'limit':100})
            self.assertTrue(service.handle(request,Principal('uid:501','viewer'))['ok'])
            self.assertFalse(service.handle(request,Principal('uid:502','admin'))['ok'])
            request['params']['command']='anything'
            self.assertFalse(service.handle(request,Principal('uid:501','admin'))['ok'])
            for offset,limit in ((True,100),(-1,100),(0,0),(0,501),(206,1)):
                with self.subTest(offset=offset,limit=limit),self.assertRaises(ValueError): self.queries.page('uid:501',query_id,offset,limit)
