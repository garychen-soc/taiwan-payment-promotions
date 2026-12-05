from __future__ import annotations
import json
import unittest
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo
from payment_promotions_monitor.adapters import Document
from payment_promotions_monitor.discovery import Crawler,Task,CollectedDocument
from payment_promotions_monitor.fetch import FetchResult,resolve_official_redirect
from payment_promotions_monitor.models import Activity,RunResult,SourceAttempt
from payment_promotions_monitor.report import build_payload
from payment_promotions_monitor.catalogues import is_payment_service_notice

class RemainingCoverageTests(unittest.TestCase):
    def test_service_launch_notice_is_not_a_reward_offer(self):
        self.assertTrue(is_payment_service_notice('【行動支付】繳稅功能正式上線囉！'))
        self.assertTrue(is_payment_service_notice('臺北市立動物園門票付款購票上線囉！'))
        self.assertFalse(is_payment_service_notice('繳稅功能上線，消費享10%回饋'))
    def setUp(self):
        self.now=datetime(2026,12,5,13,tzinfo=ZoneInfo('Asia/Taipei'))
        self.tw={'id':'taiwanpay','name':'台灣Pay','official_domains':['taiwanpay.com.tw'],'sources':[]}
        self.task=Task(self.tw,'詳情','activity_detail','https://www.taiwanpay.com.tw/api/detail','https://www.taiwanpay.com.tw/event/old',adapter='taiwanpay_detail',external_id='old',title_hint='舊活動')

    def response(self,code,message='',detail=None):
        data={'header':{'returnCode':code,'returnMsg':message},'body':{'campaignDetail':detail} if detail else {}}
        text=json.dumps(data,ensure_ascii=False)
        return FetchResult(self.task.fetch_url,self.task.fetch_url,200,text.encode(),text,'application/json','proof')

    def test_explicit_official_withdrawal_is_not_a_transport_failure(self):
        c=Crawler({'providers':[self.tw]},self.now)
        with patch('payment_promotions_monitor.discovery.post_json_url',return_value=self.response('TF0200','該優惠活動已下架')) as post:
            document=c._attempt(self.task)
        a=c._activity_from_document(document)
        self.assertEqual(post.call_count,1)
        self.assertTrue(c.attempts[-1].ok)
        self.assertEqual(a.lifecycle,'withdrawn')
        self.assertEqual(a.quota_status,'unknown_withdrawn')
        self.assertFalse(a.quota_evidence_complete)
        self.assertIsNone(a.start_date)
        self.assertIsNone(a.end_date)
        self.assertEqual(a.evidence[0].excerpt,'TF0200：該優惠活動已下架')

    def test_same_code_without_explicit_withdrawal_remains_a_failure(self):
        c=Crawler({'providers':[self.tw]},self.now)
        with patch('payment_promotions_monitor.discovery.post_json_url',return_value=self.response('TF0200','系統忙碌')) as post:
            self.assertIsNone(c._attempt(self.task))
        self.assertEqual(post.call_count,2)
        self.assertFalse(c.attempts[-1].ok)

    def test_successful_reappearance_becomes_an_active_activity(self):
        detail={'systemSeq':'old','title':'舊活動','startDate':'2026-12-01','endDate':'2026-12-31','description':'活動期間：2026/12/1至2026/12/31。消費享5%回饋。'}
        c=Crawler({'providers':[self.tw]},self.now)
        with patch('payment_promotions_monitor.discovery.post_json_url',return_value=self.response('TF0000','成功',detail)):
            document=c._attempt(self.task)
        self.assertEqual(c._activity_from_document(document).lifecycle,'active')

    def test_withdrawn_history_is_separate_from_expired_and_current_offers(self):
        a=Activity('taiwanpay','台灣Pay','舊活動','https://www.taiwanpay.com.tw/event/old','https://www.taiwanpay.com.tw/api/detail',lifecycle='withdrawn',start_date='2026-12-01',end_date='2026-12-31',quota_status='unknown_withdrawn')
        run=RunResult('r','full',self.now.isoformat(),self.now.isoformat(),[a],[])
        p=build_payload(run,[a],self.now,{'providers':[self.tw]})
        self.assertEqual(p['summary']['included_non_expired'],0)
        self.assertEqual(p['summary']['expired_excluded'],0)
        self.assertEqual(p['summary']['official_withdrawn_excluded'],1)
        self.assertEqual(p['withdrawn_activities'][0]['lifecycle'],'withdrawn')

    def banner(self,targets):
        provider={'id':'opay','name':'歐付寶','official_domains':['opay.tw']}
        task=Task(provider,'活動入口','mixed_listing','https://www.opay.tw/Banner/Event','https://www.opay.tw/Banner/Event',adapter='opay_partner_listing',max_links=100)
        c=Crawler({'providers':[provider]},self.now)
        c.attempts.append(SourceAttempt('opay','歐付寶','活動入口','mixed_listing',task.fetch_url,True,self.now.isoformat()))
        links=[(f'https://p.opay.tw/code{i}','') for i in range(len(targets))]
        doc=CollectedDocument(task,Document(task.display_url,'活動','',links,'proof'),self.now.isoformat())
        with patch('payment_promotions_monitor.discovery.resolve_official_redirect',side_effect=[(t,302) for t in targets]),patch('payment_promotions_monitor.discovery.fetch_url') as fetch:
            c._discovered_tasks(doc)
            fetch.assert_not_called()
        return c,provider,task

    def test_official_terms_and_social_profile_close_the_actual_banner_gap(self):
        c,provider,task=self.banner(['https://www.opay.tw/Announcement/DetailAnnouncement?nID=1&utm_source=banner','https://www.instagram.com/opay_tw?utm_source=banner','https://www.opay.tw/Announcement/DetailAnnouncement?nID=2'])
        detail=Task(provider,'公告','announcement_detail','https://www.opay.tw/Announcement/DetailAnnouncement?nID=1','https://www.opay.tw/Announcement/DetailAnnouncement?nID=1',adapter='opay_detail',external_id='1')
        c.announcement_documents.append(CollectedDocument(detail,Document(detail.display_url,'活動','活動期間：2026/12/1至2026/12/31。消費享10%回饋。',[],'proof'),self.now.isoformat()))
        service=Task(provider,'公告','announcement_detail','https://www.opay.tw/news?id=2','https://www.opay.tw/news?id=2',adapter='opay_detail',external_id='2')
        c.announcement_documents.append(CollectedDocument(service,Document(service.display_url,'繳稅功能正式上線囉！','繳稅操作說明',[],'proof'),self.now.isoformat()))
        c._finalize_opay_banner_links()
        row=c._catalogue_accounting['活動入口']
        self.assertEqual((row['records_total'],row['selected'],row['excluded'],row['remaining']),(3,1,2,0))
        self.assertEqual(row['link_reviews'][0]['target_url'],'https://www.opay.tw/Announcement/DetailAnnouncement?nID=1')
        self.assertIsNone(c.attempts[0].coverage_issue)

    def test_missing_official_detail_does_not_clear_the_gap(self):
        c,provider,task=self.banner(['https://www.opay.tw/Announcement/DetailAnnouncement?nID=1'])
        c._finalize_opay_banner_links()
        self.assertEqual(c.attempts[0].coverage_issue,'official_partner_terms_unverified')
        self.assertEqual(c._catalogue_accounting['活動入口']['remaining'],1)

    def test_unknown_external_destination_stays_unconfirmed(self):
        c,provider,task=self.banner(['https://unverified.example/campaign'])
        c._finalize_opay_banner_links()
        self.assertEqual(c._catalogue_accounting['活動入口']['remaining'],1)
        with self.assertRaises(ValueError):resolve_official_redirect('https://unverified.example/campaign',['opay.tw'])

    def test_public_scope_limits_retain_reason_and_official_evidence(self):
        provider={'id':'piwallet','name':'Pi','sources':[{'name':'posts','role':'activity_listing','url':'https://web.piapp.com.tw/events/','coverage_scope':'partial'}],
                  'coverage_review':{'checked_at':self.now.isoformat(),'reason':'公開文章不能證明App限定優惠全收','evidence':[{'label':'官方活動','url':'https://web.piapp.com.tw/events/'}]}}
        run=RunResult('r','full',self.now.isoformat(),self.now.isoformat(),[],[])
        p=build_payload(run,[],self.now,{'providers':[provider]})
        g=p['coverage_gaps'][0]
        self.assertEqual(g['reason'],provider['coverage_review']['reason'])
        self.assertEqual(g['evidence'],provider['coverage_review']['evidence'])
        self.assertEqual(p['coverage_by_provider']['piwallet']['coverage_review']['checked_at'],self.now.isoformat())

