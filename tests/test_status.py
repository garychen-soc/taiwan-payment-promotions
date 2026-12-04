from __future__ import annotations

import unittest
from datetime import date

from payment_promotions_monitor.status import analyze_quota, match_announcement


class QuotaStatusTests(unittest.TestCase):
    def test_limited_is_not_sold_out(self) -> None:
        result = analyze_quota("活動總回饋上限40萬點，送完為止；若額滿將另行公告。")
        self.assertEqual(result.status, "not_marked_full")

    def test_app_announcement_rule_is_not_sold_out(self) -> None:
        result = analyze_quota("名額額滿將於全支付APP公告，惟額滿公告之系統時間並不等同活動實際額滿之時間。")
        self.assertEqual(result.status, "unknown_app_only")

    def test_explicit_sold_out(self) -> None:
        result = analyze_quota("【額滿公告】本活動回饋已於2026/7/18全數額滿。", event_start=date(2026, 7, 1))
        self.assertEqual(result.status, "sold_out")
        self.assertEqual(result.sold_out_at, "2026-07-18")

    def test_conditional_phrases_do_not_trigger(self) -> None:
        for text in (
            "若額滿則停止回饋",
            "回饋額滿為止",
            "如達活動上限將提前結束",
            "請至 APP 留意當月是否已額滿",
            "舉例如下：小通消費1300元，10%回饋已達每人每月回饋上限100點。",
            "除已達各項活動回饋總金額上限外，可一併獲得所有優惠。",
            "TWQR花火狂歡Pay享10%回饋【每月額滿詳活動提醒】",
            "當活動頁面出現「已額滿」即代表已發送完畢。",
            "若交易成功後未收到悠遊付現金回饋券，除有其他活動辦法所指事由，即為本活動已額滿。",
        ):
            with self.subTest(text=text):
                self.assertEqual(analyze_quota(text).status, "not_marked_full")

    def test_official_title_marker_is_sold_out(self) -> None:
        self.assertEqual(analyze_quota("title: （活動額滿）市場回饋活動").status, "sold_out")

    def test_personal_stored_value_limit_is_not_campaign_exhaustion(self) -> None:
        text = ("本活動回饋金發送時，若悠遊付錢包儲值額度已達個人悠遊付帳戶儲值額度上限，"
                "將無法完成本活動回饋金發送。")
        result = analyze_quota(text)
        self.assertEqual(result.status, "not_marked_full")
        self.assertEqual(result.components, [])
        self.assertEqual(result.evidence_excerpt, "")
        self.assertEqual(analyze_quota(text + "\n本活動回饋已於2026/12/4全數額滿。").status, "sold_out")

    def test_eligibility_before_exhaustion_is_not_an_exhaustion_notice(self) -> None:
        text = "已於額滿前符合活動資格之參加者，仍依活動辦法及對應發放時程進行全點發放。"
        self.assertEqual(analyze_quota(text).status, "not_marked_full")
        notice = "（活動於2026/10/25已額滿）"
        result = analyze_quota(text + "\n" + notice)
        self.assertEqual(result.status, "sold_out")
        self.assertEqual(result.evidence_excerpt, notice)

    def test_app_sold_out_notice_is_app_only(self) -> None:
        result = analyze_quota("暑假遊韓20%回饋【電支機構APP額滿公告詳如活動提醒】")
        self.assertEqual(result.status, "unknown_app_only")

    def test_partial_month_and_component(self) -> None:
        result = analyze_quota("活動二7月份回饋已額滿，8、9月仍可參加。", event_start=date(2026, 7, 1))
        self.assertEqual(result.status, "partial_sold_out")
        self.assertEqual(result.components[0]["period"], "07月")
        self.assertEqual(result.components[0]["component"], "活動二")

    def test_month_total_cap_is_partial_not_whole_campaign(self) -> None:
        result = analyze_quota("9 月因活動總回饋上限已額滿，故 9 月消費不符合回饋資格。")
        self.assertEqual(result.status, "partial_sold_out")
        self.assertEqual(result.components[0]["period"], "09月")

    def test_numbered_benefit_exhaustion_keeps_other_benefits(self) -> None:
        for label in ("優惠二", "【優惠二】", "[優惠2]", "優惠 10"):
            with self.subTest(label=label):
                text = ("優惠一：綁定扣款任一筆，即享騎乘券50元。\n"
                        f"{label}：扣款享10%回饋 (消費享10%活動回饋上限已於2026/11/11 19:00額滿)")
                result = analyze_quota(text)
                self.assertEqual(result.status, "partial_sold_out")
                self.assertEqual(result.components[0]["component"], label.strip("【】[]"))
                self.assertEqual(result.sold_out_at, "2026-11-11")
                self.assertNotIn("period", result.components[0])

    def test_whole_event_notice_overrides_numbered_benefit(self) -> None:
        result = analyze_quota("優惠二回饋已額滿。\n本活動所有名額已全數額滿。")
        self.assertEqual(result.status, "sold_out")

    def test_inline_notice_keeps_numbered_heading_after_sentences(self) -> None:
        text = ("優惠一：夜市回饋10%，每月限量。\n"
                "(三)優惠三：使用付款碼享10%回饋。詳請見活動網頁。"
                "[本活動回饋上限已於2026/11/11 19:00額滿]")
        result = analyze_quota(text)
        self.assertEqual(result.status, "partial_sold_out")
        self.assertEqual(result.components[0]["component"], "優惠三")

    def test_benefit_scope_does_not_leak_to_another_line(self) -> None:
        result = analyze_quota("優惠二：消費享10%回饋。\n本活動回饋已於2026/11/11全數額滿。")
        self.assertEqual(result.status, "sold_out")

    def test_weekly_quota_is_partial_not_whole_campaign(self) -> None:
        result = analyze_quota("(首週回饋已額滿)，次週活動仍將繼續。")
        self.assertEqual(result.status, "partial_sold_out")
        self.assertEqual(result.components[0]["period"], "首週")

    def test_icash_monthly_bonus_does_not_exhaust_quarter(self) -> None:
        for merchant, stamp in (("Mister Donut", "2026/10/27 8:40"), ("COLD STONE", "2026/10/26 16:20")):
            text = (f"活動期間：2026/10/1至2026/12/31。\n{merchant}最高17%。\n"
                    f"2026年10月【icash Pay綁uniopen聯名卡筆筆10%】活動贈點已於{stamp}額滿\n"
                    "【uniopen聯名卡最高7%回饋】指定任務最高回饋7%。")
            with self.subTest(merchant=merchant):
                result = analyze_quota(text, event_start=date(2026, 10, 1))
                self.assertEqual(result.status, "partial_sold_out")
                self.assertEqual(result.components[0]["period"], "10月")
                self.assertIn("10%", result.components[0]["evidence"])
                self.assertEqual(result.sold_out_at, stamp[:10].replace("/", "-"))

    def test_exhaustion_date_is_not_monthly_scope(self) -> None:
        for stamp in ("2026/10/27", "2026年10月27日", "10月27日"):
            with self.subTest(stamp=stamp):
                self.assertEqual(analyze_quota(f"本活動回饋已於{stamp}全數額滿。透過App查看。").status, "sold_out")

    def test_long_component_and_early_bird_remain_partial(self) -> None:
        for scope in ("活動二", "早鳥回饋", "加碼"):
            with self.subTest(scope=scope):
                result = analyze_quota(scope + "指定用戶綁定銀行卡片消費享回饋" * 5 + "已於2026/10/28額滿。")
                self.assertEqual(result.status, "partial_sold_out")
                self.assertTrue(result.components)

    def test_daily_coupon_pool_is_not_entire_calendar(self) -> None:
        result = analyze_quota("11/1活動已於11/1 00:01:19額滿。11/2活動已於11/2 00:01:01額滿。")
        self.assertEqual(result.status, "partial_sold_out")
        self.assertEqual([c["period"] for c in result.components], ["11/1", "11/2"])

    def test_tax_inline_notices_keep_benefit_and_period(self) -> None:
        text = ("早鳥滿額贈：繳稅滿5,000元，每戶限贈1份，限量1,000名。【已於10/28(三)00:03額滿】\n"
                "【10/28~10/31筆筆回饋已於10/28(三)20:14:33額滿】\n"
                "滿額回饋禮：繳稅滿12,000元，每戶限贈1份。【已於10/28(三)15:38額滿】\n"
                "高額加碼禮：繳稅滿5萬元，限量1,500名。")
        result = analyze_quota(text)
        self.assertEqual(result.status, "partial_sold_out")
        self.assertEqual(len(result.components), 3)
        self.assertEqual(result.components[0]["component"], "早鳥")
        self.assertEqual(result.components[1]["period"], "10/28~10/31")
        self.assertEqual(result.components[2]["component"], "滿額回饋禮")

    def test_app_only_is_unknown(self) -> None:
        result = analyze_quota("回饋額滿資訊僅公告於悠遊付App，本網站不另行公告。")
        self.assertEqual(result.status, "unknown_app_only")
        self.assertFalse(result.evidence_complete)


