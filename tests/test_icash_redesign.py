import hashlib
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from payment_promotions_monitor.adapters import Document
from payment_promotions_monitor.discovery import Crawler, CollectedDocument, Task
from payment_promotions_monitor.fetch import FetchResult
from payment_promotions_monitor.icash import catalogue_page, title_key
from payment_promotions_monitor.models import Activity, Evidence, RunResult
from payment_promotions_monitor.offer_scopes import member_script_url, member_terms_url
from payment_promotions_monitor.storage import Store


FIXTURES = Path(__file__).parent / 'fixtures' / 'icash'
MEMBER = 'https://www.icashpay.com.tw/event/memberbenefits/'
CATALOGUE = 'https://www.icashpay.com.tw/Activity?category=1'


def response(text, url=CATALOGUE):
    body = text.encode()
    return FetchResult(url, url, 200, body, text, 'text/html', hashlib.sha256(body).hexdigest())


def listing(number, title, *, next_page=2, css='newsCard__item', route='Activity', extra=''):
    return (f'<a class="{css}" href="/{route}/Detail/{number}"><p class="infoBox__name">{title}</p></a>'
            f'<a href="/{route}?category=1&amp;page={next_page}">{next_page}</a>' + extra)


class IcashRedesignTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 19, 10, tzinfo=ZoneInfo('Asia/Taipei'))
        self.provider = dict(id='icashpay', name='icash Pay', official_domains=['icashpay.com.tw'], sources=[])
        self.crawler = Crawler({'providers': [self.provider]}, self.now)

    def source(self):
        return Task(self.provider, '活動列表', 'activity_listing', CATALOGUE, CATALOGUE,
                    adapter='icash_listing', max_links=120)

    def test_external_member_loader_uses_document_relative_json_and_real_visible_cards(self):
        page = response((FIXTURES / 'member.html').read_text(), MEMBER)
        script_url = member_script_url(page.text, MEMBER)
        script = response((FIXTURES / 'member-modal.js').read_text(), script_url)
        terms_url = member_terms_url(script.text, MEMBER)
        self.assertEqual(terms_url, MEMBER + 'memberbenefits-data.json?v=20260326')
        terms = response((FIXTURES / 'member.json').read_text(), terms_url)
        task = Task(self.provider, '會員', 'activity_detail', MEMBER, MEMBER)
        with patch('payment_promotions_monitor.discovery.fetch_url', side_effect=[page, script, terms]) as fetch:
            collected = self.crawler._attempt(task)
        self.assertIsNotNone(collected)
        self.assertEqual([call.args[0] for call in fetch.call_args_list], [MEMBER, script_url, terms_url])
        metadata = collected.document.raw_json
        self.assertEqual(metadata['visible_count'], 11)
        self.assertEqual(metadata['unused_modal_ids'], ['06', '07'])
        self.assertEqual(metadata['member_script_sha256'], script.content_hash)
        self.assertNotIn('星巴克(已取消)', collected.document.text)
        activity = self.crawler._activity_from_document(collected)
        self.assertEqual(len(activity.offer_scopes), 11)
        self.assertFalse(activity.review_required)
        self.assertEqual(activity.quota_status, 'unknown_app_only')
        self.assertFalse(activity.quota_evidence_complete)
        self.assertEqual(activity.end_date, '2026-12-31')
        self.assertTrue(all(a.ok for a in self.crawler.attempts))

    def test_member_loader_missing_changed_or_commented_script_does_not_pass(self):
        for raw in ('<script src="js/unrelated.js"></script>',
                    '<!--<script src="js/memberbenefits-modal.js"></script>-->'):
            with self.assertRaisesRegex(ValueError, 'script link'):
                member_script_url(raw, MEMBER)
        with self.assertRaises(ValueError):
            member_terms_url('fetch(dynamicDataUrl)', MEMBER)
        with self.assertRaises(ValueError):
            member_terms_url('fetch("./memberbenefits-data.json?v=1");fetch("./memberbenefits-data.json?v=2")', MEMBER)

    def test_catalogue_reads_all_pages_without_navigation_or_external_cards(self):
        first = response(listing(101, '甲優惠', extra='<a href="/Activity?page=39">不同篩選</a>'))
        second = response(listing(102, '乙優惠', extra='<a class="newsCard__item" href="https://bank.example/card">銀行入口</a>'),
                          'https://www.icashpay.com.tw/Activity?category=1&page=2')
        with patch('payment_promotions_monitor.discovery.fetch_url', side_effect=[first, second]) as fetch:
            collected = self.crawler._attempt(self.source())
        self.assertIsNotNone(collected)
        self.assertEqual(fetch.call_args_list[1].args[0], second.final_url)
        tasks = self.crawler._discovered_tasks(collected)
        self.assertEqual([t.fetch_url.rsplit('/', 1)[-1] for t in tasks], ['101', '102'])
        accounting = self.crawler._catalogue_accounting['活動列表']
        self.assertTrue(accounting['pagination_complete'])
        self.assertEqual((accounting['pages'], accounting['records_total'], accounting['selected'], accounting['excluded']), (2, 3, 2, 1))
        self.assertEqual(self.crawler.attempts[-1].coverage_issue, 'linked_partner_terms_not_verified')

    def test_directory_merchant_hint_accepts_official_redirect_to_full_terms_title(self):
        old = 'https://www.icashpay.com.tw/advertMessage/view/id/2572'
        new = 'https://www.icashpay.com.tw/Activity/Detail/2292'
        page = response('<h1>指定銀行7-ELEVEN實體門市10%活動</h1><p>活動期間：2026/7/1-12/31</p>', new)
        page.requested_url = old
        task = Task(self.provider, '總覽子優惠', 'activity_detail', old, old, title_hint='7-ELEVEN 實體門市')
        with patch('payment_promotions_monitor.discovery.fetch_url', return_value=page):
            collected = self.crawler._attempt(task)
        self.assertIsNotNone(collected)
        self.assertEqual(task.display_url, new)

    def test_repeated_or_unavailable_catalogue_page_is_a_failure_not_complete_coverage(self):
        first = response(listing(101, '優惠'))
        for second in (first, RuntimeError('unavailable')):
            crawler = Crawler({'providers': [self.provider]}, self.now)
            with patch('payment_promotions_monitor.discovery.fetch_url', side_effect=[first, second]):
                self.assertIsNone(crawler._attempt(self.source()))
            self.assertFalse(crawler.attempts[-1].ok)
            self.assertNotIn('活動列表', crawler._catalogue_accounting)

    def test_invalid_page_bound_and_advertised_total_mismatch_fail_closed(self):
        with self.assertRaisesRegex(ValueError, 'pagination'):
            catalogue_page(response(listing(101, '優惠', next_page=1000)))
        first = response('<div>共5項結果</div>' + listing(101, '優惠', next_page=1))
        with patch('payment_promotions_monitor.discovery.fetch_url', return_value=first):
            self.assertIsNone(self.crawler._attempt(self.source()))
        self.assertFalse(self.crawler.attempts[-1].ok)

    def test_legacy_spa_uses_unique_catalogue_title_not_same_numeric_id(self):
        old = 'https://www.icashpay.com.tw/advertMessage/view/id/2587'
        current = 'https://www.icashpay.com.tw/Activity/Detail/2718'
        title = 'BEING spa單筆滿額最高回饋10%'
        self.crawler._icash_title_urls[title_key(title)] = {current}
        task = Task(self.provider, '複查', 'activity_detail', old, old, title_hint=title)
        doc = response(f'<h1>{title}</h1><p>活動期間：2026/11/1 - 2026/12/31</p>', current)
        with patch('payment_promotions_monitor.discovery.fetch_url', return_value=doc) as fetch:
            collected = self.crawler._attempt(task)
            activity = self.crawler._activity_from_document(collected)
            # Directory child links to the old URL are de-duplicated too.
            duplicate = Task(self.provider, '總覽子優惠', 'activity_detail', old, old, title_hint='BEING spa')
            self.assertIsNone(self.crawler._attempt(duplicate))
        fetch.assert_called_once()
        self.assertEqual(fetch.call_args.args[0], current)
        self.assertEqual(activity.url, current)
        self.assertTrue(any(e.kind == 'official_icash_url_alias' and e.source_url == old for e in activity.evidence))

    def test_ambiguous_catalogue_title_never_guesses_a_replacement(self):
        old = 'https://www.icashpay.com.tw/advertMessage/view/id/2587'
        self.crawler._icash_title_urls[title_key('同名活動')] = {'https://www.icashpay.com.tw/Activity/Detail/1', 'https://www.icashpay.com.tw/Activity/Detail/2'}
        task = Task(self.provider, '複查', 'activity_detail', old, old, title_hint='同名活動')
        with patch('payment_promotions_monitor.discovery.fetch_url', side_effect=RuntimeError('404')) as fetch:
            self.assertIsNone(self.crawler._attempt(task))
        self.assertEqual(fetch.call_args.args[0], old)

    def test_official_service_notices_are_not_new_promotions(self):
        for title in ('防詐騙提醒', '使用icash Pay跨行轉帳手續費收費標準說明'):
            url = 'https://www.icashpay.com.tw/Activity/Detail/2260'
            task = Task(self.provider, '活動列表', 'activity_detail', url, url)
            document = Document(url, title, title, [], 'proof')
            activity = self.crawler._activity_from_document(CollectedDocument(task, document, self.now.isoformat()))
            self.assertEqual(activity.record_kind, 'service_reference')
            self.assertFalse(activity.review_required)

    def test_scoped_terms_resolve_verified_old_url_alias(self):
        old = 'https://www.icashpay.com.tw/advertMessage/view/id/2587'
        new = 'https://www.icashpay.com.tw/Activity/Detail/2718'
        at = self.now.isoformat()
        leaf = Activity('icashpay', 'icash', 'spa', new, new, end_date='2026-12-31', fetched_at=at,
                        evidence=[Evidence(old, new, at, kind='official_icash_url_alias')])
        directory = Activity('icashpay', 'icash', '總覽', 'https://www.icashpay.com.tw/Activity/Detail/2363', '',
                             fetched_at=at, review_required=True, offer_scopes=[{'title': 'spa', 'terms_url': old, 'end_date': '2026-12-31'}])
        self.crawler._reconcile_offer_scopes([directory, leaf])
        self.assertEqual(directory.offer_scopes[0]['terms_url'], new)
        self.assertEqual(directory.offer_scopes[0]['verification'], 'linked_official_terms_verified')

    def test_alias_migration_preserves_quota_history_first_seen_and_one_record(self):
        old = 'https://www.icashpay.com.tw/advertMessage/view/id/2303'
        new = 'https://www.icashpay.com.tw/Activity/Detail/2310'
        previous_at, at = '2026-12-18T08:26:30+08:00', self.now.isoformat()
        previous = Activity('icashpay', 'icash', '活動', old, new, fetched_at=previous_at,
                            quota_status='sold_out', evidence=[Evidence(old, '活動贈點已額滿', previous_at)])
        current = Activity('icashpay', 'icash', '活動', new, new, fetched_at=at,
                           evidence=[Evidence(old, new, at, kind='official_icash_url_alias')])
        with tempfile.TemporaryDirectory() as folder, Store(Path(folder) / 'test.sqlite3') as store:
            store.upsert_activity(previous)
            store.connection.commit()
            with store.connection:
                store.reconcile_icash_aliases([current])
                store.merge_persistent_status([current])
                store.save_run(RunResult('alias-run', 'full', at, at, [current], []))
            rows = store.connection.execute('SELECT url, first_seen_at FROM activities').fetchall()
            self.assertEqual([(r['url'], r['first_seen_at']) for r in rows], [(new, previous_at)])
            self.assertEqual(current.quota_status, 'sold_out')
            self.assertTrue(any(e.excerpt == '活動贈點已額滿' for e in current.evidence))
            targets = store.load_recheck_targets()
            self.assertEqual(targets[0]['url_aliases'], [old])
            crawler = Crawler({'providers': [self.provider]}, self.now)
            crawler._initial_tasks('full', targets)
            self.assertEqual(crawler._icash_alias_urls[old], new)
            store.reconcile_icash_aliases([current])  # Repeated runs are idempotent.
            self.assertEqual(len(store.load_current()), 1)

    def test_alias_migration_rolls_back_with_failed_save(self):
        old = 'https://www.icashpay.com.tw/advertMessage/view/id/2587'
        new = 'https://www.icashpay.com.tw/Activity/Detail/2718'
        at = self.now.isoformat()
        previous = Activity('icashpay', 'icash', 'spa', old, old, fetched_at=at)
        current = Activity('icashpay', 'icash', 'spa', new, new, fetched_at=at,
                           evidence=[Evidence(old, new, at, kind='official_icash_url_alias')])
        with tempfile.TemporaryDirectory() as folder, Store(Path(folder) / 'test.sqlite3') as store:
            store.upsert_activity(previous)
            store.connection.commit()
            with self.assertRaises(RuntimeError):
                with store.connection:
                    store.reconcile_icash_aliases([current])
                    raise RuntimeError('save failed')
            self.assertEqual(store.load_current()[0].url, old)


if __name__ == '__main__':
    unittest.main()
