import hashlib
import json
import unittest
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

from payment_promotions_monitor.adapters import Document
from payment_promotions_monitor.discovery import Crawler, CollectedDocument, Task
from payment_promotions_monitor.fetch import FetchResult
from payment_promotions_monitor.media_evidence import public_content_hash, verified_reference
from payment_promotions_monitor.models import Activity, RunResult, SourceAttempt
from payment_promotions_monitor.offer_scopes import member_document, directory_scopes, paypay_document
from payment_promotions_monitor.official_review import jko_public_document
from payment_promotions_monitor.report import build_payload


class OfferScopesTests(unittest.TestCase):
    def response(self, text, url='https://www.icashpay.com.tw/event/memberbenefits/'):
        data = text.encode()
        return FetchResult(url, url, 200, data, text, 'text/html', hashlib.sha256(data).hexdigest())

    def member(self, extra='', entries=None):
        page = self.response('<p>活動期間：2026/7/1-12/31</p><div class="card"><p>單筆滿500折50</p><div data-id="01">優惠詳情</div></div>' + extra)
        terms = self.response(json.dumps(entries or [{'id': '01', 'title': '康是美', 'content': [{'type': 'text', 'value': '本券須全額使用icash Pay付款，每戶一次。'}]}, {'id': '02', 'title': '舊優惠(已取消)', 'content': [{'type': 'text', 'value': '2026/1/1-6/30'}]}]), page.final_url + 'memberbenefits-data.json')
        return member_document(page, terms)

    def test_hidden_cancelled_modals_are_not_current_offers(self):
        d = self.member('<!--<div class="card"><div data-id="02">已取消優惠</div></div>-->')
        self.assertEqual(len(d.raw_json['offer_scopes']), 1)
        self.assertEqual(d.raw_json['unused_modal_ids'], ['02'])
        self.assertNotIn('2026/1/1', d.text)
        self.assertIn('每戶一次', d.raw_json['offer_scopes'][0]['conditions'])

    def test_visible_unknown_modal_fails_closed(self):
        with self.assertRaisesRegex(ValueError, 'Unaccounted'):
            self.member('<div class="card"><div data-id="99">未知優惠</div></div>')

    def test_visible_expired_modal_is_not_extended_by_header(self):
        with self.assertRaisesRegex(ValueError, 'conflicts'):
            self.member(entries=[{'id': '01', 'title': '洗車', 'content': [{'type': 'text', 'value': '使用期限：2026/1/1-2026/6/30'}]}])

    def test_verified_public_terms_do_not_claim_personal_coupon_available(self):
        doc = self.member()
        p = {'id': 'icashpay', 'name': 'icash Pay', 'official_domains': ['icashpay.com.tw'], 'sources': []}
        now = datetime(2026, 12, 9, tzinfo=ZoneInfo('Asia/Taipei'))
        c = Crawler({'providers': [p]}, now)
        task = Task(p, '會員', 'activity_detail', doc.url, doc.url)
        a = c._activity_from_document(CollectedDocument(task, doc, now.isoformat()))
        self.assertFalse(a.review_required)
        self.assertEqual(a.quota_status, 'unknown_app_only')
        self.assertEqual(a.end_date, '2026-12-31')
        self.assertEqual(a.evidence[0].kind, 'official_modal_terms')

    def test_jko_current_actions_are_links_but_hidden_copies_are_not(self):
        frame = {'locale': 'zh-TW', 'schema': [{'id': 'current'}], 'values': {'zh-TW': {
            'current': {'items': [{'content': '2026/12/1-12/31 銀行優惠', 'urlOpenType': {'type': 1, 'value': 'https://mkt.jkopay.com/zh-TW/event/bank'}}]},
            'unused': {'items': [{'content': '舊活動', 'urlOpenType': {'value': 'https://old.example/'}}]}}}}
        stream = '8:' + json.dumps(frame) + '\n'
        raw = '<title>銀行總覽</title><script>self.__next_f.push([1,' + json.dumps(stream) + '])</script>'
        d = jko_public_document(self.response(raw, 'https://mkt.jkopay.com/zh-TW/campaign/finance'))
        self.assertEqual([u for u, _ in d.links], ['https://mkt.jkopay.com/zh-TW/event/bank'])
        self.assertEqual(len(d.raw_json['public_cards']), 1)

    def test_reference_semantics_ignore_script_bytes_but_not_terms(self):
        url = 'https://mkt.jkopay.com/zh-TW/event/service'
        d = Document(url, '服務', '公益捐款\nv2.1.0', [], 'old', {'public_render_complete': True, 'public_assets': []})
        p = {'verified_references': [{'url': url, 'source_sha256': 'old', 'public_content_sha256': public_content_hash(d)}]}
        self.assertIsNotNone(verified_reference(p, url, 'new-script', d))
        d.text += '\n消費限時回饋10%'
        self.assertIsNone(verified_reference(p, url, 'new-script', d))
        d.raw_json['public_render_complete'] = False
        self.assertIsNone(verified_reference(p, url, 'new-script', d))

    def test_specific_missing_catalogue_issue_is_not_counted_twice(self):
        now = datetime(2026, 12, 9, tzinfo=ZoneInfo('Asia/Taipei'))
        url = 'https://pay.line.me/portal/tw-lpm'
        p = {'id': 'linepaymoney', 'name': 'Money', 'sources': [{'name': '入口', 'role': 'activity_listing', 'url': url, 'coverage_scope': 'partial'}]}
        attempt = SourceAttempt('linepaymoney', 'Money', '入口', 'activity_listing', url, True, now.isoformat(), coverage_issue='incomplete_public_campaign_catalogue')
        run = RunResult('r', 'full', now.isoformat(), now.isoformat(), [], [attempt])
        result = build_payload(run, [], now, {'providers': [p]})
        self.assertEqual(len(result['coverage_gaps']), 1)
        self.assertEqual(result['coverage_by_provider']['linepaymoney']['discovery_status'], 'limited')

    def test_directory_card_periods_are_scoped_and_not_applied_to_leaf(self):
        url = 'https://www.icashpay.com.tw/advertMessage/view/id/2481'
        raw = '<article class="icash-offer-card"><h3>門市</h3><p>2026/7/1-12/31</p><a href="/advertMessage/view/id/1234">活動詳情</a></article>'
        d = directory_scopes(raw, Document(url, '總覽', '', [], 'proof'), 'icashpay')
        p = {'id': 'icashpay', 'name': 'icash', 'official_domains': ['icashpay.com.tw']}
        c = Crawler({'providers': [p]}, datetime(2026, 12, 9, tzinfo=ZoneInfo('Asia/Taipei')))
        task = Task(p, '總覽', 'activity_detail', url, url)
        leaf = c._discovered_tasks(CollectedDocument(task, d, c.now.isoformat()))[0]
        self.assertEqual(leaf.fetch_url, 'https://www.icashpay.com.tw/advertMessage/view/id/1234')
        self.assertEqual(leaf.start_date, '')
        self.assertEqual(leaf.end_date, '')

    def test_partner_month_notice_applies_only_to_configured_card_offer(self):
        now = datetime(2026, 12, 9, tzinfo=ZoneInfo('Asia/Taipei'))
        p = {'id': 'ipassmoney', 'name': 'iPASS', 'official_domains': ['o-bank.com', 'i-pass.com.tw']}
        url = 'https://www.i-pass.com.tw/Preferential/Detail/card'
        bank = 'https://www.o-bank.com/terms'
        c = Crawler({'providers': [p]}, now)
        t = Task(p, '銀行公告', 'announcement_detail', bank, url, adapter='official_partner_status')
        c.announcement_documents.append(CollectedDocument(t, Document(bank, '王道卡', '12月份活動已於12/07額滿', [], 'proof'), now.isoformat()))
        card = Activity('ipassmoney', 'iPASS', '王道卡5%', url, url)
        account = Activity('ipassmoney', 'iPASS', '王道帳戶600元', url + '-other', url + '-other')
        c._apply_announcements([card, account])
        self.assertEqual(card.quota_status, 'partial_sold_out')
        self.assertEqual(card.components[0]['period'], '12月')
        self.assertEqual(card.evidence[0].source_url, bank)
        self.assertEqual(account.quota_status, 'not_marked_full')

    def test_paypay_reads_only_public_literal_benefits(self):
        item = "{title: {prefix: '筆筆', highlight: '5.5%', suffix: '回饋',}, desc: '每人每月150元，總上限50000元',}"
        script = self.response("const promoList = ref([" + item + "]); const newCustomer = ref([" + item + "]); const pageTitle = '最高40%'; doNotExecute();")
        d = paypay_document(self.response('<h1>回饋攻略</h1>'), script)
        self.assertEqual(len(d.raw_json['offer_scopes']), 2)
        self.assertIn('150元', d.text)
        self.assertNotIn('40%', d.text)
        self.assertNotIn('doNotExecute', d.text)
        self.assertTrue(all(row['terms_url'] == d.url for row in d.raw_json['offer_scopes']))
        self.assertIsNone(d.raw_json['offer_scopes'][0]['end_date'])
        with self.assertRaisesRegex(ValueError, 'Unaccounted'):
            paypay_document(self.response('<h1>回饋攻略</h1>'), self.response(script.text.replace("desc: '每人每月150元，總上限50000元'", 'desc: loadUnknown()')))

    def test_supporting_javascript_is_never_a_promotion_or_service_card(self):
        p = {'id': 'pluspay', 'name': '全盈', 'official_domains': ['pluspay.com.tw'], 'sources': []}
        url = 'https://www.pluspay.com.tw/Content/lib/js/PayPayEvent.js'
        now = datetime(2026, 12, 9, tzinfo=ZoneInfo('Asia/Taipei'))
        c = Crawler({'providers': [p]}, now)
        task = Task(p, '歷史來源', 'activity_detail', url, url)
        a = c._activity_from_document(CollectedDocument(task, Document(url, '', 'const data = otherCode()', [], 'proof'), now.isoformat()))
        result = build_payload(RunResult('r', 'full', now.isoformat(), now.isoformat(), [a], []), [a], now, {'providers': [p]})
        self.assertEqual(result['summary']['included_non_expired'], 0)
        self.assertEqual(result['summary']['review_required'], 0)
        self.assertEqual(result['summary']['source_assets_excluded'], 1)
        self.assertEqual(result['reference_pages'], [])

    def test_partner_detail_and_canonical_offer_are_counted_once(self):
        target = 'https://www.i-pass.com.tw/Preferential/Detail/card'
        bank = 'https://www.o-bank.com/terms'
        p = {'id': 'ipassmoney', 'name': 'iPASS', 'sources': [{'adapter': 'official_partner_status', 'url': bank, 'display_url': target}]}
        now = datetime(2026, 12, 9, tzinfo=ZoneInfo('Asia/Taipei'))
        c = Crawler({'providers': [p]}, now)
        offer = Activity('ipassmoney', 'iPASS', '王道5%', target, target, end_date='2026-12-31')
        alias = Activity('ipassmoney', 'iPASS', '同檔主辦辦法', bank, bank, end_date='2026-12-31')
        c._collapse_partner_aliases([offer, alias])
        self.assertEqual(alias.record_kind, 'source_asset')
        self.assertEqual(alias.end_date, '2026-12-31')
        result = build_payload(RunResult('r', 'full', now.isoformat(), now.isoformat(), [offer, alias], []), [offer, alias], now, {'providers': [p]})
        self.assertEqual(result['summary']['included_non_expired'], 1)
        self.assertEqual(result['summary']['source_assets_excluded'], 1)
