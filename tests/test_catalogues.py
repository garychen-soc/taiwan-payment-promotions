from __future__ import annotations
import json
import unittest
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo
from payment_promotions_monitor.catalogues import jko_announcements, openwallet_rows, query_page, is_award_notice
from payment_promotions_monitor.discovery import Crawler, Task, CollectedDocument
from payment_promotions_monitor.adapters import Document
from payment_promotions_monitor.fetch import FetchResult

class OfficialCatalogueTests(unittest.TestCase):
    def test_award_notices_are_distinct_from_open_draw_campaigns(self):
        for title in ['活動中獎公告','活動得獎公告','中獎名單','抽獎結果','【活動贈獎公告】10月派發']:
            self.assertTrue(is_award_notice(title), title)
        self.assertFalse(is_award_notice('12月消費滿額抽獎活動'))
    def setUp(self):
        self.now = datetime(2026, 12, 5, tzinfo=ZoneInfo('Asia/Taipei'))
        self.provider = {'id':'piwallet', 'name':'Pi', 'official_domains':['piapp.com.tw']}
        self.crawler = Crawler({'providers':[self.provider]}, self.now)

    def response(self, records):
        text=json.dumps(records)
        return FetchResult('https://web.piapp.com.tw/api','https://web.piapp.com.tw/api',200,text.encode(),text,'application/json','fixture')

    def test_wordpress_reads_until_terminal_page_with_unique_ids(self):
        t=Task(self.provider,'posts','activity_listing','https://web.piapp.com.tw/api?per_page=2','https://web.piapp.com.tw/',adapter='pi_wordpress_listing',max_links=20)
        with patch('payment_promotions_monitor.discovery.fetch_url',side_effect=[self.response([{'id':1},{'id':2}]),self.response([{'id':3}])]) as fetch:
            result=self.crawler._attempt(t)
        self.assertIsNotNone(result)
        self.assertEqual(len(result.document.raw_json),3)
        self.assertEqual(fetch.call_count,2)
        self.assertIn('page=2',fetch.call_args_list[1].args[0])
        self.assertEqual(len(self.crawler.attempts),2)
        self.assertTrue(all(a.ok for a in self.crawler.attempts))

    def test_wordpress_repeated_page_is_not_claimed_complete(self):
        t=Task(self.provider,'posts','activity_listing','https://web.piapp.com.tw/api?per_page=2','https://web.piapp.com.tw/',adapter='pi_wordpress_listing')
        with patch('payment_promotions_monitor.discovery.fetch_url',side_effect=[self.response([{'id':1},{'id':2}]),self.response([{'id':1}])]):
            self.assertIsNone(self.crawler._attempt(t))
        self.assertFalse(self.crawler.attempts[-1].ok)
        self.assertIn('duplicate IDs',self.crawler.attempts[-1].error)

    def test_wordpress_short_response_must_match_advertised_total(self):
        t=Task(self.provider,'posts','activity_listing','https://web.piapp.com.tw/api?per_page=2','https://web.piapp.com.tw/',adapter='pi_wordpress_listing')
        response=self.response([{'id':1}]);response.catalogue_total=3;response.catalogue_pages=2
        with patch('payment_promotions_monitor.discovery.fetch_url',return_value=response):
            self.assertIsNone(self.crawler._attempt(t))
        self.assertIn('total does not reconcile',self.crawler.attempts[-1].error)

    def test_jko_embedded_notices_retain_content_and_hidden_state(self):
        data={'announce-1-visible':'TRUE','announce-1-name':'優惠額滿','announce-1-content':'活動二已額滿','announce-1-date':'2026/12/1',
              'announce-2-visible':'FALSE','announce-2-name':'隱藏','announce-2-content':'已額滿'}
        raw='<script id="__NEXT_DATA__" type="application/json">'+json.dumps({'props':{'pageProps':{'editorData':data}}})+'</script>'
        records=jko_announcements(raw)
        self.assertEqual(len(records),1)
        self.assertEqual(records[0]['content'],'活動二已額滿')
        with self.assertRaises(ValueError):jko_announcements('<html>loading</html>')

    def test_openwallet_keeps_bank_scope_and_ignores_commented_row(self):
        raw='''<h3>OPEN錢包</h3><table><!--<tr><td>OPEN錢包舊銀行</td><td>2025</td><td>已額滿</td><td>link</td></tr>-->
        <tr><td>OPEN錢包綁中信</td><td>2026/10/1-2026/12/31</td><td>滿300享10%<span>12月名額已額滿</span></td><td><a href="https://bank.example/">官方銀行</a></td></tr></table>'''
        records=openwallet_rows(raw,'https://www.7-11.com.tw/service/Pay.aspx/1000')
        self.assertEqual(len(records),1)
        self.assertIn('12月名額已額滿',records[0]['content'])
        self.assertEqual(records[0]['title'],'OPEN錢包綁中信')

    def test_api_page_query_preserves_filters(self):
        from urllib.parse import parse_qs,urlsplit
        result=query_page('https://web.piapp.com.tw/posts?categories=55&per_page=40','page',3)
        self.assertEqual(parse_qs(urlsplit(result).query),{'categories':['55'],'per_page':['40'],'page':['3']})

    def test_pi_notice_filter_accounts_for_every_catalogue_record(self):
        t=Task(self.provider,'notices','announcement_listing','https://web.piapp.com.tw/api?per_page=3','https://web.piapp.com.tw/',adapter='pi_wordpress_listing',max_links=20)
        records=[{'id':1,'link':'https://web.piapp.com.tw/a','title':{'rendered':'12月回饋額滿公告'},'excerpt':{'rendered':''}},
                 {'id':2,'link':'https://web.piapp.com.tw/b','title':{'rendered':'銀行系統維護通知'},'excerpt':{'rendered':'維護期間請查看回饋紀錄'}}]
        with patch('payment_promotions_monitor.discovery.fetch_url',return_value=self.response(records)):
            document=self.crawler._attempt(t)
        tasks=self.crawler._discovered_tasks(document)
        self.assertEqual(len(tasks),1)
        accounting=self.crawler._catalogue_accounting['notices']
        self.assertEqual((accounting['records_total'],accounting['selected'],accounting['excluded'],accounting['remaining']),(2,1,1,0))
        self.assertIsNone(self.crawler.attempts[-1].coverage_issue)

    def test_gamapay_award_images_and_system_notices_are_not_offers(self):
        provider={'id':'gamapay','name':'Gama','official_domains':['gamapay.com.tw']}
        t=Task(provider,'news','mixed_listing','https://www.gamapay.com.tw/api/NewsList','https://www.gamapay.com.tw/news_list.html',adapter='gamapay_listing',max_links=100)
        data={'ResultCode':'0000','Data':{'News':[{'Id':1,'Type':3,'Title':'【得獎名單公告】抽獎得獎名單'},
              {'Id':2,'Type':2,'Title':'系統維護'}, {'Id':3,'Type':1,'Title':'額滿公告'},
              {'Id':4,'Type':3,'Title':'12月消費享回饋'}, {'Id':5,'Type':3,'Title':'優惠活動中獎公告'}]}}
        tasks=self.crawler._discovered_tasks(CollectedDocument(t,Document(t.display_url,'news','',[],'fixture',data),self.now.isoformat()))
        self.assertEqual([x.external_id for x in tasks],['3','4'])
        self.assertEqual([x.role for x in tasks],['announcement_detail','activity_detail'])
        a=self.crawler._catalogue_accounting['news']
        self.assertEqual((a['records_total'],a['selected'],a['excluded'],a['remaining']),(5,2,3,0))

    def test_ezpay_reads_and_reconciles_public_ajax_pages(self):
        provider={'id':'ezpay','name':'ezPay','official_domains':['ezpay.com.tw']}
        task=Task(provider,'ez','mixed_listing','https://www.ezpay.com.tw/info/Announcement_ajax/search_lastest_news','https://www.ezpay.com.tw/news',adapter='ezpay_news_listing')
        pages=[{'status':'SUCCESS','result':{'page':n,'max_page':2,'count':2,'data':[{'AM_SYS_ID':str(n),'AM_TITLE':'公告','AM_CONTENT':'公開內容','post_data':str(n)}],'top_data':[]}} for n in [1,2]]
        with patch('payment_promotions_monitor.discovery.post_form_url',side_effect=[self.response(x) for x in pages]) as post:
            document=self.crawler._attempt(task)
        self.assertIsNotNone(document)
        self.assertEqual(len(document.document.raw_json['records']),2)
        self.assertEqual(post.call_count,2)
        self.assertEqual(bytes.fromhex(post.call_args_list[1].args[1]['send_data_']).decode(),'page=2&person=1')
        self.assertEqual(self.crawler._catalogue_accounting['ez']['remaining'],0)

    def test_ezpay_repeated_page_is_a_failure(self):
        provider={'id':'ezpay','name':'ezPay','official_domains':['ezpay.com.tw']}
        task=Task(provider,'ez','mixed_listing','https://www.ezpay.com.tw/api','https://www.ezpay.com.tw/news',adapter='ezpay_news_listing')
        page={'status':'SUCCESS','result':{'page':1,'max_page':2,'count':2,'data':[{'AM_SYS_ID':'1'}],'top_data':[]}}
        with patch('payment_promotions_monitor.discovery.post_form_url',return_value=self.response(page)):
            self.assertIsNone(self.crawler._attempt(task))
        self.assertIn('did not advance',self.crawler.attempts[-1].error)

    def test_opay_archive_pages_are_deduplicated_and_filtered(self):
        provider={'id':'opay','name':'OPay','official_domains':['opay.tw']}
        task=Task(provider,'opay','mixed_listing','https://www.opay.tw/announcement/moreannouncement','https://www.opay.tw/announcement/moreannouncement',adapter='opay_announcement_listing',max_links=200)
        htmls=['<select id="selectList"><option value="1">1</option><option value="2">2</option></select><a href="/announcement/DetailAnnouncement?nID=1">優惠活動</a>',
               '<a href="/announcement/DetailAnnouncement?nID=1">優惠活動</a><a href="/announcement/DetailAnnouncement?nID=2">銀行系統維護</a><a href="/announcement/DetailAnnouncement?nID=3">優惠活動中獎公告</a>']
        results=[FetchResult(task.fetch_url,task.fetch_url,200,h.encode(),h,'text/html','fixture') for h in htmls]
        with patch('payment_promotions_monitor.discovery.fetch_url',side_effect=results):
            document=self.crawler._attempt(task)
        tasks=self.crawler._discovered_tasks(document)
        self.assertEqual([t.external_id for t in tasks],['1'])
        accounting=self.crawler._catalogue_accounting['opay']
        self.assertEqual((accounting['pages'],accounting['records_total'],accounting['selected'],accounting['excluded']),(2,3,1,2))

    def test_opay_archive_does_not_accept_a_repeated_page(self):
        provider={'id':'opay','name':'OPay','official_domains':['opay.tw']}
        task=Task(provider,'opay','mixed_listing','https://www.opay.tw/news','https://www.opay.tw/news',adapter='opay_announcement_listing')
        h='<select id="selectList"><option value="2">2</option></select><a href="/announcement/DetailAnnouncement?nID=1">優惠</a>'
        result=FetchResult(task.fetch_url,task.fetch_url,200,h.encode(),h,'text/html','fixture')
        with patch('payment_promotions_monitor.discovery.fetch_url',return_value=result):
            self.assertIsNone(self.crawler._attempt(task))
        self.assertIn('any new announcement IDs',self.crawler.attempts[-1].error)

    def test_opay_historical_and_undated_notices_do_not_become_current_offers(self):
        provider={'id':'opay','name':'OPay','official_domains':['opay.tw']}
        for identifier,title,text in [('1','12月消費回饋','活動期間：2026/12/1至2026/12/31。消費享10%。'),
                                       ('2','歷史公告','活動期間：2016/1/1至2016/1/31。'),
                                       ('3','日期未明公告','活動額滿將另行公告。')]:
            task=Task(provider,'opay → notice','announcement_detail','https://www.opay.tw/news','https://www.opay.tw/news?id='+identifier,adapter='opay_detail',external_id=identifier,title_hint=title)
            self.crawler._discovered_tasks(CollectedDocument(task,Document(task.display_url,'網站通用標題',text,[],'fixture'),self.now.isoformat()))
        self.assertEqual(len(self.crawler.activity_documents),1)
        self.assertEqual(self.crawler.activity_documents[0].document.title,'12月消費回饋')

    def test_pluspay_inline_announcements_do_not_promote_expired_offers(self):
        provider={'id':'pluspay','name':'全盈','official_domains':['pluspay.com.tw']}
        task=Task(provider,'news','mixed_listing','https://www.pluspay.com.tw/api/Api/GetNewsList','https://www.pluspay.com.tw/News/activity',adapter='pluspay_news_listing',max_links=3000)
        data={'SysCode':'00','Data':[{'NewsNo':'1','NewsType':'活動消息','NewsTitle':'消費回饋','NewsContent':'活動期間：2026/12/1至2026/12/31。消費享5%回饋。'},
                                   {'NewsNo':'2','NewsType':'活動消息','NewsTitle':'舊活動','NewsContent':'活動期間：2025/1/1至2025/1/31。享5%。'},
                                   {'NewsNo':'3','NewsType':'活動消息','NewsTitle':'【活動贈獎公告】10月新戶禮派發','NewsContent':'活動期間：2026/1/1至2026/12/31。全年活動，10月獎勵已派發。'}]}
        doc=Document(task.display_url,'news','',[],'fixture',data)
        self.crawler._discovered_tasks(CollectedDocument(task,doc,self.now.isoformat()))
        self.assertEqual(len(self.crawler.announcement_documents),3)
        self.assertEqual(len(self.crawler.activity_documents),1)
        self.assertIn('pluspay-news-1',self.crawler.activity_documents[0].task.display_url)

if __name__=='__main__':unittest.main()