class AnnouncementMatchingTests(unittest.TestCase):
    def test_same_month_previous_year_notice_does_not_exhaust_new_campaign(self) -> None:
        matched, method, _ = match_announcement(
            activity_url="https://example.com/current", activity_title="聖誕消費回饋",
            activity_text="活動期間：2026/12/1至2026/12/31。",
            announcement_url="https://example.com/old", announcement_title="聖誕消費回饋額滿公告",
            announcement_text="12月活動已額滿。official_publication_date: 2025-12-05")
        self.assertFalse(matched)
        self.assertEqual(method, "period_conflict")

    def test_generic_page_titles_do_not_match(self) -> None:
        matched, method, _ = match_announcement(
            activity_url="https://example.com/event/1",
            activity_title="活動訊息",
            activity_text="2026/7/1-8/31",
            announcement_url="https://example.com/event/2",
            announcement_title="活動訊息",
            announcement_text="另一活動已額滿",
        )
        self.assertFalse(matched)
        self.assertEqual(method, "insufficient")

    def test_event_id_match(self) -> None:
        matched, method, score = match_announcement(
            activity_url="https://example.com/event?EventId=89",
            activity_title="延三夜市回饋",
            activity_text="",
            announcement_url="https://example.com/news/1",
            announcement_title="全支付夜市活動額滿通知",
            announcement_text="EventId=89 已額滿",
        )
        self.assertTrue(matched)
        self.assertEqual(method, "event_id_or_url")
        self.assertEqual(score, 1.0)

    def test_event_id_prefix_does_not_match_longer_id(self) -> None:
        matched, _, _ = match_announcement(
            activity_url="https://example.com/event?EventId=8",
            activity_title="活動八",
            activity_text="",
            announcement_url="https://example.com/news/1",
            announcement_title="另一個活動公告",
            announcement_text="official_link: https://example.com/event?EventId=82 指定活動已額滿",
        )
        self.assertFalse(matched)

    def test_exact_link_without_event_id_matches(self) -> None:
        matched, method, _ = match_announcement(
            activity_url="https://example.com/events/summer?b=2&a=1",
            activity_title="夏日活動",
            activity_text="",
            announcement_url="https://example.com/news/1",
            announcement_title="公告",
            announcement_text="official_link: https://example.com/events/summer?a=1&b=2 回饋已額滿",
        )
        self.assertTrue(matched)
        self.assertEqual(method, "event_id_or_url")

    def test_normalized_title_with_matching_period(self) -> None:
        matched, method, _ = match_announcement(
            activity_url="https://example.com/event/2",
            activity_title="悠遊付「迺夜市最高35%回饋」",
            activity_text="活動期間：2026/7/1～2026/8/31",
            announcement_url="https://example.com/news/2",
            announcement_title="【額滿公告】悠遊付 迺夜市 7月週六加碼回饋已額滿",
            announcement_text="7月份週六加碼已額滿",
        )
        self.assertTrue(matched)
        self.assertEqual(method, "normalized_title_period")

    def test_different_period_does_not_match(self) -> None:
        matched, method, _ = match_announcement(
            activity_url="https://example.com/event/aug",
            activity_title="台灣Pay×OK超商",
            activity_text="活動期間：2026/8/1～2026/8/31",
            announcement_url="https://example.com/news/jul",
            announcement_title="台灣Pay×OK超商 7月回饋已額滿",
            announcement_text="2026年7月份已額滿",
        )
        self.assertFalse(matched)
        self.assertEqual(method, "period_conflict")


if __name__ == "__main__":
    unittest.main()