if __name__=='__main__':unittest.main()

class LineMoneyTests(unittest.TestCase):
    def document(self, identity='LINE Pay Money(連加電子支付)', period='2026/9/30 16:00 - 2026/12/31 15:59 (GMT+00)'):
        from payment_promotions_monitor.catalogues import linepaymoney_document
        return linepaymoney_document('<h1>【LINE Pay Money】乘車碼月月回饋</h1><p>活動日期</p><p>'+period+'</p><p>任務進度</p><p>'+identity+'</p>', 'https://web-tw-pay.line.me/cms/event/test', 'proof')
    def test_period_uses_taipei_not_raw_utc_calendar_date(self):
        doc=self.document()
        self.assertEqual(doc.raw_json['official_period'],['2026-10-01','2026-12-31'])
        provider={'id':'linepaymoney','name':'LINE Pay Money','official_domains':['web-tw-pay.line.me'],'sources':[]}
        task=Task(provider,'活動','activity_detail',doc.url,doc.url,adapter='linepaymoney_detail')
        c=Crawler({'providers':[provider]},datetime(2026,12,5,tzinfo=ZoneInfo('Asia/Taipei')))
        a=c._activity_from_document(CollectedDocument(task,doc,c.now.isoformat()))
        self.assertEqual(a.start_date,'2026-10-01')
        self.assertEqual(a.quota_status,'unknown_app_only')
    def test_old_same_name_operator_is_rejected(self):
        with self.assertRaisesRegex(ValueError,'operator'):
            self.document('LINE Pay Money(一卡通電子票證)')
    def test_missing_public_period_fails_closed(self):
        with self.assertRaisesRegex(ValueError,'period'):
            self.document(period='活動日期請見App')
    def test_verified_but_expired_minor_offer_is_expired(self):
        doc=self.document(period='2026/7/31 16:00 - 2026/9/30 15:59 (GMT+00)')
        self.assertEqual(doc.raw_json['official_period'],['2026-08-01','2026-09-30'])
