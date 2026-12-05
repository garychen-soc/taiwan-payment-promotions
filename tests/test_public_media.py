import hashlib
import json
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo
from unittest.mock import patch
from payment_promotions_monitor.fetch import FetchResult
from payment_promotions_monitor.public_fragments import flight_records,render_jko,static_shadow_document
from payment_promotions_monitor.media_evidence import media_is_linked,verified_reference,apply_twqr_component_scope,twqr_terms_document,parking_terms_document
from payment_promotions_monitor.discovery import Crawler,Task,CollectedDocument
from payment_promotions_monitor.models import Activity,Evidence
from payment_promotions_monitor.adapters import Document

class PublicMediaTests(unittest.TestCase):
    def response(self,text,url='https://www.icashpay.com.tw/advertMessage/view/id/1'):
        data=text.encode();return FetchResult(url,url,200,data,text,'text/html',hashlib.sha256(data).hexdigest())
    def test_static_shadow_html_is_read_without_executing_script(self):
        r=self.response('<h1>官方活動</h1><script>shadow.innerHTML = `<p>活動期間：自2026/11/1起至2026/12/31</p><style>unrelated</style>`; doDangerousThing();</script>')
        d=static_shadow_document(r);self.assertIn('2026/11/1',d.text);self.assertNotIn('doDangerousThing',d.text);self.assertNotIn('unrelated',d.text)
    def test_interpolated_script_template_is_not_treated_as_complete_terms(self):
        d=static_shadow_document(self.response('<script>shadow.innerHTML = `<p>${loadPrivateData()}</p>`;</script>'))
        self.assertEqual(d.raw_json['static_shadow_fragments'],0)
    def test_adjacent_utf8_flight_text_records_preserve_boundaries(self):
        first='<p>領券期間</p>';second='<p>2026/12/1-12/25</p>'
        stream='17:T'+format(len(first.encode()),'x')+','+first+'18:T'+format(len(second.encode()),'x')+','+second+'8:'+json.dumps({'ok':True})+'\n'
        raw='<script>self.__next_f.push([1,'+json.dumps(stream)+'])</script>'
        records,refs=flight_records(raw);self.assertEqual(refs['17'],first);self.assertEqual(refs['18'],second);self.assertIn({'ok':True},records)
    def test_published_schema_beats_stale_designer_children(self):
        frame={'schema':[{'id':'root','children':[{'id':'copy'}]}],'locale':'zh-TW','values':{'zh-TW':{'root':{'children':[{'id':'obsolete'}]},'copy':{'content':'<p>活動期間：2026/12/1-12/31</p>'},'obsolete':{'content':'2024/1/1-12/31'}}}}
        stream='8:'+json.dumps(frame)+'\n';raw='<script>self.__next_f.push([1,'+json.dumps(stream)+'])</script>';r=render_jko(raw,'https://mkt.jkopay.com')
        self.assertIn('2026/12/1','\n'.join(r['texts']));self.assertNotIn('2024','\n'.join(r['texts']))
    def test_truncated_flight_text_fails_closed(self):
        raw='<script>self.__next_f.push([1,"17:Tff,short"])</script>'
        with self.assertRaises(ValueError):flight_records(raw)
    def test_media_link_normalizes_relative_and_unicode_paths(self):
        record={'url':'https://example.com/event/','asset_url':'https://example.com/images/%E5%84%AA%E6%83%A0.jpg'}
        self.assertTrue(media_is_linked('<img src="/images/優惠.jpg">',record));self.assertFalse(media_is_linked('<img src="https://other.example/images/優惠.jpg">',record))
    def test_reference_requires_exact_current_official_source_hash(self):
        p={'verified_references':[{'url':'https://example.com/service','source_sha256':'current'}]}
        self.assertIsNone(verified_reference(p,'https://example.com/service','changed'));self.assertIsNotNone(verified_reference(p,'https://example.com/service','current'))
    def test_changed_poster_never_uses_old_verified_period(self):
        p={'id':'icashpay','name':'icash','official_domains':['icashpay.com.tw'],'verified_media_dates':[{'url':'https://www.icashpay.com.tw/advertMessage/view/id/1','asset_url':'https://www.icashpay.com.tw/poster.jpg','sha256':'old','start_date':'2025-10-01','end_date':'2025-10-31','excerpt':'舊海報期間'}]}
        c=Crawler({'providers':[p]},datetime(2026,12,5,tzinfo=ZoneInfo('Asia/Taipei')));t=Task(p,'test','activity_detail',p['verified_media_dates'][0]['url'],p['verified_media_dates'][0]['url'])
        with patch('payment_promotions_monitor.discovery.fetch_url',side_effect=[self.response('<h1>活動</h1><img src="/poster.jpg">'),self.response('new poster','https://www.icashpay.com.tw/poster.jpg')]):
            d=c._attempt(t)
        a=c._activity_from_document(d);self.assertIsNone(a.end_date);self.assertTrue(a.review_required);self.assertIn('圖片已更新',a.review_reasons[0])
    def test_ipass_only_component_exhaustion_does_not_apply_to_gama(self):
        target=Activity('gamapay','橘子','優惠一10%','https://example.com/41','https://example.com/41')
        ref=Activity('ipassmoney','一卡通','25%','https://example.com/ipass','https://example.com/ipass',quota_status='partial_sold_out',components=[{'component':'優惠二','status':'sold_out'},{'component':'優惠三','status':'sold_out'}])
        apply_twqr_component_scope(target,ref,'2026-12-05T14:00:00+08:00');self.assertEqual(target.quota_status,'not_marked_full')
    def test_base_component_without_month_requires_scope_review(self):
        target=Activity('gamapay','橘子','優惠一','https://example.com/41','https://example.com/41')
        ref=Activity('ipassmoney','一卡通','總活動','https://example.com/ipass','https://example.com/ipass',components=[{'component':'優惠一','status':'sold_out'}])
        apply_twqr_component_scope(target,ref,'2026-12-05T14:00:00+08:00');self.assertTrue(target.review_required);self.assertNotEqual(target.quota_status,'sold_out')
    def test_twqr_gama_scope_excludes_ipass_extra_rate(self):
        text='<h1>最高15%</h1><p>| 活動時間 |</p><p>2026/5/1-2026/12/31</p><p>活動對象 橘子支付</p><p>優惠一：10%回饋，每月200元</p><p>優惠二：iPASS MONEY加碼5%</p>'
        p={'id':'gamapay'};t=Task(p,'test','activity_detail','https://example.com','https://example.com',title_hint='橘子支付10%',external_id='twqr-41')
        d=twqr_terms_document(self.response(text,'https://example.com'),t);self.assertNotIn('最高15%',d.text);self.assertIn('每月200元',d.text)

