import json
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo
from payment_promotions_monitor.dates import parse_date_range
from payment_promotions_monitor.official_review import title_deadline,jko_public_document,review_reason
from payment_promotions_monitor.fetch import FetchResult
from payment_promotions_monitor.discovery import Crawler,Task,CollectedDocument
from payment_promotions_monitor.adapters import Document
from payment_promotions_monitor.report import build_payload
from payment_promotions_monitor.models import RunResult

class ReviewResolutionTests(unittest.TestCase):
    def test_immediate_until_date_is_end_not_start(self):
        d=parse_date_range('活動期間：即日起 – 2025/9/14 (日) 23:59')
        self.assertIsNone(d.start);self.assertEqual(d.end.isoformat(),'2025-09-14');self.assertEqual(d.confidence,'high')
    def test_campaign_range_outranks_child_deadline(self):
        d=parse_date_range('活動期間：2026/10/1-2026/12/31\n子優惠：即日起至2026/10/31')
        self.assertEqual(d.start.isoformat(),'2026-10-01');self.assertEqual(d.end.isoformat(),'2026-12-31')
    def test_explicit_title_deadline_no_publication_guess(self):
        d=title_deadline('【新會員】2025/03/31前註冊')
        self.assertIsNone(d.start);self.assertEqual(d.end.isoformat(),'2025-03-31')
        self.assertIsNone(title_deadline('【玩樂】03/31前'))
        self.assertIsNone(title_deadline('2025/03/31最新公告'))
    def test_flight_json_extracts_public_content_without_editor_keys(self):
        tree=['$', 'div', None, {'editor':{'name':'internal-admin-name','showTime':['2020/1/1']},'content':'<p>優惠說明：滿500回50</p>'}]
        chunk='8:'+json.dumps(tree,ensure_ascii=False)+'\n'
        raw='<title>完整官方標題</title><meta name="description" content="2026/10/1-12/31 指定付款優惠"><script>self.__next_f.push([1,'+json.dumps(chunk,ensure_ascii=False)+'])</script>'
        d=jko_public_document(FetchResult('https://example.com','https://example.com',200,raw.encode(),raw,'text/html','proof'))
        self.assertIn('滿500回50',d.text);self.assertNotIn('internal-admin-name',d.text);self.assertNotIn('showTime',d.text)
        self.assertEqual(d.raw_json['official_primary_period'],['2026-10-01','2026-12-31'])
    def test_unanchored_metadata_date_not_authoritative_period(self):
        raw='<title>優惠</title><meta name="description" content="付款優惠，退貨期限2026/10/1-12/31">'
        d=jko_public_document(FetchResult('https://example.com','https://example.com',200,raw.encode(),raw,'text/html','proof'))
        self.assertIsNone(d.raw_json['official_primary_period'])
    def test_service_reference_excluded_from_activity_and_review_counts(self):
        p={'id':'famipay','name':'My FamiPay','official_domains':['family.com.tw'],'sources':[]}
        now=datetime(2026,12,5,tzinfo=ZoneInfo('Asia/Taipei'));c=Crawler({'providers':[p]},now)
        task=Task(p,'服務條款','activity_detail','https://nevent.family.com.tw/famiwallet/','https://www.family.com.tw/Marketing/zh/Event',adapter='famipay_service_reference',external_id='card')
        doc=Document(task.fetch_url,'Fami錢包', 'Fami錢包告知事項',[],'proof')
        a=c._activity_from_document(CollectedDocument(task,doc,now.isoformat()));self.assertFalse(a.review_required)
        from payment_promotions_monitor.models import Activity
        old=Activity('famipay','My FamiPay','舊卡片',task.display_url,task.display_url,external_id='card',review_required=True)
        merged=c._deduplicate([old,a]);self.assertEqual(len(merged),1);self.assertEqual(merged[0].record_kind,'service_reference')
        run=RunResult('test','full',now.isoformat(),now.isoformat(),[a],[])
        payload=build_payload(run,[a],now,{'providers':[p]})
        self.assertEqual(payload['summary']['included_non_expired'],0);self.assertEqual(payload['summary']['service_references_excluded'],1)
        self.assertEqual(len(payload['reference_pages']),1)
    def test_directory_reason_keeps_component_periods_separate(self):
        d=parse_date_range('活動日期：2026/7/1-12/31')
        reason=review_reason('ipassmoney','https://www.i-pass.com.tw/Preferential/Detail/GI2TSNQHW7ZKA64RZbVj','',d)
        self.assertTrue(reason.startswith('本頁彙整'));self.assertIn('子優惠',reason)

class ReviewSafetyTests(unittest.TestCase):
    def test_primary_public_month_range_overrides_hidden_old_period(self):
        raw='<title>會員任務</title><meta name="description" content="2026 10-12 月，每月完成精選任務"><p>舊子活動2024/1/1-2024/12/31</p>'
        d=jko_public_document(FetchResult('https://example.com','https://example.com',200,raw.encode(),raw,'text/html','proof'))
        self.assertEqual(d.raw_json['official_primary_period'],['2026-10-01','2026-12-31'])
    def test_unverified_historical_child_period_does_not_expire_current_page(self):
        p={'id':'jkopay','name':'街口','official_domains':['jkopay.com'],'sources':[]};now=datetime(2026,12,5,tzinfo=ZoneInfo('Asia/Taipei'));c=Crawler({'providers':[p]},now)
        t=Task(p,'test','activity_detail','https://mkt.jkopay.com/zh-TW/campaign/apple','https://mkt.jkopay.com/zh-TW/campaign/apple',adapter='jkopay_detail')
        a=c._activity_from_document(CollectedDocument(t,Document(t.fetch_url,'目前服務','目前服務介紹；舊子內容2025/1/1-2025/12/31',[],'proof'),now.isoformat()))
        self.assertNotEqual(a.lifecycle,'ended');self.assertTrue(a.review_required);self.assertIsNone(a.end_date)
    def test_short_route_null_id_merges_to_freshest_canonical_payload(self):
        import tempfile
        from pathlib import Path
        from payment_promotions_monitor.storage import Store
        from payment_promotions_monitor.models import Activity
        with tempfile.TemporaryDirectory() as d:
            db=Path(d)/'monitor.sqlite3';url='https://mkt.jkopay.com/zh-TW/event/temple'
            with Store(db) as store:
                store.upsert_activity(Activity('jkopay','街口','舊資料',url,url,external_id='temple',fetched_at='2026-08-31T08:00:00+08:00'))
                store.upsert_activity(Activity('jkopay','街口','新資料',url,url,fetched_at='2026-12-05T13:38:00+08:00',review_required=True))
                store.connection.commit()
            with Store(db) as store:
                rows=store.connection.execute("SELECT external_id,title,payload_json FROM activities WHERE provider_id='jkopay'").fetchall()
                self.assertEqual(len(rows),1);self.assertEqual(rows[0]['external_id'],'temple');self.assertEqual(rows[0]['title'],'新資料');self.assertEqual(json.loads(rows[0]['payload_json'])['external_id'],'temple')