class MediaPeriodSafetyTests(unittest.TestCase):
    def response(self,text,url,digest=None):
        data=text.encode();return FetchResult(url,url,200,data,text,'text/html',digest or hashlib.sha256(data).hexdigest())
    def provider(self):
        url='https://www.icashpay.com.tw/advertMessage/view/id/2410';asset='https://www.icashpay.com.tw/poster.jpg'
        return {'id':'icashpay','name':'icash','official_domains':['icashpay.com.tw'],'sources':[],
            'verified_media_dates':[{'url':url,'asset_url':asset,'sha256':'confirmed','start_date':'2026-07-07','end_date':'2026-07-28','excerpt':'官方海報2026/7/7、7/14、7/21、7/28；只限指定日期。'}]}
    def test_matching_current_image_records_official_dates_and_evidence(self):
        p=self.provider();record=p['verified_media_dates'][0];now=datetime(2026,12,5,tzinfo=ZoneInfo('Asia/Taipei'));c=Crawler({'providers':[p]},now);t=Task(p,'test','activity_detail',record['url'],record['url'])
        with patch('payment_promotions_monitor.discovery.fetch_url',side_effect=[self.response('<h1>活動</h1><img src="/poster.jpg">',t.fetch_url),self.response('image',record['asset_url'],'confirmed')]):doc=c._attempt(t)
        a=c._activity_from_document(doc);self.assertEqual(a.end_date,'2026-07-28');self.assertEqual(a.lifecycle,'ended');self.assertEqual(a.evidence[0].kind,'official_image_terms')
    def test_removed_image_does_not_reuse_a_verified_period(self):
        p=self.provider();record=p['verified_media_dates'][0];c=Crawler({'providers':[p]},datetime(2026,12,5,tzinfo=ZoneInfo('Asia/Taipei')));t=Task(p,'test','activity_detail',record['url'],record['url'])
        with patch('payment_promotions_monitor.discovery.fetch_url',return_value=self.response('<h1>新活動</h1>',t.fetch_url)) as fetch:doc=c._attempt(t)
        a=c._activity_from_document(doc);self.assertEqual(fetch.call_count,1);self.assertIsNone(a.end_date);self.assertTrue(a.review_required)
    def test_historical_period_cannot_bypass_current_media_proof(self):
        p=self.provider();url=p['verified_media_dates'][0]['url'];c=Crawler({'providers':[p]},datetime(2026,12,5,tzinfo=ZoneInfo('Asia/Taipei')))
        tasks=c._initial_tasks('full',[{'provider_id':'icashpay','provider_name':'icash','title':'舊活動','url':url,'source_url':url,'start_date':'2026-07-07','end_date':'2026-07-28'}])
        self.assertEqual(tasks[0].start_date,'');self.assertEqual(tasks[0].end_date,'')
    def test_conditional_unannounced_cap_is_unknown_not_sold_out(self):
        p=self.provider();now=datetime(2026,12,5,tzinfo=ZoneInfo('Asia/Taipei'));c=Crawler({'providers':[p]},now);url='https://www.icashpay.com.tw/advertMessage/view/id/2582';t=Task(p,'test','activity_detail',url,url)
        text='活動期間：2026/11/1-2026/12/31\n如活動期間內已達活動總回饋上限，將依交易順序判定，不另行公告或通知。'
        a=c._activity_from_document(CollectedDocument(t,Document(url,'跨店累點',text,[],'proof'),now.isoformat()))
        self.assertEqual(a.quota_status,'unknown');self.assertFalse(a.quota_evidence_complete);self.assertFalse(a.review_required)

class ReviewedEncodingVariantTests(unittest.TestCase):
    provider = MediaPeriodSafetyTests.provider
    response = MediaPeriodSafetyTests.response
    def test_only_explicitly_reviewed_encoding_variant_is_accepted(self):
        p=self.provider();record=p['verified_media_dates'][0];record['reviewed_sha256_variants']=['reviewed-alternate'];now=datetime(2026,12,5,tzinfo=ZoneInfo('Asia/Taipei'));c=Crawler({'providers':[p]},now);t=Task(p,'test','activity_detail',record['url'],record['url'])
        with patch('payment_promotions_monitor.discovery.fetch_url',side_effect=[self.response('<h1>活動</h1><img src="/poster.jpg">',t.fetch_url),self.response('same poster different encoding',record['asset_url'],'reviewed-alternate')]):doc=c._attempt(t)
        a=c._activity_from_document(doc);self.assertEqual(a.end_date,'2026-07-28');self.assertEqual(a.evidence[0].content_hash,'reviewed-alternate')

class ConfirmedQuotaPersistenceTests(unittest.TestCase):
    def test_unknown_public_quota_does_not_erase_explicit_prior_exhaustion(self):
        import tempfile
        from pathlib import Path
        from payment_promotions_monitor.storage import Store
        with tempfile.TemporaryDirectory() as directory:
            url='https://www.icashpay.com.tw/event/current';proof=Evidence(url,'本活動名額已額滿','2026-12-01T10:00:00+08:00')
            old=Activity('icashpay','icash','活動',url,url,quota_status='sold_out',evidence=[proof])
            current=Activity('icashpay','icash','活動',url,url,quota_status='unknown',quota_evidence_complete=False)
            with Store(Path(directory)/'test.sqlite') as store:
                store.upsert_activity(old);store.merge_persistent_status([current])
            self.assertEqual(current.quota_status,'sold_out');self.assertIn(proof,current.evidence)
