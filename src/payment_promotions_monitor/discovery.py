from __future__ import annotations

import json
import hashlib
import html
import re
import time
import uuid
from dataclasses import dataclass
from datetime import date, datetime
from difflib import SequenceMatcher
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from .adapters import Document, external_id_from_url, parse_document, summarize_conditions
from .dates import DateRange, drop_implausible_dates, lifecycle_for, parse_date_range
from .fetch import FetchResult, canonical_url, fetch_url, is_allowed_url, post_json_url, post_form_url, resolve_official_redirect
from .html_extract import parse_html
from .models import Activity, Evidence, RunResult, SourceAttempt
from .official_review import jko_public_document, title_deadline, review_reason
from .public_fragments import static_shadow_document
from .offer_scopes import member_terms_url, member_script_url, member_document, directory_scopes, paypay_document
from .icash import catalogue_page as icash_catalogue_page, title_key as icash_title_key
from .media_evidence import matching_record, verified_reference, media_is_linked, attach_evidence, parking_terms_document, twqr_terms_document, apply_twqr_component_scope
from .status import analyze_quota, match_announcement
from .catalogues import query_page, jko_announcements, openwallet_rows, is_award_notice, is_payment_service_notice, linepaymoney_document


@dataclass(slots=True)
class Task:
    provider: dict[str, Any]
    source_name: str
    role: str
    fetch_url: str
    display_url: str
    title_hint: str = ""
    summary_hint: str = ""
    patterns: list[str] | None = None
    max_links: int = 12
    adapter: str = ""
    external_id: str = ""
    start_date: str = ""
    end_date: str = ""


@dataclass(slots=True)
class CollectedDocument:
    task: Task
    document: Document
    fetched_at: str


class Crawler:
    def __init__(
        self,
        config: dict[str, Any],
        now: datetime,
        *,
        timeout: float = 20.0,
        discovery_state: dict[str, Any] | None = None,
    ) -> None:
        self.config = config
        self.now = now
        self.timeout = timeout
        self.discovery_state = discovery_state or {}
        self.attempts: list[SourceAttempt] = []
        self.activity_documents: list[CollectedDocument] = []
        self.announcement_documents: list[CollectedDocument] = []
        self._seen_fetches: set[tuple[str, str]] = set()
        self._fullpay_scan_plans: dict[str, dict[str, Any]] = {}
        self._catalogue_accounting: dict[str, dict[str, Any]] = {}
        self._opay_banner_reviews: list[dict[str, Any]] = []
        self._opay_banner_source: Task | None = None
        self._icash_title_urls: dict[str, set[str]] = {}
        self._icash_alias_urls: dict[str, str] = {}

    @staticmethod
    def _task_identity(task: Task) -> tuple[str, str]:
        identity_url = canonical_url(task.fetch_url)
        if task.external_id:
            identity_url += f"#external_id={task.external_id}"
        return task.provider["id"], identity_url

    def _initial_tasks(self, mode: str, recheck_targets: list[dict[str, str]]) -> list[Task]:
        tasks: list[Task] = []
        probe_tasks: list[Task] = []
        for target in recheck_targets:
            current = urlsplit(target['url'])
            if (target['provider_id'] != 'icashpay' or current.hostname != 'www.icashpay.com.tw'
                    or not re.fullmatch(r'/Activity/Detail/\d+', current.path, re.I)):
                continue
            for alias in target.get('url_aliases', []):
                old = urlsplit(alias)
                if old.hostname == current.hostname and re.fullmatch(r'/advertMessage/view/id/\d+', old.path):
                    self._icash_alias_urls[canonical_url(alias)] = canonical_url(target['url'])
        providers = {item["id"]: item for item in self.config["providers"]}
        for provider in self.config["providers"]:
            for source in provider.get("sources", []):
                role = source["role"]
                if mode == "status" and role not in {
                    "announcement_listing",
                    "announcement_detail",
                    "mixed_listing",
                    "mixed_detail",
                    "status_page",
                    "taiwanpay_api_listing",
                } and source.get("adapter") not in {"famipay_listing"}:
                    continue
                if mode == "full" and source.get("adapter") == "fullpay_id_scan":
                    probe_tasks.extend(self._fullpay_probe_tasks(provider, source))
                    continue
                tasks.append(
                    Task(
                        provider=provider,
                        source_name=source["name"],
                        role=role,
                        fetch_url=source["url"],
                        display_url=source.get("display_url", source["url"]),
                        patterns=source.get("link_patterns"),
                        max_links=int(source.get("max_links", 12)),
                        adapter=source.get("adapter", ""),
                    )
                )
            if mode == "full":
                for seed in provider.get("seeds", []):
                    tasks.append(
                        Task(
                            provider=provider,
                            source_name=seed.get("name", "seed"),
                            role="activity_detail",
                            fetch_url=seed.get("fetch_url", seed["url"]),
                            display_url=seed["url"],
                            title_hint=seed.get("title", ""),
                            adapter=seed.get("adapter", ""),
                            external_id=seed.get("external_id", ""),
                            start_date=seed.get("start_date", ""),
                            end_date=seed.get("end_date", ""),
                        )
                    )
        if mode in {"full", "status"}:
            for target in recheck_targets:
                provider = providers.get(target["provider_id"])
                if not provider:
                    continue
                if mode == "full" and target["provider_id"] in {
                    "easywallet",
                    "ipassmoney",
                    "jkopay",
                    "openwallet",
                }:
                    # Their registered listing adapters enumerate the complete
                    # public catalogue and attach authoritative list metadata.
                    # Generic historical rechecks are queued before discovered
                    # details and would otherwise win de-duplication, dropping
                    # titles/dates that exist only on the listing.
                    continue
                source_url = target.get("source_url") or target["url"]
                if mode == "full" and target["provider_id"] == "opay" and "detailannouncement?" in source_url.lower():
                    # The complete official archive supplies the real title
                    # and determines whether an old notice is a current offer.
                    continue
                if target["provider_id"] == "famipay" or (
                    target["provider_id"] == "pxpay" and "GetEventList" in source_url
                ) or (
                    target["provider_id"] == "pluspay" and str(target.get("external_id", "")).startswith("pluspay-news-")
                ) or (
                    target["provider_id"] == "ezpay" and str(target.get("external_id", "")).startswith("ezpay-news-")
                ):
                    # These records are synthesized from their registered
                    # official listing/API adapters. Re-fetching the raw source
                    # as a generic detail would create a misleading duplicate;
                    # the registered adapters are the authoritative refresh
                    # path, while prior confirmed state remains in storage.
                    continue
                if target["provider_id"] == "taiwanpay":
                    adapter = "taiwanpay_detail"
                elif target["provider_id"] == "fullpay":
                    adapter = "fullpay_detail"
                elif target["provider_id"] == "easywallet":
                    adapter = "easywallet_detail"
                elif target["provider_id"] == "ipassmoney":
                    adapter = "ipass_detail"
                elif target["provider_id"] == "jkopay":
                    adapter = "jkopay_detail"
                elif target["provider_id"] == "linepaymoney" and "web-tw-pay.line.me/cms/event/" in source_url:
                    adapter = "linepaymoney_detail"
                elif target["provider_id"] == "gamapay" and str(target.get("external_id", "")).startswith("twqr-"):
                    adapter = "twqr_gamapay_detail"
                    source_url = target["url"]
                elif target["provider_id"] == "gamapay":
                    adapter = "gamapay_detail"
                    news_id = target.get("external_id") or external_id_from_url(target["url"])
                    if news_id and str(news_id).isdigit():
                        source_url = f"https://www.gamapay.com.tw/api/News/{news_id}"
                elif (
                    target["provider_id"] == "pxpay"
                    and "/campaign/pxpay-card/" in source_url
                ):
                    adapter = "pxmart_campaign_detail"
                else:
                    adapter = ""
                external_id = target.get("external_id") or ""
                fresh_period_required = bool(matching_record(provider, "verified_media_dates", target["url"])) or (
                    target["provider_id"] == "gamapay" and external_id == "4977")
                tasks.append(
                    Task(
                        provider=provider,
                        source_name="既有活動複查",
                        role="activity_detail",
                        fetch_url=source_url,
                        display_url=target["url"],
                        title_hint=target.get("title") or "",
                        # Stored dates cannot replace this run's required image
                        # digest or the linked organizer's live period evidence.
                        start_date="" if fresh_period_required else target.get("start_date") or "",
                        end_date="" if fresh_period_required else target.get("end_date") or "",
                        adapter=adapter,
                        external_id=external_id,
                    )
                )
        # Numeric probes run only after every registered source and seed has
        # had a chance. This keeps one provider's ID space from starving the
        # rest of the registry when a global crawl cap is configured.
        return tasks + probe_tasks

    def _fullpay_probe_tasks(
        self,
        provider: dict[str, Any],
        source: dict[str, Any],
    ) -> list[Task]:
        provider_id = str(provider["id"])
        raw_state = self.discovery_state.get(provider_id, {})
        if isinstance(raw_state, dict):
            previous_highest = max(0, int(raw_state.get("highest_valid_event_id", 0)))
            previous_frontier = max(0, int(raw_state.get("scan_frontier_event_id", 0)))
        else:  # backward-compatible with the original single-watermark state
            previous_highest = max(0, int(raw_state or 0))
            previous_frontier = previous_highest
        minimum = max(1, int(source.get("minimum_event_id", 1)))
        bootstrap_end = max(minimum, int(source.get("bootstrap_end_id", 160)))
        rescan_window = max(1, int(source.get("rescan_window", 128)))
        frontier_buffer = max(1, int(source.get("frontier_buffer", 32)))
        maximum_probe_ids = max(1, int(source.get("maximum_probe_ids", 220)))
        if previous_frontier:
            start = max(minimum, previous_frontier - rescan_window + 1)
            end = previous_frontier + frontier_buffer
        else:
            start = minimum
            end = bootstrap_end
        end = min(end, start + maximum_probe_ids - 1)
        self._fullpay_scan_plans[provider_id] = {
            "previous_highest": previous_highest,
            "previous_frontier": previous_frontier,
            "start": start,
            "end": end,
            "outcomes": {},
        }
        return [
            Task(
                provider=provider,
                source_name=f"{source['name']} → EventId {event_id}",
                role="activity_probe",
                fetch_url=(
                    "https://service.pxpayplus.com/px-advertise/web/activity/"
                    f"detail/{event_id}"
                ),
                display_url=(
                    "https://marketing.pxpayplus.com/pxplus_marketing_page/"
                    f"activity_content_page?EventId={event_id}"
                ),
                max_links=0,
                adapter="fullpay_id_probe",
                external_id=str(event_id),
            )
            for event_id in range(start, end + 1)
        ]

    def _record_fullpay_probe_outcome(self, task: Task, outcome: str) -> None:
        plan = self._fullpay_scan_plans.get(str(task.provider["id"]))
        if not plan or not task.external_id.isdigit():
            return
        event_id = int(task.external_id)
        if int(plan["start"]) <= event_id <= int(plan["end"]):
            plan["outcomes"][event_id] = outcome

    def _fullpay_discovery_state_updates(self) -> dict[str, dict[str, int]]:
        updates: dict[str, dict[str, int]] = {}
        for provider_id, plan in self._fullpay_scan_plans.items():
            expected = set(range(int(plan["start"]), int(plan["end"]) + 1))
            outcomes: dict[int, str] = plan["outcomes"]
            if expected - outcomes.keys() or any(value == "failure" for value in outcomes.values()):
                continue
            valid_ids = [event_id for event_id, value in outcomes.items() if value == "valid"]
            highest_valid = max([int(plan["previous_highest"]), *valid_ids])
            updates[provider_id] = {
                "highest_valid_event_id": highest_valid,
                "scan_frontier_event_id": max(int(plan["previous_frontier"]), int(plan["end"])),
            }
        return updates

    def _fullpay_discovery_scan_summary(self) -> dict[str, dict[str, Any]]:
        state_updates = self._fullpay_discovery_state_updates()
        summary: dict[str, dict[str, Any]] = {}
        for provider_id, plan in self._fullpay_scan_plans.items():
            expected = set(range(int(plan["start"]), int(plan["end"]) + 1))
            outcomes: dict[int, str] = plan["outcomes"]
            valid_ids = [event_id for event_id, value in outcomes.items() if value == "valid"]
            previous_highest = int(plan["previous_highest"])
            previous_frontier = int(plan["previous_frontier"])
            highest_valid = max([previous_highest, *valid_ids])
            update = state_updates.get(provider_id, {})
            summary[provider_id] = {
                "scan_start": int(plan["start"]),
                "scan_end": int(plan["end"]),
                "probed_count": len(outcomes),
                "valid_count": sum(value == "valid" for value in outcomes.values()),
                "empty_count": sum(value == "not_found" for value in outcomes.values()),
                "failure_count": sum(value == "failure" for value in outcomes.values())
                + len(expected - outcomes.keys()),
                "complete": not (expected - outcomes.keys())
                and all(value != "failure" for value in outcomes.values()),
                "previous_highest_valid_event_id": previous_highest,
                "highest_valid_event_id": highest_valid,
                "previous_scan_frontier_event_id": previous_frontier,
                "scan_frontier_event_id": int(update.get("scan_frontier_event_id", previous_frontier)),
                "frontier_advanced": int(update.get("scan_frontier_event_id", previous_frontier))
                > previous_frontier,
            }
        return summary

    def _fullpay_detail_is_expired(self, detail: dict[str, Any]) -> bool:
        value = str(detail.get("activity_end_time", ""))
        match = re.search(r"(\d{4})[./-](\d{1,2})[./-](\d{1,2})", value)
        if not match:
            return False
        try:
            return date(*(int(part) for part in match.groups())) < self.now.date()
        except ValueError:
            return False

    def _fetch_fullpay_detail(
        self,
        task: Task,
        fetched_at: str | None = None,
        *,
        initial_result: FetchResult | None = None,
        skip_expired_quota: bool = False,
    ) -> FetchResult:
        result = initial_result or fetch_url(
            task.fetch_url,
            task.provider["official_domains"],
            timeout=self.timeout,
            attempts=2,
        )
        payload = json.loads(result.text)
        detail = payload.get("data") if isinstance(payload, dict) else None
        if (
            not isinstance(payload, dict)
            or payload.get("code") != "0000"
            or not isinstance(detail, dict)
            or not str(detail.get("title", "")).strip()
            or not str(detail.get("activity_start_time", "")).strip()
            or not str(detail.get("activity_end_time", "")).strip()
        ):
            raise RuntimeError("Fullpay detail API validation failed")

        event_id = task.external_id or external_id_from_url(task.display_url)
        if not event_id or not event_id.isdigit():
            raise RuntimeError("Fullpay detail is missing a numeric EventId")
        quota_url = f"https://service.pxpayplus.com/px-advertise/web/activity/login_info/{event_id}"
        observed_at = fetched_at or self.now.isoformat()
        full_quota_time = ""
        quota_unavailable = False
        if skip_expired_quota and self._fullpay_detail_is_expired(detail):
            payload["public_quota_status"] = {
                "source_url": quota_url,
                "full_quota_time": "",
                "notice": "",
                "unavailable": False,
                "skipped": "expired_activity",
            }
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            return FetchResult(
                requested_url=result.requested_url,
                final_url=result.final_url,
                status_code=result.status_code,
                body=body,
                text=body.decode("utf-8"),
                content_type="application/json",
                content_hash=hashlib.sha256(body).hexdigest(),
            )
        try:
            quota_result = fetch_url(
                quota_url,
                task.provider["official_domains"],
                timeout=self.timeout,
                attempts=2,
            )
            quota_payload = json.loads(quota_result.text)
            quota_data = quota_payload.get("data") if isinstance(quota_payload, dict) else None
            if (
                not isinstance(quota_payload, dict)
                or quota_payload.get("code") != "0000"
                or not isinstance(quota_data, dict)
            ):
                raise RuntimeError("Fullpay public quota API validation failed")
            raw_full_quota_time = quota_data.get("full_quota_time")
            full_quota_time = raw_full_quota_time.strip() if isinstance(raw_full_quota_time, str) else ""
            self.attempts.append(
                SourceAttempt(
                    provider_id=task.provider["id"],
                    provider_name=task.provider["name"],
                    source_name=f"{task.source_name} → 公開額滿狀態",
                    role="status_page",
                    url=quota_url,
                    ok=True,
                    fetched_at=observed_at,
                    status_code=quota_result.status_code,
                    final_url=quota_result.final_url,
                )
            )
        except Exception as exc:
            quota_unavailable = True
            self.attempts.append(
                SourceAttempt(
                    provider_id=task.provider["id"],
                    provider_name=task.provider["name"],
                    source_name=f"{task.source_name} → 公開額滿狀態",
                    role="status_page",
                    url=quota_url,
                    ok=False,
                    fetched_at=observed_at,
                    error=f"{type(exc).__name__}: {exc}"[:1000],
                )
            )
        payload["public_quota_status"] = {
            "source_url": quota_url,
            "full_quota_time": full_quota_time,
            "notice": f"活動已達上限（官方公開狀態時間：{full_quota_time}）" if full_quota_time else "",
            "unavailable": quota_unavailable,
        }
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return FetchResult(
            requested_url=result.requested_url,
            final_url=result.final_url,
            status_code=result.status_code,
            body=body,
            text=body.decode("utf-8"),
            content_type="application/json",
            content_hash=hashlib.sha256(body).hexdigest(),
        )

    @staticmethod
    def _embedded_next_data(result: FetchResult) -> Document:
        match = re.search(
            r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
            result.text,
            re.I | re.S,
        )
        if not match:
            raise RuntimeError("PX Mart campaign page is missing __NEXT_DATA__")
        try:
            data = json.loads(match.group(1))
        except (TypeError, ValueError) as exc:
            raise RuntimeError("PX Mart campaign __NEXT_DATA__ is invalid") from exc
        if not isinstance(data, dict):
            raise RuntimeError("PX Mart campaign __NEXT_DATA__ has an unexpected shape")
        return Document(
            url=result.final_url,
            title="PX Pay 與信用卡",
            text="PX Pay 與信用卡官方活動列表",
            links=[],
            content_hash=result.content_hash,
            raw_json=data,
        )

    @staticmethod
    def _html_listing_document(result: FetchResult, title: str) -> Document:
        document = parse_document(result)
        return Document(
            url=document.url,
            title=document.title or title,
            text=document.text,
            links=document.links,
            content_hash=document.content_hash,
            raw_json={"html": result.text},
        )

    @staticmethod
    def _jkopay_document(result: FetchResult) -> Document:
        return jko_public_document(result)

    @staticmethod
    def _official_metadata_document(document: Document, task: Task) -> Document:
        metadata = "\n".join(
            value
            for value in (
                f"startDate: {task.start_date}" if task.start_date else "",
                f"endDate: {task.end_date}" if task.end_date else "",
                f"official_api_title: {task.title_hint}" if task.title_hint else "",
                f"official_api_summary: {task.summary_hint}" if task.summary_hint else "",
            )
            if value
        )
        if not metadata:
            return document
        text = f"{metadata}\n{document.text}" if document.text else metadata
        digest = hashlib.sha256(f"{document.content_hash}\n{metadata}".encode("utf-8")).hexdigest()
        return Document(
            url=document.url,
            title=task.title_hint or document.title,
            text=text,
            links=document.links,
            content_hash=digest,
            raw_json=document.raw_json,
        )

    def _attempt(self, task: Task) -> CollectedDocument | None:
        if task.provider['id'] == 'icashpay' and '/advertMessage/view/id/' in task.fetch_url:
            # The redesigned IDs are not the old IDs. Only a unique exact
            # title in this run's official catalogue may replace a legacy URL.
            matches = self._icash_title_urls.get(icash_title_key(task.title_hint), set())
            if canonical_url(task.fetch_url) in self._icash_alias_urls:
                task.fetch_url = self._icash_alias_urls[canonical_url(task.fetch_url)]
            elif len(matches) == 1:
                task.fetch_url = next(iter(matches))
        key = self._task_identity(task)
        if key in self._seen_fetches:
            return None
        self._seen_fetches.add(key)
        fetched_at = self.now.isoformat()
        try:
            if task.adapter == 'icash_listing':
                result = self._icash_catalogue(task, fetched_at)
            elif task.adapter == "ezpay_news_listing":
                result = self._ezpay_catalogue(task, fetched_at)
            elif task.adapter == "opay_announcement_listing":
                result = self._opay_catalogue(task, fetched_at)
            elif task.adapter == "pluspay_news_listing":
                result = post_json_url(task.fetch_url, {}, task.provider["official_domains"],
                                       timeout=self.timeout, extra_headers={"X-Requested-With": "XMLHttpRequest",
                                       "Referer": "https://www.pluspay.com.tw/News/"})
            elif task.adapter == "pi_wordpress_listing":
                result = self._paginated_catalogue(task, fetched_at)
            elif task.adapter == "fullpay_detail":
                result = self._fetch_fullpay_detail(task, fetched_at)
            elif task.adapter == "fullpay_id_probe":
                initial_result = fetch_url(
                    task.fetch_url,
                    task.provider["official_domains"],
                    timeout=self.timeout,
                    attempts=2,
                )
                initial_payload = json.loads(initial_result.text)
                if isinstance(initial_payload, dict) and initial_payload.get("code") == "2001":
                    self._record_fullpay_probe_outcome(task, "not_found")
                    self.attempts.append(
                        SourceAttempt(
                            provider_id=task.provider["id"],
                            provider_name=task.provider["name"],
                            source_name=task.source_name,
                            role=task.role,
                            url=task.fetch_url,
                            ok=True,
                            fetched_at=fetched_at,
                            status_code=initial_result.status_code,
                            final_url=initial_result.final_url,
                        )
                    )
                    return None
                result = self._fetch_fullpay_detail(
                    task,
                    fetched_at,
                    initial_result=initial_result,
                    skip_expired_quota=True,
                )
            elif task.adapter in {"taiwanpay_listing", "taiwanpay_detail"}:
                tx_id = "TF020109" if task.adapter == "taiwanpay_listing" else "TF020110"
                body = (
                    {"status": "0", "paymentType": "10"}
                    if task.adapter == "taiwanpay_listing"
                    else {"systemSeq": task.external_id}
                )
                result = None
                api_error = "unknown response"
                for _ in range(2):
                    payload = {
                        "header": {
                            "ctxSn": uuid.uuid4().hex,
                            "txDate": datetime.now(self.now.tzinfo).strftime("%Y%m%dT%H%M%S%z"),
                            "txId": tx_id,
                        },
                        "body": body,
                    }
                    try:
                        candidate = post_json_url(
                            task.fetch_url,
                            payload,
                            task.provider["official_domains"],
                            timeout=self.timeout,
                        )
                    except Exception as exc:
                        api_error = f"{type(exc).__name__}: {exc}"
                        continue
                    parsed_response = json.loads(candidate.text)
                    return_code = parsed_response.get("header", {}).get("returnCode")
                    return_message = str(parsed_response.get("header", {}).get("returnMsg", ""))
                    if (task.adapter == "taiwanpay_detail" and return_code == "TF0200"
                            and return_message == "該優惠活動已下架"):
                        unavailable = {"monitor_source_state": "withdrawn", "header": parsed_response["header"],
                            "body": {"campaignDetail": {"systemSeq": task.external_id,
                            "title": task.title_hint or "官方已下架的活動", "description": "官方回覆：該優惠活動已下架"}}}
                        raw = json.dumps(unavailable, ensure_ascii=False).encode()
                        result = FetchResult(candidate.requested_url, candidate.final_url, candidate.status_code,
                                             raw, raw.decode(), "application/json", hashlib.sha256(raw).hexdigest())
                        break
                    if return_code != "TF0000":
                        api_error = f"returnCode={return_code}"
                        continue
                    if task.adapter == "taiwanpay_detail":
                        detail = parsed_response.get("body", {}).get("campaignDetail", {})
                        returned_id = detail.get("systemSeq")
                        if returned_id != task.external_id:
                            api_error = f"requested {task.external_id}, received {returned_id}"
                            continue
                        returned_title = str(detail.get("title", ""))
                        if task.title_hint and returned_title and not self._titles_compatible(task.title_hint, returned_title):
                            fallback = {
                                "header": parsed_response.get("header", {}),
                                "body": {
                                    "campaignDetail": {
                                        "systemSeq": task.external_id,
                                        "title": task.title_hint,
                                        "description": task.title_hint,
                                        "startDate": task.start_date,
                                        "endDate": task.end_date,
                                        "monitor_review_required": "true",
                                        "monitor_note": "官方詳情與官方列表標題不一致；本輪採列表名稱與日期，未採詳情額滿文字。",
                                    }
                                },
                            }
                            fallback_body = json.dumps(fallback, ensure_ascii=False).encode("utf-8")
                            candidate = FetchResult(
                                requested_url=candidate.requested_url,
                                final_url=candidate.final_url,
                                status_code=candidate.status_code,
                                body=fallback_body,
                                text=fallback_body.decode("utf-8"),
                                content_type="application/json",
                                content_hash=hashlib.sha256(fallback_body).hexdigest(),
                            )
                    result = candidate
                    break
                if result is None:
                    raise RuntimeError(f"Taiwan Pay API validation failed: {api_error}")
            else:
                result = fetch_url(
                    task.fetch_url,
                    task.provider["official_domains"],
                    timeout=self.timeout,
                    attempts=2,
                )
            if task.adapter == 'icash_listing':
                data = json.loads(result.text)
                document = Document(task.fetch_url, task.source_name, '',
                    [(r['url'], r['title']) for r in data['rows'] if r['detail']], result.content_hash, data)
            elif task.adapter == "pxmart_campaign_listing":
                document = self._embedded_next_data(result)
            elif task.adapter == "famipay_listing":
                document = Document(
                    url=result.final_url,
                    title="全家官方活動列表",
                    text="全家便利商店官方活動列表",
                    links=[],
                    content_hash=result.content_hash,
                    raw_json={"html": result.text},
                )
            elif task.adapter in {"easywallet_listing", "ipass_listing", "jkopay_listing", "openwallet_listing", "jko_announcement_listing"}:
                document = self._html_listing_document(result, task.source_name)
            elif task.adapter == "jkopay_detail":
                document = self._jkopay_document(result)
            elif task.adapter == "gamapay_parking_terms":
                document = parking_terms_document(result, task)
            elif task.adapter == "twqr_gamapay_detail":
                document = twqr_terms_document(result, task)
            elif task.adapter == "linepaymoney_detail":
                document = linepaymoney_document(result.text, task.display_url, result.content_hash)
            elif task.adapter == "gamapay_detail":
                data = json.loads(result.text)
                if data.get("ResultCode") != "0000" or not isinstance(data.get("Data"), dict):
                    raise ValueError("Gama Pay detail API validation failed")
                detail = data["Data"]
                parsed = parse_html(str(detail.get("Content", "")), task.display_url)
                title = str(detail.get("Title", task.title_hint))
                if not parsed.text:
                    raise ValueError("Gama Pay detail has no public content")
                document = Document(task.display_url, title, title + "\n" + parsed.text,
                                    parsed.links, result.content_hash, data)
            elif task.provider["id"] == "pluspay" and task.display_url.endswith("/Content/Event/PayPay.html"):
                if not re.search(r'<script\b[^>]*src=["\']\./\.\./lib/js/PayPayEvent\.js["\']', result.text, re.I):
                    raise ValueError("Official PayPay public script link changed")
                script_url = "https://www.pluspay.com.tw/Content/lib/js/PayPayEvent.js"
                script = fetch_url(script_url, task.provider["official_domains"], timeout=self.timeout, attempts=2)
                self.attempts.append(SourceAttempt(task.provider["id"], task.provider["name"],
                    task.source_name + " → 公開回饋資料", "evidence_document", script_url, True,
                    fetched_at, status_code=script.status_code, final_url=script.final_url))
                document = paypay_document(result, script)
            elif task.provider["id"] == "icashpay" and "/event/memberbenefits" in task.display_url:
                script = None
                try:
                    terms_url = member_terms_url(result.text, result.final_url)
                except ValueError:
                    script_url = member_script_url(result.text, result.final_url)
                    script = fetch_url(script_url, task.provider['official_domains'], timeout=self.timeout, attempts=2)
                    self.attempts.append(SourceAttempt(task.provider['id'], task.provider['name'],
                        task.source_name + ' → 會員條款公開載入程式', 'evidence_document', script_url, True,
                        fetched_at, status_code=script.status_code, final_url=script.final_url))
                    terms_url = member_terms_url(script.text, result.final_url)
                terms = fetch_url(terms_url, task.provider["official_domains"], timeout=self.timeout, attempts=2)
                self.attempts.append(SourceAttempt(task.provider["id"], task.provider["name"],
                    task.source_name + " → 通路優惠完整條件", "evidence_document", terms_url, True,
                    fetched_at, status_code=terms.status_code, final_url=terms.final_url))
                document = member_document(result, terms)
                if script is not None:
                    document = attach_evidence(document, 'member_script_source', script.final_url)
                    document = attach_evidence(document, 'member_script_sha256', script.content_hash)
                    document.content_hash = hashlib.sha256((document.content_hash + script.content_hash).encode()).hexdigest()
            elif task.provider["id"] == "icashpay" and ("/advertMessage/view/" in task.display_url
                    or re.fullmatch(r'/Activity/Detail/\d+', urlsplit(result.final_url).path, re.I)):
                document = static_shadow_document(result)
            else:
                document = parse_document(result)
            if task.adapter == "official_partner_status":
                source = next((s for s in task.provider.get("sources", [])
                    if s.get("url") == task.fetch_url and s.get("adapter") == task.adapter
                    and s.get("display_url") == task.display_url), None)
                if (not source or not source.get("required_text")
                        or not all(value in document.text for value in source["required_text"])):
                    raise ValueError("Official partner status scope could not be verified")
            if task.adapter == "pi_wordpress_listing" and not isinstance(document.raw_json, list):
                raise RuntimeError("Pi wallet WordPress response is not a post list")
            if task.adapter in {"pxmart_quota_periods", "pxmart_quota_detail"}:
                quota_data = document.raw_json
                if (
                    not isinstance(quota_data, dict)
                    or quota_data.get("success") is not True
                    or not isinstance(quota_data.get("data"), list)
                ):
                    raise RuntimeError("PX Pay quota API validation failed")
            if task.adapter in {"pi_post_detail", "easywallet_detail", "ipass_detail", "opay_detail"}:
                document = self._official_metadata_document(document, task)
            document = directory_scopes(result.text, document, task.provider["id"])
            if (task.provider['id'] == 'icashpay' and '/advertMessage/view/id/' in task.display_url
                    and re.fullmatch(r'/Activity/Detail/\d+', urlsplit(document.url).path, re.I)):
                explicit_redirect = canonical_url(result.requested_url) == canonical_url(task.display_url)
                if not explicit_redirect and not self._titles_compatible(task.title_hint, document.title):
                    raise ValueError('icash legacy and current official titles do not match')
                document = attach_evidence(document, 'verified_icash_previous_url', task.display_url)
                self._icash_alias_urls[canonical_url(task.display_url)] = canonical_url(document.url)
                task.display_url = canonical_url(document.url)
            reference = verified_reference(task.provider, task.display_url, result.content_hash, document)
            if reference:
                document = attach_evidence(document, "verified_reference", reference)
            media = matching_record(task.provider, "verified_media_dates", task.display_url)
            if (media and media_is_linked(result.text, media)
                    and all(value in document.text for value in media.get("required_text", []))):
                try:
                    asset = fetch_url(media["asset_url"], task.provider["official_domains"], timeout=self.timeout, attempts=2)
                    self.attempts.append(SourceAttempt(task.provider["id"], task.provider["name"],
                        task.source_name + " → 官方圖片日期證據", "evidence_asset", media["asset_url"], True,
                        fetched_at, status_code=asset.status_code, final_url=asset.final_url))
                    if asset.content_hash in {media["sha256"], *media.get("reviewed_sha256_variants", [])}:
                        observed_media = dict(media, sha256=asset.content_hash)
                        document = attach_evidence(document, "verified_media_period", observed_media, media["excerpt"])
                    else:
                        document = attach_evidence(document, "media_review_issue", "官方圖片已更新，原日期證據不再適用；須重新讀圖。")
                except Exception as exc:
                    self.attempts.append(SourceAttempt(task.provider["id"], task.provider["name"],
                        task.source_name + " → 官方圖片日期證據", "evidence_asset", media["asset_url"], False,
                        fetched_at, error=type(exc).__name__))
                    document = attach_evidence(document, "media_review_issue", "官方圖片本輪無法讀取，日期證據尚未重新確認。")
            if task.adapter in {"fullpay_detail", "fullpay_id_probe"}:
                self._record_fullpay_probe_outcome(task, "valid")
            self.attempts.append(
                SourceAttempt(
                    provider_id=task.provider["id"],
                    provider_name=task.provider["name"],
                    source_name=task.source_name,
                    role=task.role,
                    url=task.fetch_url,
                    ok=True,
                    fetched_at=fetched_at,
                    status_code=result.status_code,
                    final_url=result.final_url,
                    discovered_count=1 if task.adapter == "fullpay_id_probe" else 0,
                )
            )
            return CollectedDocument(task=task, document=document, fetched_at=fetched_at)
        except Exception as exc:  # individual sources must not abort the run
            if task.adapter in {"fullpay_detail", "fullpay_id_probe"}:
                self._record_fullpay_probe_outcome(task, "failure")
            self.attempts.append(
                SourceAttempt(
                    provider_id=task.provider["id"],
                    provider_name=task.provider["name"],
                    source_name=task.source_name,
                    role=task.role,
                    url=task.fetch_url,
                    ok=False,
                    fetched_at=fetched_at,
                    error=f"{type(exc).__name__}: {exc}"[:1000],
                    coverage_issue="id_probe_incomplete" if task.adapter == "fullpay_id_probe" else None,
                )
            )
            return None

    @staticmethod
    def _titles_compatible(list_title: str, detail_title: str) -> bool:
        def normalize(value: str) -> str:
            value = re.sub(r"[（(【\[]\s*活動額滿\s*[）)】\]]", "", value)
            return re.sub(r"[^0-9a-z\u4e00-\u9fff]", "", value.lower())

        left = normalize(list_title)
        right = normalize(detail_title)
        if not left or not right:
            return True
        shorter, longer = sorted((left, right), key=len)
        return shorter in longer or SequenceMatcher(None, left, right).ratio() >= 0.55

    @staticmethod
    def _fullpay_event_id(url: str) -> str | None:
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.hostname != "marketing.pxpayplus.com":
            return None
        if parsed.path != "/pxplus_marketing_page/activity_content_page":
            return None
        values = parse_qs(parsed.query).get("EventId", [])
        event_id = values[0] if values else ""
        return event_id if event_id.isdigit() else None

    def _fullpay_activity_tasks(self, collected: CollectedDocument) -> list[Task]:
        task = collected.task
        current_id = task.external_id or self._fullpay_event_id(task.display_url)
        discovered: list[Task] = []
        seen_ids: set[str] = set()
        for url, anchor_text in collected.document.links:
            event_id = self._fullpay_event_id(url)
            if not event_id or event_id == current_id or event_id in seen_ids:
                continue
            seen_ids.add(event_id)
            display_url = (
                "https://marketing.pxpayplus.com/pxplus_marketing_page/"
                f"activity_content_page?EventId={event_id}"
            )
            discovered.append(
                Task(
                    provider=task.provider,
                    source_name=f"{task.source_name} → 全支付活動 {event_id}",
                    role="activity_detail",
                    fetch_url=f"https://service.pxpayplus.com/px-advertise/web/activity/detail/{event_id}",
                    display_url=display_url,
                    title_hint=anchor_text,
                    max_links=30,
                    adapter="fullpay_detail",
                    external_id=event_id,
                )
            )
        return discovered

    def _paginated_catalogue(self, task: Task, fetched_at: str) -> FetchResult:
        first = fetch_url(task.fetch_url, task.provider["official_domains"], timeout=self.timeout, attempts=2)
        rows = json.loads(first.text)
        if not isinstance(rows, list):
            raise ValueError("WordPress catalogue is not a post list")
        size = int(dict(parse_qs(urlsplit(task.fetch_url).query)).get("per_page", ["50"])[0])
        records = list(rows)
        page = 1
        while len(rows) == size:
            page += 1
            if page > 64:
                raise ValueError("WordPress catalogue did not reach a terminal page")
            url = query_page(task.fetch_url, "page", page)
            result = fetch_url(url, task.provider["official_domains"], timeout=self.timeout, attempts=2)
            rows = json.loads(result.text)
            if not isinstance(rows, list):
                raise ValueError("WordPress catalogue page is not a post list")
            records.extend(rows)
            self.attempts.append(SourceAttempt(
                provider_id=task.provider["id"], provider_name=task.provider["name"],
                source_name=f"{task.source_name} → page {page}", role="listing_page",
                url=url, ok=True, fetched_at=fetched_at, status_code=result.status_code, final_url=result.final_url))
        if len({str(r.get("id")) for r in records}) != len(records):
            raise ValueError("WordPress catalogue returned duplicate IDs across pages")
        if first.catalogue_total is not None and len(records) != first.catalogue_total:
            raise ValueError("WordPress catalogue total does not reconcile")
        if first.catalogue_pages is not None and page != max(1, first.catalogue_pages):
            raise ValueError("WordPress catalogue page count does not reconcile")
        self._catalogue_accounting[task.source_name] = {
            "provider_id": task.provider["id"], "source_name": task.source_name,
            "url": task.fetch_url, "pages": page, "records_total": len(records),
            "pagination_complete": True,
        }
        body = json.dumps(records, ensure_ascii=False).encode()
        return FetchResult(first.requested_url, first.final_url, first.status_code, body,
                           body.decode(), "application/json", hashlib.sha256(body).hexdigest())

    def _record_catalogue_page(self, task: Task, result: FetchResult, page: int, fetched_at: str) -> None:
        self.attempts.append(SourceAttempt(provider_id=task.provider["id"], provider_name=task.provider["name"],
            source_name=f"{task.source_name} → page {page}", role="listing_page", url=result.requested_url,
            ok=True, fetched_at=fetched_at, status_code=result.status_code, final_url=result.final_url))

    def _ezpay_catalogue(self, task: Task, fetched_at: str) -> FetchResult:
        first = None
        records = {}
        data_ids = set()
        pages = 1
        page = 1
        while page <= pages:
            encoded = f"page={page}&person=1".encode().hex().upper()
            result = post_form_url(task.fetch_url, {"send_data_": encoded}, task.provider["official_domains"], timeout=self.timeout)
            data = json.loads(result.text)
            if data.get("status") != "SUCCESS" or not isinstance(data.get("result"), dict):
                raise ValueError("ezPay public announcement API validation failed")
            listing = data["result"]
            if int(listing["page"]) != page:
                raise ValueError("ezPay announcement page index did not advance")
            if first is None:
                first = result
                pages, total = int(listing["max_page"]), int(listing["count"])
                if not 1 <= pages <= 128:
                    raise ValueError("ezPay public pagination exceeds the validated bound")
            elif (int(listing["max_page"]), int(listing["count"])) != (pages, total):
                raise ValueError("ezPay announcement totals changed during pagination")
            for record in listing.get("data", []):
                identifier = str(record["AM_SYS_ID"])
                if identifier in data_ids:
                    raise ValueError("ezPay returned duplicate rows across pages")
                data_ids.add(identifier)
                records[identifier] = record
            for record in listing.get("top_data") or []:
                records[str(record["AM_SYS_ID"])] = record
            if page > 1:
                self._record_catalogue_page(task, result, page, fetched_at)
            page += 1
        if len(data_ids) != total:
            raise ValueError("ezPay official announcement total does not reconcile")
        self._catalogue_accounting[task.source_name] = {
            "provider_id": task.provider["id"], "source_name": task.source_name, "url": task.fetch_url,
            "pages": pages, "records_total": len(records), "pagination_complete": True,
            "selected": len(records), "excluded": 0, "remaining": 0}
        public_keys = ("AM_SYS_ID", "AM_TITLE", "AM_CONTENT", "AM_RELEASE_DT", "AM_END_DT", "post_data")
        body = json.dumps({"records": [{k: r.get(k) for k in public_keys} for r in records.values()]}, ensure_ascii=False).encode()
        return FetchResult(first.requested_url, first.final_url, first.status_code, body,
                           body.decode(), "application/json", hashlib.sha256(body).hexdigest())

    def _opay_catalogue(self, task: Task, fetched_at: str) -> FetchResult:
        first = fetch_url(task.fetch_url, task.provider["official_domains"], timeout=self.timeout, attempts=2)
        options = re.search(r'<select[^>]+id=["\']selectList["\'][^>]*>(.*?)</select>', first.text, re.S | re.I)
        page_numbers = re.findall(r'value=["\'](\d+)["\']', options[1]) if options else []
        if not page_numbers:
            page_numbers = re.findall(r'moreannouncement\?pageNo=(\d+)', first.text, re.I)
        pages = max([1, *map(int, page_numbers)])
        if pages > 150:
            raise ValueError("OPay announcement archive exceeds the validated bound")
        chunks = [first.text]
        known = set(re.findall(r'DetailAnnouncement\?nID=(\d+)', first.text, re.I))
        for page in range(2, pages + 1):
            url = query_page("https://www.opay.tw/Announcement/MoreAnnouncement", "pageNo", page)
            result = fetch_url(url, task.provider["official_domains"], timeout=self.timeout, attempts=2)
            ids = set(re.findall(r'DetailAnnouncement\?nID=(\d+)', result.text, re.I))
            if not ids - known:
                raise ValueError("OPay archive page did not expose any new announcement IDs")
            known.update(ids)
            chunks.append(result.text)
            self._record_catalogue_page(task, result, page, fetched_at)
        self._catalogue_accounting[task.source_name] = {
            "provider_id": task.provider["id"], "source_name": task.source_name, "url": task.fetch_url,
            "pages": pages, "records_total": len(known), "pagination_complete": True}
        body = "\n".join(chunks).encode()
        return FetchResult(first.requested_url, first.final_url, first.status_code, body,
                           body.decode(), "text/html", hashlib.sha256(body).hexdigest())

    def _icash_catalogue(self, task: Task, fetched_at: str) -> FetchResult:
        first = fetch_url(task.fetch_url, task.provider['official_domains'], timeout=self.timeout, attempts=2)
        first_rows, page_numbers = icash_catalogue_page(first)
        rows = {r['url']: r for r in first_rows}
        signatures = {tuple(r['url'] for r in first_rows)}
        pages = max(page_numbers)
        for page in range(2, pages + 1):
            result = fetch_url(query_page(task.fetch_url, 'page', page),
                task.provider['official_domains'], timeout=self.timeout, attempts=2)
            items, numbers = icash_catalogue_page(result)
            if max(numbers) != pages:
                raise ValueError('icash catalogue pagination changed during collection')
            signature = tuple(r['url'] for r in items)
            if signature in signatures:
                raise ValueError('icash catalogue repeated a previous page')
            signatures.add(signature)
            rows.update((r['url'], r) for r in items)
            self._record_catalogue_page(task, result, page, fetched_at)
        total = re.search(r'共\s*(\d+)\s*項結果', parse_html(first.text, first.final_url).text)
        if total and int(total[1]) != len(rows):
            raise ValueError('icash catalogue total does not match complete pagination')
        selected = [r for r in rows.values() if r['detail'] and is_allowed_url(r['url'], task.provider['official_domains'])]
        if urlsplit(task.fetch_url).path.lower() == '/activity':
            for row in selected:
                self._icash_title_urls.setdefault(icash_title_key(row['title']), set()).add(row['url'])
        self._catalogue_accounting[task.source_name] = {
            'provider_id': task.provider['id'], 'source_name': task.source_name, 'url': task.fetch_url,
            'pages': pages, 'records_total': len(rows), 'pagination_complete': True,
            'selected': min(len(selected), task.max_links),
            'excluded': len(rows) - len(selected), 'remaining': max(0, len(selected) - task.max_links),
            'excluded_records': [dict(r, reason='官方入口已列出；跨站或非標準詳情，未由本擷取器完整核驗；不據此判定無優惠')
                                 for r in rows.values() if r not in selected]}
        body = json.dumps({'rows': list(rows.values())}, ensure_ascii=False).encode()
        return FetchResult(first.requested_url, first.final_url, first.status_code, body,
                           body.decode(), 'application/json', hashlib.sha256(body).hexdigest())

    def _set_discovery_result(self, task: Task, discovered_count: int, *, total_count: int | None = None) -> None:
        total = discovered_count if total_count is None else total_count
        for attempt in reversed(self.attempts):
            if attempt.provider_id == task.provider["id"] and canonical_url(attempt.url) == canonical_url(task.fetch_url):
                attempt.discovered_count = discovered_count
                if total == 0:
                    attempt.coverage_issue = "listing_zero_discovery"
                elif total > task.max_links:
                    attempt.coverage_issue = "listing_reached_max_links"
                break

    @staticmethod
    def _wordpress_rendered(value: object) -> str:
        rendered = value.get("rendered", "") if isinstance(value, dict) else value
        if not isinstance(rendered, str):
            return ""
        parsed = parse_html(html.unescape(rendered), "https://web.piapp.com.tw/")
        return html.unescape(parsed.text).strip()

    def _pi_post_tasks(self, collected: CollectedDocument) -> list[Task]:
        task = collected.task
        records = collected.document.raw_json
        if not isinstance(records, list):
            self._set_discovery_result(task, 0)
            return []
        discovered: list[Task] = []
        seen: set[str] = set()
        next_role = "announcement_detail" if task.role == "announcement_listing" else "activity_detail"
        inline_count = 0
        eligible_total = 0
        for record in records:
            if not isinstance(record, dict):
                continue
            url = str(record.get("link", "")).strip()
            if not url or not is_allowed_url(url, task.provider["official_domains"]):
                continue
            normalized = canonical_url(url)
            if normalized in seen:
                continue
            seen.add(normalized)
            title = self._wordpress_rendered(record.get("title"))
            summary = self._wordpress_rendered(record.get("excerpt"))
            if next_role == "activity_detail" and is_award_notice(title):
                continue
            if (next_role == "announcement_detail"
                    and re.search(r"系統升級|系統維護|服務維護|付款恢復", title)
                    and not re.search(r"額滿|活動終止|停止回饋", title)):
                continue
            if next_role == "announcement_detail" and not re.search(
                r"額滿|回饋|名額|優惠|加碼|活動|贈|折|P幣|點數", title + summary
            ):
                continue
            if next_role == "announcement_detail" and record.get("date"):
                summary += "\nofficial_publication_date: " + str(record["date"])
            eligible_total += 1
            if eligible_total > task.max_links:
                continue
            content = self._wordpress_rendered(record.get("content"))
            if content:
                inline_task = Task(provider=task.provider, source_name=task.source_name,
                                   role=next_role, fetch_url=task.fetch_url, display_url=url,
                                   title_hint=title, external_id=str(record.get("id", "")))
                self._inline_record(collected, inline_task, title, f"{title}\n{content}")
                inline_count += 1
                continue
            summary_dates = (
                parse_date_range(f"活動期間：{summary}")
                if summary
                else DateRange(None, None, "none")
            )
            discovered.append(
                Task(
                    provider=task.provider,
                    source_name=f"{task.source_name} → {title[:80] or '官方文章'}",
                    role=next_role,
                    fetch_url=url,
                    display_url=url,
                    title_hint=title,
                    summary_hint=summary,
                    adapter="pi_post_detail",
                    external_id=str(record.get("id", "")),
                    start_date=summary_dates.start.isoformat() if summary_dates.start and summary_dates.end else "",
                    end_date=summary_dates.end.isoformat() if summary_dates.start and summary_dates.end else "",
                )
            )
        selected_count = len(discovered) + inline_count
        if task.source_name in self._catalogue_accounting:
            self._catalogue_accounting[task.source_name].update(
                selected=selected_count, excluded=len(records) - eligible_total,
                remaining=eligible_total - selected_count,
                exclusion_reason="not_a_promotion_or_quota_notice")
        self._set_discovery_result(task, selected_count, total_count=eligible_total)
        return discovered

    def _inline_record(self, collected: CollectedDocument, task: Task, title: str, text: str) -> None:
        parsed = parse_html(text, task.display_url)
        raw = text.encode()
        item = CollectedDocument(task, Document(task.display_url, title, parsed.text, parsed.links,
                                  hashlib.sha256(raw).hexdigest()), collected.fetched_at)
        if task.role == "announcement_detail":
            self.announcement_documents.append(item)
        else:
            self.activity_documents.append(item)

    def _collect_jko_announcements(self, collected: CollectedDocument) -> None:
        task = collected.task
        records = jko_announcements(self._listing_html(collected.document))
        for record in records:
            url = task.display_url + "#announce-" + record["id"]
            child = Task(provider=task.provider, source_name=task.source_name, role="announcement_detail",
                         fetch_url=task.fetch_url, display_url=url, external_id="announce-" + record["id"])
            self._inline_record(collected, child, record["title"], record["title"] + "\n" + record["content"]
                                + "\nofficial_publication_date: " + record["date"])
        self._set_discovery_result(task, len(records), total_count=len(records))

    def _collect_openwallet(self, collected: CollectedDocument) -> None:
        task = collected.task
        records = openwallet_rows(self._listing_html(collected.document), task.display_url)
        for record in records:
            external_id = "openwallet-" + hashlib.sha256(record["title"].encode()).hexdigest()[:12]
            url = task.display_url + "#" + external_id
            child = Task(provider=task.provider, source_name=task.source_name, role="activity_detail",
                         fetch_url=task.fetch_url, display_url=url, external_id=external_id)
            text = record["title"] + "\n活動期間：" + record["period"] + "\n" + record["content"]
            self._inline_record(collected, child, record["title"], text)
        self._set_discovery_result(task, len(records), total_count=len(records))

    def _gamapay_tasks(self, collected: CollectedDocument) -> list[Task]:
        task = collected.task
        data = collected.document.raw_json
        if not isinstance(data, dict) or data.get("ResultCode") != "0000":
            raise ValueError("Gama Pay official news API validation failed")
        records = data.get("Data", {}).get("News")
        if not isinstance(records, list):
            raise ValueError("Gama Pay official news list is missing")
        # System-maintenance notices are not promotions or quota announcements.
        eligible = [r for r in records if r.get("Type") in {1, 3}
                    and not is_award_notice(str(r.get("Title", "")))
                    and (r.get("Type") == 3 or re.search(r"額滿|回饋|名額|活動|優惠|贈|加碼", str(r.get("Title", ""))))]
        selected = eligible[:task.max_links]
        self._catalogue_accounting[task.source_name] = {
            "provider_id": task.provider["id"], "source_name": task.source_name,
            "url": task.fetch_url, "pages": 1, "records_total": len(records),
            "pagination_complete": True, "selected": len(selected),
            "excluded": len(records) - len(eligible), "remaining": len(eligible) - len(selected),
            "exclusion_reason": "maintenance_or_award_results_not_participation_offers",
        }
        self._set_discovery_result(task, len(selected), total_count=len(eligible))
        return [Task(provider=task.provider, source_name=task.source_name, role="announcement_detail" if r.get("Type") == 1 else "activity_detail",
                     fetch_url=f"https://www.gamapay.com.tw/api/News/{r['Id']}",
                     display_url=f"https://www.gamapay.com.tw/news.html?id={r['Id']}",
                     title_hint=str(r.get("Title", "")), external_id=str(r["Id"]),
                     adapter="gamapay_detail") for r in selected]

    def _collect_pluspay_news(self, collected: CollectedDocument) -> None:
        task = collected.task
        data = collected.document.raw_json
        if not isinstance(data, dict) or data.get("SysCode") != "00" or not isinstance(data.get("Data"), list):
            raise ValueError("PlusPay official news API validation failed")
        records = data["Data"]
        for record in records:
            if record.get("NewsType") != "活動消息":
                continue
            title = str(record.get("NewsTitle", ""))
            content = str(record.get("NewsContent", ""))
            external_id = "pluspay-news-" + str(record["NewsNo"])
            url = "https://www.pluspay.com.tw/News/activity#" + external_id
            text = title + "\n" + content
            # Every activity notice participates in quota matching, including
            # old notices. Only dated, unexpired campaign terms create offers.
            child = Task(provider=task.provider, source_name=task.source_name, role="announcement_detail",
                         fetch_url=task.fetch_url, display_url=url, external_id=external_id)
            self._inline_record(collected, child, title, text + "\nofficial_publication_date: " + str(record.get("NewsDate", "")))
            dates = parse_date_range(parse_html(text, url).text)
            announcement_only = is_award_notice(title) or "額滿公告" in title or "派發" in title
            if dates.start and dates.end and dates.end >= self.now.date() and not announcement_only:
                child = Task(provider=task.provider, source_name=task.source_name, role="activity_detail",
                             fetch_url=task.fetch_url, display_url=url, external_id=external_id)
                self._inline_record(collected, child, title, text)
        self._set_discovery_result(task, len(records), total_count=len(records))

    @staticmethod
    def _listing_html(document: Document) -> str:
        if not isinstance(document.raw_json, dict):
            return ""
        value = document.raw_json.get("html", "")
        return value if isinstance(value, str) else ""

    @staticmethod
    def _clean_html_fragment(value: str, base_url: str) -> str:
        return parse_html(html.unescape(value), base_url).text.strip()

    def _easywallet_tasks(self, collected: CollectedDocument) -> list[Task]:
        task = collected.task
        source = self._listing_html(collected.document)
        records: list[Task] = []
        seen_ids: set[str] = set()
        card_pattern = re.compile(
            r'<a[^>]+href=["\']'
            r'(?P<href>/benefit/content(?:\.php)?\?id=(?P<id>\d+))'
            r'["\'][^>]*>(?P<body>.*?)</a>',
            re.I | re.S,
        )
        for match in card_pattern.finditer(source):
            external_id = match.group("id")
            if external_id in seen_ids:
                continue
            body = match.group("body")
            title_match = re.search(
                r'<p[^>]+class=["\'][^"\']*\btitle\b[^"\']*["\'][^>]*>(.*?)</p>',
                body,
                re.I | re.S,
            )
            date_match = re.search(
                r'<p[^>]+class=["\'][^"\']*\bdate\b[^"\']*["\'][^>]*>(.*?)</p>',
                body,
                re.I | re.S,
            )
            if not title_match:
                continue
            title = self._clean_html_fragment(title_match.group(1), collected.document.url)
            date_text = (
                self._clean_html_fragment(date_match.group(1), collected.document.url)
                if date_match
                else ""
            )
            date_range = parse_date_range(f"活動期間：{date_text}") if date_text else DateRange(None, None, "none")
            if date_range.end and date_range.end < self.now.date():
                continue
            seen_ids.add(external_id)
            detail_url = f"https://easywallet.easycard.com.tw/benefit/content?id={external_id}"
            records.append(
                Task(
                    provider=task.provider,
                    source_name=f"{task.source_name} → {title[:80]}",
                    role="activity_detail",
                    fetch_url=detail_url,
                    display_url=detail_url,
                    title_hint=title,
                    adapter="easywallet_detail",
                    external_id=external_id,
                    start_date=date_range.start.isoformat() if date_range.start else "",
                    end_date=date_range.end.isoformat() if date_range.end else "",
                )
            )
        selected = records[: task.max_links]
        self._set_discovery_result(task, len(selected), total_count=len(records))
        return selected

    def _ipass_tasks(self, collected: CollectedDocument) -> list[Task]:
        task = collected.task
        source = self._listing_html(collected.document)
        detail_tasks: list[Task] = []
        seen_ids: set[str] = set()
        card_pattern = re.compile(
            r'<div[^>]+class=["\'][^"\']*\bportfolio-title\b[^"\']*["\'][^>]*>'
            r'.*?<h3[^>]*>.*?<a[^>]+href=["\']'
            r'(?P<href>/Preferential/Detail/(?P<id>[A-Za-z0-9_-]+))'
            r'["\'][^>]*>(?P<title>.*?)</a>.*?</h3>'
            r'(?P<meta>.*?)</div>',
            re.I | re.S,
        )
        for match in card_pattern.finditer(source):
            external_id = match.group("id")
            if external_id in seen_ids:
                continue
            title = self._clean_html_fragment(match.group("title"), collected.document.url)
            dates = re.findall(
                r'<span[^>]+class=["\'][^"\']*\blabeldate\b[^"\']*["\'][^>]*>(.*?)</span>',
                match.group("meta"),
                re.I | re.S,
            )
            date_range = DateRange(None, None, "none")
            if len(dates) >= 2:
                start_text = self._clean_html_fragment(dates[0], collected.document.url)
                end_text = self._clean_html_fragment(dates[1], collected.document.url)
                date_range = parse_date_range(f"活動期間：{start_text} ~ {end_text}")
            if date_range.end and date_range.end < self.now.date():
                continue
            seen_ids.add(external_id)
            detail_url = f"https://www.i-pass.com.tw/Preferential/Detail/{external_id}"
            detail_tasks.append(
                Task(
                    provider=task.provider,
                    source_name=f"{task.source_name} → {title[:80]}",
                    role="activity_detail",
                    fetch_url=detail_url,
                    display_url=detail_url,
                    title_hint=title,
                    adapter="ipass_detail",
                    external_id=external_id,
                    start_date=date_range.start.isoformat() if date_range.start else "",
                    end_date=date_range.end.isoformat() if date_range.end else "",
                )
            )

        page_tasks: list[Task] = []
        seen_pages: set[str] = set()
        for value in re.findall(
            r'href=["\'](/Preferential\?[^"\']*\bpage=\d+[^"\']*)["\']',
            source,
            re.I,
        ):
            path = html.unescape(value)
            page_url = f"https://www.i-pass.com.tw{path}"
            normalized = canonical_url(page_url)
            if normalized == canonical_url(task.fetch_url) or normalized in seen_pages:
                continue
            seen_pages.add(normalized)
            page_tasks.append(
                Task(
                    provider=task.provider,
                    source_name=f"{task.source_name} → 分頁",
                    role=task.role,
                    fetch_url=page_url,
                    display_url=page_url,
                    max_links=task.max_links,
                    adapter="ipass_listing",
                )
            )
        selected_details = detail_tasks[: task.max_links]
        self._set_discovery_result(task, len(selected_details), total_count=len(detail_tasks))
        return page_tasks + selected_details

    def _jkopay_tasks(self, collected: CollectedDocument) -> list[Task]:
        task = collected.task
        source = self._listing_html(collected.document)
        candidates = re.findall(
            r'https://mkt\.jkopay\.com/(?:zh-TW/)?(?:campaign|event)/[A-Za-z0-9_-]+',
            source,
            re.I,
        )
        discovered: list[Task] = []
        seen_slugs: set[str] = set()
        for candidate in candidates:
            parsed = urlsplit(candidate)
            path = re.sub(r"^/zh-TW", "", parsed.path, flags=re.I)
            parts = path.strip("/").split("/")
            if len(parts) != 2 or parts[0] not in {"campaign", "event"}:
                continue
            kind, slug = parts
            if slug.lower().startswith("newevent"):
                continue
            identity = slug.lower()
            if identity in seen_slugs:
                continue
            seen_slugs.add(identity)
            detail_url = f"https://mkt.jkopay.com/zh-TW/{kind}/{slug}"
            discovered.append(
                Task(
                    provider=task.provider,
                    source_name=f"{task.source_name} → {slug}",
                    role="activity_detail",
                    fetch_url=detail_url,
                    display_url=detail_url,
                    adapter="jkopay_detail",
                    # Campaign and event routes are aliases on the official
                    # site. Slug identity also merges the matching seed.
                    external_id=slug,
                )
            )
        selected = discovered[: task.max_links]
        self._set_discovery_result(task, len(selected), total_count=len(discovered))
        return selected

    @staticmethod
    def _pxmart_campaigns(data: object) -> list[dict[str, Any]]:
        if not isinstance(data, dict):
            return []
        props = data.get("props", {})
        page_props = props.get("pageProps", {}) if isinstance(props, dict) else {}
        campaigns = page_props.get("campaigns", []) if isinstance(page_props, dict) else []
        return [item for item in campaigns if isinstance(item, dict)] if isinstance(campaigns, list) else []

    def _pxmart_campaign_tasks(self, collected: CollectedDocument) -> list[Task]:
        task = collected.task
        labeled: list[dict[str, Any]] = []
        for campaign in self._pxmart_campaigns(collected.document.raw_json):
            attributes = campaign.get("attributes", {})
            if not isinstance(attributes, dict) or str(attributes.get("label", "")).strip().casefold() != "px pay":
                continue
            labeled.append(campaign)

        discovered: list[Task] = []
        for campaign in labeled:
            attributes = campaign["attributes"]
            title = html.unescape(str(attributes.get("title", "")).strip())
            start_date = str(attributes.get("openDate", "")).strip()
            end_date = str(attributes.get("closeDate", "")).strip()
            try:
                if end_date and date.fromisoformat(end_date) < self.now.date():
                    continue
            except ValueError:
                pass
            slug = str(attributes.get("slug", "")).strip() or title
            if not title or not slug:
                continue
            display_url = f"https://www.pxmart.com.tw/campaign/pxpay-card/{quote(slug, safe='')}"
            discovered.append(
                Task(
                    provider=task.provider,
                    source_name=f"{task.source_name} → {title[:80]}",
                    role="activity_detail",
                    fetch_url=display_url,
                    display_url=display_url,
                    title_hint=title,
                    adapter="pxmart_campaign_detail",
                    external_id=f"pxmart-campaign-{campaign.get('id', hashlib.sha256(title.encode()).hexdigest()[:12])}",
                    start_date=start_date,
                    end_date=end_date,
                )
            )
            if len(discovered) >= task.max_links:
                break
        self._set_discovery_result(task, len(discovered), total_count=len(labeled))
        return discovered

    @staticmethod
    def _period_dates(value: str) -> tuple[str, str] | None:
        match = re.fullmatch(r"\s*(20\d{2}-\d{2}-\d{2})\s*~\s*(20\d{2}-\d{2}-\d{2})\s*", value)
        if not match:
            return None
        try:
            date.fromisoformat(match.group(1))
            date.fromisoformat(match.group(2))
        except ValueError:
            return None
        return match.group(1), match.group(2)

    def _pxmart_quota_tasks(self, collected: CollectedDocument) -> list[Task]:
        task = collected.task
        data = collected.document.raw_json
        records = data.get("data", []) if isinstance(data, dict) and data.get("success") is True else []
        if not isinstance(records, list):
            records = []
        eligible: list[tuple[str, str, str]] = []
        for record in records:
            if not isinstance(record, dict):
                continue
            period = str(record.get("period", ""))
            parsed = self._period_dates(period)
            if not parsed or date.fromisoformat(parsed[1]) < self.now.date():
                continue
            eligible.append((period, parsed[0], parsed[1]))

        discovered: list[Task] = []
        for period, start_date, end_date in eligible[: task.max_links]:
            query = urlencode(
                {
                    "event_type": "1",
                    "period": period,
                    "pay_type": json.dumps(["1"], separators=(",", ":")),
                }
            )
            discovered.append(
                Task(
                    provider=task.provider,
                    source_name=f"{task.source_name} → {period}",
                    role="quota_listing_detail",
                    fetch_url=f"https://cardpoint.pxmartevent.com.tw/event/GetEventList?{query}",
                    display_url="https://cardpoint.pxmartevent.com.tw/",
                    title_hint="PX Pay 指定銀行週末滿額福利點活動",
                    adapter="pxmart_quota_detail",
                    external_id=f"pxpay-quota-{period}",
                    start_date=start_date,
                    end_date=end_date,
                )
            )
        self._set_discovery_result(task, len(discovered), total_count=len(eligible))
        return discovered

    @staticmethod
    def _pxpay_eligible_record(record: dict[str, Any]) -> bool:
        raw = record.get("pay_type")
        try:
            values = json.loads(raw) if isinstance(raw, str) else raw
        except (TypeError, ValueError):
            return False
        return isinstance(values, list) and any(str(value) == "1" for value in values)

    def _collect_pxmart_quota(self, collected: CollectedDocument) -> None:
        task = collected.task
        data = collected.document.raw_json
        records = data.get("data", []) if isinstance(data, dict) and data.get("success") is True else []
        if not isinstance(records, list):
            records = []
        records = [
            record
            for record in records
            if isinstance(record, dict) and self._pxpay_eligible_record(record)
        ]
        if not records:
            self._set_discovery_result(task, 0)
            return

        sold_out: list[dict[str, Any]] = []
        available: list[dict[str, Any]] = []
        unknown: list[dict[str, Any]] = []
        for record in records:
            disbursed_time = str(record.get("disbursed_time") or "").strip()
            left_count = record.get("left_count")
            if disbursed_time or (isinstance(left_count, (int, float)) and left_count <= 0):
                sold_out.append(record)
            elif isinstance(left_count, (int, float)) and left_count > 0:
                available.append(record)
            else:
                unknown.append(record)

        start_date = task.start_date
        end_date = task.end_date
        lines = [
            f"title: {task.title_hint}",
            f"活動期間：{start_date} 至 {end_date}",
        ]
        for record in sold_out:
            bank = str(record.get("bank_name", "指定銀行")).strip()
            disbursed = str(record.get("disbursed_time") or "").strip()
            timing = f"，官方額滿時間 {disbursed}" if disbursed else ""
            lines.append(f"指定銀行 {bank} 本期名額已額滿{timing}。")
        for record in available:
            bank = str(record.get("bank_name", "指定銀行")).strip()
            left_count = int(record["left_count"])
            lines.append(f"指定銀行 {bank} 官方即時狀態尚有 {left_count:,} 份名額。")
        for record in unknown:
            bank = str(record.get("bank_name", "指定銀行")).strip()
            lines.append(f"指定銀行 {bank} 未提供可判讀的剩餘名額。")
        type_texts = list(
            dict.fromkeys(str(record.get("type_text", "")).strip() for record in records if record.get("type_text"))
        )
        lines.extend(f"回饋條件：{value}" for value in type_texts)
        if sold_out and not available and not unknown:
            lines.append("所有指定銀行名額皆已額滿。")

        serialized = json.dumps(data, ensure_ascii=False, sort_keys=True).encode("utf-8")
        first_notice = lines[2] if sold_out else ""
        available_notice = next((line for line in lines if "官方即時狀態尚有" in line), "")
        public_quota_status = {
            "source_url": task.fetch_url,
            "notice": first_notice,
            "available_notice": available_notice,
            "sold_out_count": len(sold_out),
            "available_count": len(available),
            "unknown_count": len(unknown),
            "unavailable": False,
        }
        document = Document(
            url=task.fetch_url,
            title=task.title_hint,
            text="\n".join(lines),
            links=[],
            content_hash=hashlib.sha256(serialized).hexdigest(),
            raw_json={"records": records, "public_quota_status": public_quota_status},
        )
        activity_task = Task(
            provider=task.provider,
            source_name=task.source_name,
            role="activity_detail",
            fetch_url=task.fetch_url,
            # The period-bearing official API URL is both stable and unique.
            # A shared quota homepage would collide when two periods overlap.
            display_url=task.fetch_url,
            title_hint=task.title_hint,
            adapter="pxmart_quota_activity",
            external_id=task.external_id,
            start_date=start_date,
            end_date=end_date,
        )
        self.activity_documents.append(CollectedDocument(activity_task, document, collected.fetched_at))
        self._set_discovery_result(task, 1)

    def _collect_famipay_listing(self, collected: CollectedDocument) -> None:
        task = collected.task
        data = collected.document.raw_json
        source = data.get("html", "") if isinstance(data, dict) else ""
        if not isinstance(source, str) or not source:
            self._set_discovery_result(task, 0)
            return
        chunks = re.split(r'<div\s+class=["\']card card--event["\']\s*>', source, flags=re.I)[1:]
        records: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for chunk in chunks:
            title_match = re.search(r'class=["\']card__title["\'][^>]*>(.*?)</h\d>', chunk, re.I | re.S)
            if not title_match:
                continue
            title = html.unescape(re.sub(r"<[^>]+>", " ", title_match.group(1)))
            title = re.sub(r"\s+", " ", title).strip()
            if "famipay" not in title.casefold():
                continue
            date_match = re.search(r'class=["\']card__date["\'][^>]*>(.*?)</p>', chunk, re.I | re.S)
            summary_match = re.search(r'class=["\']card__text[^"\']*["\'][^>]*>(.*?)</p>', chunk, re.I | re.S)
            href_match = re.search(r'class=["\']card__cover-link["\'][^>]*href=["\']([^"\']+)', chunk, re.I)
            date_text = html.unescape(re.sub(r"<[^>]+>", " ", date_match.group(1))) if date_match else ""
            date_text = re.sub(r"\s+", " ", date_text).strip()
            summary = html.unescape(re.sub(r"<[^>]+>", " ", summary_match.group(1))) if summary_match else ""
            summary = re.sub(r"\s+", " ", summary).strip()
            key = (title, date_text)
            if key in seen:
                continue
            seen.add(key)
            records.append(
                {
                    "title": title,
                    "date": date_text,
                    "summary": summary,
                    # Kept only for auditability. It is intentionally not fetched
                    # or cited because many official cards point to a bank site.
                    "external_detail": html.unescape(href_match.group(1)) if href_match else "",
                }
            )

        included = 0
        for record in records[: task.max_links]:
            dates = re.search(
                r"(20\d{2})[/-](\d{1,2})[/-](\d{1,2})\s*-\s*(20\d{2})[/-](\d{1,2})[/-](\d{1,2})",
                record["date"],
            )
            start_date = ""
            end_date = ""
            if dates:
                candidate_start = f"{int(dates.group(1)):04d}-{int(dates.group(2)):02d}-{int(dates.group(3)):02d}"
                candidate_end = f"{int(dates.group(4)):04d}-{int(dates.group(5)):02d}-{int(dates.group(6)):02d}"
                try:
                    date.fromisoformat(candidate_start)
                    parsed_end = date.fromisoformat(candidate_end)
                except ValueError:
                    parsed_end = None
                if parsed_end and parsed_end < self.now.date():
                    continue
                if parsed_end:
                    start_date = candidate_start
                    end_date = candidate_end
            title = record["title"]
            identifier = hashlib.sha256(f"{title}\n{record['date']}".encode("utf-8")).hexdigest()[:16]
            raw = json.dumps(record, ensure_ascii=False, sort_keys=True).encode("utf-8")
            document = Document(
                url=task.fetch_url,
                title=title,
                text="\n".join(
                    value
                    for value in (
                        f"title: {title}",
                        f"活動期間：{record['date']}" if record["date"] else "",
                        f"活動摘要：{record['summary']}" if record["summary"] else "",
                    )
                    if value
                ),
                links=[],
                content_hash=hashlib.sha256(raw).hexdigest(),
                raw_json=record,
            )
            activity_task = Task(
                provider=task.provider,
                source_name=f"{task.source_name} → {title[:80]}",
                role="activity_detail",
                fetch_url=task.fetch_url,
                # Keep synthesized cards unique after canonical_url removes
                # fragments. The monitor_card query is stable, remains on the
                # official listing, and does not turn the external bank href
                # into evidence.
                display_url=(
                    f"{task.display_url}{'&' if '?' in task.display_url else '?'}"
                    f"monitor_card={identifier}#04"
                ),
                title_hint=title,
                adapter="famipay_official_card",
                external_id=f"famipay-card-{identifier}",
                start_date=start_date,
                end_date=end_date,
            )
            self.activity_documents.append(CollectedDocument(activity_task, document, collected.fetched_at))
            included += 1
        self._set_discovery_result(task, included, total_count=len(records))

    def _collect_fullpay_news(self, collected: CollectedDocument) -> None:
        task = collected.task
        data = collected.document.raw_json
        records: list[tuple[str, str, dict[str, Any]]] = []
        if isinstance(data, dict):
            for category, values in data.items():
                if not isinstance(values, dict):
                    continue
                for record_id, record in values.items():
                    if isinstance(record, dict):
                        records.append((str(category), str(record_id), record))
        records.sort(key=lambda item: str(item[2].get("date", "")), reverse=True)
        selected = records[: task.max_links]
        for category, record_id, record in selected:
            title = str(record.get("title", "")).strip() or f"全支付公告 {record_id}"
            date_text = str(record.get("date", "")).strip()
            content = str(record.get("content", ""))
            detail_url = f"https://www.pxpayplus.com/news_detail/{quote(category, safe='')}/{quote(record_id, safe='')}"
            parsed = parse_html(content, detail_url)
            official_links = [
                f"official_link: {url} {anchor_text}".strip()
                for url, anchor_text in parsed.links
                if is_allowed_url(url, task.provider["official_domains"])
            ]
            text = "\n".join(
                value
                for value in (f"title: {title}", f"date: {date_text}", parsed.text, *official_links)
                if value
            )
            raw = json.dumps(record, ensure_ascii=False, sort_keys=True).encode("utf-8")
            announcement_task = Task(
                provider=task.provider,
                source_name=f"{task.source_name} → {title[:80]}",
                role="announcement_detail",
                fetch_url=task.fetch_url,
                display_url=detail_url,
                title_hint=title,
                adapter="fullpay_news_detail",
                external_id=f"{category}:{record_id}",
            )
            self.announcement_documents.append(
                CollectedDocument(
                    task=announcement_task,
                    document=Document(
                        url=detail_url,
                        title=title,
                        text=text,
                        links=parsed.links,
                        content_hash=hashlib.sha256(raw).hexdigest(),
                        raw_json=record,
                    ),
                    fetched_at=collected.fetched_at,
                )
            )
        self._set_discovery_result(task, len(selected), total_count=len(records))

    def _discovered_tasks(self, collected: CollectedDocument) -> list[Task]:
        task = collected.task
        if task.adapter == 'icash_listing':
            rows = [r for r in collected.document.raw_json['rows'] if r['detail']
                    and is_allowed_url(r['url'], task.provider['official_domains'])]
            selected = rows[:task.max_links]
            self._set_discovery_result(task, len(selected), total_count=len(rows))
            if any(not r['detail'] for r in collected.document.raw_json['rows']):
                for attempt in reversed(self.attempts):
                    if attempt.url == task.fetch_url and not attempt.coverage_issue:
                        attempt.coverage_issue = 'linked_partner_terms_not_verified'
                        break
            role = 'activity_detail' if task.role == 'activity_listing' else 'announcement_detail'
            return [Task(task.provider, task.source_name + ' → 詳情', role,
                         r['url'], r['url'], title_hint=r['title']) for r in selected]
        scopes = (collected.document.raw_json or {}).get("offer_scopes", []) if isinstance(collected.document.raw_json, dict) else []
        if scopes and not collected.document.raw_json.get("member_terms_complete"):
            # Follow the directory's visible current offers, not arbitrary page
            # navigation. Never apply a directory's dates to its linked terms.
            linked, seen = [], set()
            for row in scopes:
                if row.get("end_date") and row["end_date"] < self.now.date().isoformat():
                    continue
                url = row.get("terms_url", "")
                if (not is_allowed_url(url, task.provider["official_domains"])
                        or re.search(r'\.(?:js|json|css)(?:$|[?#])', url, re.I)
                        or canonical_url(url) == canonical_url(task.display_url)
                        or canonical_url(url) in seen):
                    continue
                seen.add(canonical_url(url))
                adapter = {"ipassmoney": "ipass_detail", "jkopay": "jkopay_detail"}.get(task.provider["id"], "")
                linked.append(Task(task.provider, task.source_name + " → 子優惠完整辦法", "activity_detail",
                    url, url, title_hint=row["title"], adapter=adapter, external_id=external_id_from_url(url) or ""))
            return linked
        if task.adapter == "gamapay_detail":
            linked = []
            if task.external_id == "4977":
                url = "https://tcparking.taichung.gov.tw/ParkWeb/Pages/PublicService/AviTicketQA"
                if any(u == url for u, _ in collected.document.links):
                    linked.append(Task(task.provider, "橘子支付 → 臺中停管處AVI正式辦法", "activity_detail",
                        url, task.display_url, title_hint=task.title_hint, adapter="gamapay_parking_terms", external_id=task.external_id))
            if task.external_id == "4909":
                for number, title in ((37, "十大商圈TWQR：橘子支付掃碼享10%回饋"),
                                      (41, "高雄兩大夜市TWQR：橘子支付適用優惠一10%")):
                    url = f"https://www.twqr.com.tw/activity_{number}.html"
                    if any(u == url for u, _ in collected.document.links):
                        linked.append(Task(task.provider, "橘子支付 → TWQR主辦正式辦法", "activity_detail",
                            url, url, title_hint=title, adapter="twqr_gamapay_detail", external_id=f"twqr-{number}"))
                collected.document = attach_evidence(collected.document, "monitor_review_reason",
                    "本頁為多項TWQR活動入口：37、41已依主辦條款另列子優惠；35原活動條款尚待確認，不推定不存在或已過期。")
            return linked
        if task.adapter == "opay_partner_listing":
            self._review_opay_banner_links(collected)
            return []
        if task.adapter == "opay_detail":
            dates = drop_implausible_dates(parse_date_range(collected.document.text), self.now.date())
            if (dates.end and dates.end >= self.now.date() and not is_award_notice(task.title_hint)
                    and not is_payment_service_notice(task.title_hint)):
                child = Task(provider=task.provider, source_name=task.source_name, role="activity_detail",
                             fetch_url=task.fetch_url, display_url=task.display_url, external_id=task.external_id)
                self._inline_record(collected, child, task.title_hint or collected.document.title, collected.document.text)
            return []
        if task.adapter == "ezpay_news_listing":
            self._collect_ezpay_news(collected)
            return []
        if task.adapter == "opay_announcement_listing":
            return self._opay_announcement_tasks(collected)
        if task.adapter == "pluspay_news_listing":
            self._collect_pluspay_news(collected)
            return []
        if task.adapter == "linepaymoney_entry":
            # The service entry does not enumerate a complete Money catalogue.
            self._set_discovery_result(task, 0)
            issue = "incomplete_public_campaign_catalogue"
            for attempt in reversed(self.attempts):
                if attempt.url == task.fetch_url:
                    attempt.coverage_issue = issue
                    break
            return []
        if task.adapter == "openwallet_listing":
            self._collect_openwallet(collected)
            return []
        if task.adapter == "jko_announcement_listing":
            self._collect_jko_announcements(collected)
            return []
        if task.adapter == "gamapay_listing":
            return self._gamapay_tasks(collected)
        if task.adapter == "easywallet_listing":
            return self._easywallet_tasks(collected)
        if task.adapter == "ipass_listing":
            return self._ipass_tasks(collected)
        if task.adapter == "jkopay_listing":
            return self._jkopay_tasks(collected)
        if task.adapter == "pi_wordpress_listing":
            return self._pi_post_tasks(collected)
        if task.adapter == "pxmart_campaign_listing":
            return self._pxmart_campaign_tasks(collected)
        if task.adapter == "pxmart_quota_periods":
            return self._pxmart_quota_tasks(collected)
        if task.adapter == "pxmart_quota_detail":
            self._collect_pxmart_quota(collected)
            return []
        if task.adapter == "famipay_listing":
            self._collect_famipay_listing(collected)
            return []
        if task.adapter == "fullpay_news_listing":
            self._collect_fullpay_news(collected)
            return []
        if task.adapter == "fullpay_hub_listing":
            all_discovered = self._fullpay_activity_tasks(collected)
            discovered = all_discovered[: task.max_links]
            self._set_discovery_result(task, len(discovered), total_count=len(all_discovered))
            return discovered
        if task.adapter == "fullpay_detail":
            return self._fullpay_activity_tasks(collected)[: task.max_links]
        if task.role == "taiwanpay_api_listing":
            data = collected.document.raw_json if isinstance(collected.document.raw_json, dict) else {}
            body = data.get("body", {}) if isinstance(data, dict) else {}
            campaigns: list[dict[str, Any]] = []
            if isinstance(body, dict):
                for key in ("recommendedCampaigns", "normalCampaigns"):
                    values = body.get(key, [])
                    if isinstance(values, list):
                        campaigns.extend(item for item in values if isinstance(item, dict))
            discovered: list[Task] = []
            seen_ids: set[str] = set()
            for campaign in campaigns:
                external_id = str(campaign.get("systemSeq", ""))
                if not external_id or external_id in seen_ids:
                    continue
                end_value = str(campaign.get("endDate", ""))
                try:
                    if end_value and date.fromisoformat(end_value) < self.now.date():
                        continue
                except ValueError:
                    pass
                seen_ids.add(external_id)
                display_url = f"https://www.taiwanpay.com.tw/fisc-tpay/news/event/{external_id}"
                discovered.append(
                    Task(
                        provider=task.provider,
                        source_name=f"台灣 Pay 活動 API → {str(campaign.get('title', external_id))[:80]}",
                        role="activity_detail",
                        fetch_url="https://www.taiwanpay.com.tw/tpay/v1.0.0/950/taiwanpayfapi/TF02/TF020110",
                        display_url=display_url,
                        title_hint=str(campaign.get("title", "")),
                        adapter="taiwanpay_detail",
                        external_id=external_id,
                        start_date=str(campaign.get("startDate", "")),
                        end_date=str(campaign.get("endDate", "")),
                    )
                )
                if len(discovered) >= task.max_links:
                    break
            for attempt in reversed(self.attempts):
                if attempt.provider_id == task.provider["id"] and attempt.source_name == task.source_name:
                    attempt.discovered_count = len(discovered)
                    if not discovered:
                        attempt.coverage_issue = "listing_zero_discovery"
                    elif len(discovered) >= task.max_links:
                        attempt.coverage_issue = "listing_reached_max_links"
                    break
            return discovered
        if task.role not in {"activity_listing", "announcement_listing", "mixed_listing"}:
            return []
        patterns = [re.compile(value, re.I) for value in (task.patterns or [])]
        if not patterns:
            return []
        discovered: list[Task] = []
        seen: set[str] = set()
        next_role = {
            "activity_listing": "activity_detail",
            "announcement_listing": "announcement_detail",
            "mixed_listing": "mixed_detail",
        }[task.role]
        for url, anchor_text in collected.document.links:
            if not is_allowed_url(url, task.provider["official_domains"]):
                continue
            haystack = f"{url}\n{anchor_text}"
            if not any(pattern.search(haystack) for pattern in patterns):
                continue
            normalized = canonical_url(url)
            if normalized in seen or normalized == canonical_url(task.fetch_url):
                continue
            seen.add(normalized)
            discovered.append(
                Task(
                    provider=task.provider,
                    source_name=f"{task.source_name} → 詳情",
                    role=next_role,
                    fetch_url=url,
                    display_url=url,
                    title_hint=anchor_text,
                )
            )
            if len(discovered) >= task.max_links:
                break
        for attempt in reversed(self.attempts):
            if attempt.provider_id == task.provider["id"] and canonical_url(attempt.url) == canonical_url(task.fetch_url):
                attempt.discovered_count = len(discovered)
                if not discovered:
                    attempt.coverage_issue = "listing_zero_discovery"
                elif len(discovered) >= task.max_links:
                    attempt.coverage_issue = "listing_reached_max_links"
                elif any(re.search(r"/announcement/moreannouncement\?pageNo=\d+", url, re.I)
                         for url, _ in collected.document.links):
                    attempt.coverage_issue = "listing_pagination_incomplete"
                break
        return discovered

    def _review_opay_banner_links(self, collected: CollectedDocument) -> None:
        task = collected.task
        self._opay_banner_source = task
        for url in dict.fromkeys(u for u, _ in collected.document.links if u.startswith("https://p.opay.tw/")):
            try:
                target, status = resolve_official_redirect(url, task.provider["official_domains"], timeout=self.timeout)
                parsed = urlsplit(target)
                match = re.search(r"/announcement/DetailAnnouncement\?nID=(\d+)", target, re.I)
                if match and is_allowed_url(target, task.provider["official_domains"]):
                    review = {"source_url": url, "target_url": canonical_url(target), "external_id": match[1],
                              "disposition": "awaiting_official_detail"}
                elif parsed.hostname == "www.instagram.com" and parsed.path.rstrip("/") == "/opay_tw":
                    review = {"source_url": url, "target_url": canonical_url(target), "disposition": "social_profile_not_a_campaign"}
                else:
                    review = {"source_url": url, "target_url": canonical_url(target), "disposition": "unverified_destination"}
                self.attempts.append(SourceAttempt(task.provider["id"], task.provider["name"],
                    task.source_name + " → short link", "listing_redirect", url, True, collected.fetched_at,
                    status_code=status, final_url=url))
            except Exception as exc:
                review = {"source_url": url, "disposition": "redirect_unavailable", "error_type": type(exc).__name__}
                self.attempts.append(SourceAttempt(task.provider["id"], task.provider["name"],
                    task.source_name + " → short link", "listing_redirect", url, False, collected.fetched_at,
                    error=type(exc).__name__))
            self._opay_banner_reviews.append(review)

    def _finalize_opay_banner_links(self) -> None:
        task = self._opay_banner_source
        if task is None:
            return
        available = {str(d.task.external_id): d.document for d in self.announcement_documents
                     if d.task.provider["id"] == "opay" and d.document.text.strip()}
        selected = excluded = 0
        for review in self._opay_banner_reviews:
            if review.get("external_id") in available:
                doc = available[review["external_id"]]
                if is_payment_service_notice(doc.title):
                    review["disposition"] = "payment_service_notice_not_a_campaign"
                    excluded += 1
                else:
                    review["disposition"] = "official_terms_read"
                    selected += 1
            elif review["disposition"] == "social_profile_not_a_campaign":
                excluded += 1
        remaining = len(self._opay_banner_reviews) - selected - excluded
        self._set_discovery_result(task, selected, total_count=selected)
        for attempt in self.attempts:
            if attempt.source_name == task.source_name and attempt.url == task.fetch_url:
                attempt.coverage_issue = "official_partner_terms_unverified" if remaining else None
        self._catalogue_accounting[task.source_name] = {"provider_id": "opay", "source_name": task.source_name,
            "url": task.fetch_url, "pages": 1, "records_total": len(self._opay_banner_reviews),
            "pagination_complete": True, "selected": selected, "excluded": excluded, "remaining": remaining,
            "link_reviews": self._opay_banner_reviews}

    def _collect_ezpay_news(self, collected: CollectedDocument) -> None:
        task = collected.task
        records = collected.document.raw_json["records"]
        for record in records:
            title = str(record.get("AM_TITLE") or "")
            content = str(record.get("AM_CONTENT") or "")
            external_id = "ezpay-news-" + str(record["AM_SYS_ID"])
            url = "https://www.ezpay.com.tw/info/Announcement/lastest_news_detail/person?" + urlencode({"post_data": record.get("post_data") or ""})
            child = Task(provider=task.provider, source_name=task.source_name, role="announcement_detail",
                         fetch_url=task.fetch_url, display_url=url, external_id=external_id)
            text = title + "\n" + content
            self._inline_record(collected, child, title, text + "\nofficial_publication_date: " + str(record.get("AM_RELEASE_DT") or ""))
            dates = parse_date_range(parse_html(text, url).text)
            if (re.search(r"優惠|回饋|促銷|加碼", title) and not is_award_notice(title) and not re.search(r"額滿公告|派發", title)
                    and dates.start and dates.end and dates.end >= self.now.date()):
                child = Task(provider=task.provider, source_name=task.source_name, role="activity_detail",
                             fetch_url=task.fetch_url, display_url=url, external_id=external_id)
                self._inline_record(collected, child, title, text)
        self._set_discovery_result(task, len(records), total_count=len(records))

    def _opay_announcement_tasks(self, collected: CollectedDocument) -> list[Task]:
        task = collected.task
        candidates = {}
        for url, title in collected.document.links:
            match = re.search(r"/announcement/DetailAnnouncement\?nID=(\d+)", url, re.I)
            if match and is_allowed_url(url, task.provider["official_domains"]):
                candidates.setdefault(match[1], (url, title))
        eligible = [(identifier, url, title) for identifier, (url, title) in candidates.items()
                    if (re.search(r"額滿|回饋|優惠|活動|贈|加碼", title)
                        or identifier in {r.get("external_id") for r in self._opay_banner_reviews})
                    and not is_award_notice(title) and not re.search(r"系統維護|服務維護|付款恢復", title)]
        selected = eligible[:task.max_links]
        if task.source_name in self._catalogue_accounting:
            self._catalogue_accounting[task.source_name].update(
                selected=len(selected), excluded=len(candidates) - len(eligible),
                remaining=len(eligible) - len(selected), exclusion_reason="not_a_promotion_or_quota_notice")
        self._set_discovery_result(task, len(selected), total_count=len(eligible))
        return [Task(provider=task.provider, source_name=f"{task.source_name} → {title[:60]}",
                     role="announcement_detail", fetch_url=url, display_url=url, external_id=identifier,
                     title_hint=title, adapter="opay_detail") for identifier, url, title in selected]

    def _mark_parse_failure(self, collected, exc):
        task = collected.task
        for attempt in reversed(self.attempts):
            if attempt.provider_id == task.provider["id"] and attempt.url == task.fetch_url:
                attempt.ok = False
                attempt.coverage_issue = "source_parse_failed"
                attempt.error = type(exc).__name__
                return

    def collect(self, mode: str, recheck_targets: list[dict[str, str]] | None = None) -> RunResult:
        started_at = self.now.isoformat()
        queue = self._initial_tasks(mode, recheck_targets or [])
        max_pages = int(self.config.get("max_total_pages", 140))
        cursor = 0
        while cursor < len(queue) and len(self._seen_fetches) < max_pages:
            task = queue[cursor]
            cursor += 1
            collected = self._attempt(task)
            if not collected:
                continue
            if task.role in {"activity_detail", "activity_probe", "status_page", "mixed_detail"}:
                self.activity_documents.append(collected)
            if task.role in {"announcement_detail", "mixed_detail"}:
                self.announcement_documents.append(collected)
            try:
                discovered = self._discovered_tasks(collected)
            except Exception as exc:
                self._mark_parse_failure(collected, exc)
                discovered = []
            if discovered:
                # Breadth-first scheduling ensures every provider's registered
                # source gets a chance before one provider's link graph grows.
                queue.extend(discovered)
            delay = float(self.config.get("request_delay_seconds", 0.0))
            if delay:
                time.sleep(delay)

        pending_by_provider: dict[str, dict[str, Any]] = {}
        pending_identities: set[tuple[str, str]] = set()
        for task in queue[cursor:]:
            identity = self._task_identity(task)
            if identity in self._seen_fetches or identity in pending_identities:
                continue
            pending_identities.add(identity)
            provider_id = task.provider["id"]
            pending = pending_by_provider.setdefault(
                provider_id,
                {
                    "provider_id": provider_id,
                    "provider_name": task.provider["name"],
                    "source_name": "全域擷取上限",
                    "url": task.display_url,
                    "issue": "crawl_reached_max_total_pages",
                    "discovered_count": 0,
                },
            )
            pending["discovered_count"] += 1

        self._finalize_opay_banner_links()
        activities = []
        for item in self.activity_documents:
            try:
                activities.append(self._activity_from_document(item))
            except Exception as exc:
                self._mark_parse_failure(item, exc)
        activities = self._deduplicate(activities)
        self._collapse_partner_aliases(activities)
        self._reconcile_offer_scopes(activities)
        self._apply_announcements(activities)
        target = next((a for a in activities if a.provider_id == "gamapay" and a.external_id == "twqr-41"), None)
        if target:
            reference = next((a for a in activities if a.provider_id == "ipassmoney" and a.external_id == "GMZDSNALO3OM764nIIXY"), None)
            if reference and reference.fetched_at == self.now.isoformat():
                apply_twqr_component_scope(target, reference, self.now.isoformat())
            else:
                target.review_required = True
                target.quota_evidence_complete = False
                target.review_reasons = ["共用活動的主辦額滿公告本輪未能重新核對，名額狀態保留待複核。"]
        finished_at = datetime.now(self.now.tzinfo).isoformat()
        return RunResult(
            run_id=str(uuid.uuid4()),
            mode=mode,
            started_at=started_at,
            finished_at=finished_at,
            activities=activities,
            attempts=self.attempts,
            crawl_limit_pending=list(pending_by_provider.values()),
            discovery_state_updates=self._fullpay_discovery_state_updates(),
            discovery_scan_summary=self._fullpay_discovery_scan_summary(),
            catalogue_accounting=list(self._catalogue_accounting.values()),
        )

    def _activity_from_document(self, collected: CollectedDocument) -> Activity:
        task = collected.task
        document = collected.document
        if (task.provider['id'] == 'icashpay' and document.title in {
                '防詐騙提醒', '使用icash Pay跨行轉帳手續費收費標準說明'}):
            return Activity(task.provider['id'], task.provider['name'], document.title,
                task.display_url, document.url, lifecycle='reference', record_kind='service_reference',
                quota_status='unknown', quota_evidence_complete=False,
                conditions_summary='官方防詐／服務收費說明，並非限期消費回饋活動。',
                fetched_at=collected.fetched_at, content_hash=document.content_hash,
                evidence=[Evidence(document.url, document.title, collected.fetched_at, kind='official_service_reference')])
        if (task.provider["id"] == "pluspay"
                and canonical_url(task.display_url) == "https://www.pluspay.com.tw/Content/lib/js/PayPayEvent.js"):
            # Recover an accidentally followed historical resource via normal
            # collection; never remove or rewrite database rows by hand.
            return Activity(task.provider["id"], task.provider["name"], "全盈PayPay公開回饋資料來源",
                task.display_url, document.url, external_id=task.external_id or None,
                lifecycle="reference", quota_status="unknown", quota_evidence_complete=False,
                record_kind="source_asset", conditions_summary="支援活動頁的公開資料檔，並非獨立優惠活動。",
                fetched_at=collected.fetched_at, content_hash=document.content_hash)
        if isinstance(document.raw_json, dict) and document.raw_json.get("monitor_source_state") == "withdrawn":
            return Activity(provider_id=task.provider["id"], provider_name=task.provider["name"],
                title=task.title_hint or document.title, url=task.display_url, source_url=document.url,
                external_id=task.external_id, lifecycle="withdrawn", quota_status="unknown_withdrawn",
                quota_evidence_complete=False, date_confidence="none", fetched_at=collected.fetched_at,
                conditions_summary="官方已確認活動頁下架；不據此推定活動到期、取消或額滿。",
                content_hash=document.content_hash, evidence=[Evidence(document.url,
                    "TF0200：該優惠活動已下架", collected.fetched_at, kind="official_availability",
                    content_hash=document.content_hash)])
        metadata = document.raw_json if isinstance(document.raw_json, dict) else {}
        reference = metadata.get("verified_reference")
        if reference:
            return Activity(task.provider["id"], task.provider["name"], document.title, task.display_url,
                task.display_url, external_id=task.external_id or external_id_from_url(task.display_url),
                lifecycle="reference", quota_status="unknown", quota_evidence_complete=False,
                record_kind="service_reference", conditions_summary=reference["summary"],
                review_reasons=[reference["reason"]], fetched_at=collected.fetched_at,
                content_hash=document.content_hash, evidence=[Evidence(document.url, reference["excerpt"],
                    collected.fetched_at, kind="official_reference_scope", content_hash=document.content_hash)])
        if task.adapter == "famipay_service_reference":
            if "Fami錢包告知事項" not in document.text:
                raise ValueError("Official Fami wallet service terms are missing")
            return Activity(task.provider["id"], task.provider["name"], task.title_hint or document.title,
                task.display_url, task.fetch_url, external_id=task.external_id, lifecycle="reference",
                quota_status="unknown", quota_evidence_complete=False, record_kind="service_reference",
                conditions_summary="原官方活動卡片連到Fami錢包服務條款，並非My FamiPay限期回饋活動；不列入優惠及待複核數。",
                review_reasons=["服務入口已公開確認，沒有可據以列為限期優惠的活動辦法。"],
                fetched_at=collected.fetched_at, content_hash=document.content_hash,
                evidence=[Evidence(task.fetch_url, "Fami錢包告知事項；儲值、退儲與使用規則", collected.fetched_at,
                    kind="official_service_reference", content_hash=document.content_hash)])
        date_range = parse_date_range(document.text)
        if metadata.get("member_terms_complete"):
            start, end = metadata["official_period"]
            date_range = DateRange(date.fromisoformat(start), date.fromisoformat(end), "high", "official member campaign and current modal terms")
        deadline = title_deadline(task.title_hint or document.title)
        if deadline and (not date_range.end):
            date_range = deadline
        if task.adapter == "jkopay_detail" and isinstance(document.raw_json, dict):
            primary = document.raw_json.get("official_primary_period")
            if primary:
                date_range = DateRange(date.fromisoformat(primary[0]),date.fromisoformat(primary[1]),"high","official public description")
        title_date_range = parse_date_range(f"活動期間：{task.title_hint or document.title}")
        if (
            task.adapter == "jkopay_detail"
            and title_date_range.start
            and title_date_range.end
        ):
            # JkoPay detail bodies contain coupon redemption deadlines and
            # general terms that can extend beyond the advertised campaign.
            # The official page title states the campaign's own date range.
            date_range = DateRange(
                title_date_range.start,
                title_date_range.end,
                "high",
                title_date_range.excerpt,
            )
        elif date_range.confidence in {"none", "low"} and title_date_range.start and title_date_range.end:
            date_range = DateRange(title_date_range.start, title_date_range.end, "high", title_date_range.excerpt)
        if (not date_range.start or not date_range.end) and task.start_date and task.end_date:
            try:
                date_range = DateRange(date.fromisoformat(task.start_date), date.fromisoformat(task.end_date), "high", "official listing API")
            except ValueError:
                pass
        if task.adapter == "linepaymoney_detail":
            start, end = document.raw_json["official_period"]
            date_range = DateRange(date.fromisoformat(start), date.fromisoformat(end), "high", "official GMT+00 period converted to Asia/Taipei")
        media = metadata.get("verified_media_period")
        if media:
            date_range = DateRange(date.fromisoformat(media["start_date"]) if media.get("start_date") else None,
                date.fromisoformat(media["end_date"]), "high", media["excerpt"])
        date_range = drop_implausible_dates(date_range, self.now.date())
        if date_range.start and date_range.end and date_range.start > date_range.end:
            date_range = DateRange(date_range.start, date_range.end, "none", date_range.excerpt)
        if (task.adapter == "jkopay_detail" and date_range.confidence == "low"
                and date_range.end and date_range.end < self.now.date()):
            # Unlabeled dates in the CMS can belong to archived/hidden child
            # content. They cannot prove that the current landing page ended.
            date_range = DateRange(None, None, "none", "unverified historical child-content period")
        lifecycle = lifecycle_for(date_range.start, date_range.end, self.now)
        quota = analyze_quota(document.text, event_start=date_range.start)
        public_quota_status = (
            document.raw_json.get("public_quota_status", {})
            if isinstance(document.raw_json, dict)
            else {}
        )
        quota_status = quota.status
        quota_evidence_complete = quota.evidence_complete
        if metadata.get("member_terms_complete"):
            quota_status = "unknown_app_only"
            quota_evidence_complete = False
        if (task.adapter == "linepaymoney_detail" and "任務進度" in document.text
                and quota_status == "not_marked_full"):
            quota_status = "unknown_app_only"
            quota_evidence_complete = False
        if task.adapter == "twqr_gamapay_detail" and task.external_id == "twqr-37" and quota_status == "not_marked_full":
            quota_status = "unknown_app_only"
            quota_evidence_complete = False
        quota_evidence_excerpt = quota.evidence_excerpt
        hidden_quota = re.search(r"已達活動總回饋上限[^\n]{0,180}不另行公告", document.text)
        if task.provider["id"] == "icashpay" and hidden_quota and quota_status == "not_marked_full":
            quota_status = "unknown"
            quota_evidence_complete = False
            quota_evidence_excerpt = hidden_quota[0]
        quota_components = quota.components
        pxmart_quota_has_unknown = (
            task.adapter == "pxmart_quota_activity"
            and isinstance(public_quota_status, dict)
            and int(public_quota_status.get("unknown_count", 0)) > 0
        )
        if task.adapter == "pxmart_campaign_detail" and quota_status == "unknown_app_only":
            # The shared PX Pay/Fullpay campaign page contains a Fullpay-only
            # sentence that points to the Fullpay App. It must not override the
            # PX Pay status supplied by the separate official cardpoint API.
            quota_status = "not_marked_full"
            quota_evidence_complete = True
            quota_evidence_excerpt = ""
            quota_components = []
        if (
            quota_status == "not_marked_full"
            and isinstance(public_quota_status, dict)
            and public_quota_status.get("unavailable") is True
        ):
            quota_status = "unknown_source_failure"
            quota_evidence_complete = False
        elif (
            quota_status == "not_marked_full"
            and task.adapter == "pxmart_quota_activity"
            and isinstance(public_quota_status, dict)
            and int(public_quota_status.get("available_count", 0)) > 0
            and int(public_quota_status.get("sold_out_count", 0)) == 0
            and int(public_quota_status.get("unknown_count", 0)) == 0
        ):
            quota_status = "confirmed_available"
            quota_evidence_complete = True
        if pxmart_quota_has_unknown:
            quota_evidence_complete = False
        title = document.title
        hint = re.sub(r"\s+", " ", task.title_hint).strip()
        generic_titles = {
            "活動訊息",
            "最新消息",
            "優惠活動",
            "台灣pay",
            "橘子支付",
            "line pay money",
            "redirecting...",
        }
        title_is_generic = (
            title == "未辨識活動名稱"
            or len(title) < 4
            or title.strip().lower() in generic_titles
            or title.startswith("悠遊付｜一卡一付")
            or title.startswith("活動訊息")
            or "{{" in title
        )
        if hint and 4 <= len(hint) <= 180 and title_is_generic:
            title = hint
            title_is_generic = False
        if title_is_generic:
            excluded = generic_titles | {"首頁", "回上一頁", "活動內容", "活動訊息"}
            content_title = next(
                (
                    line.strip()
                    for line in document.text.splitlines()[:50]
                    if 6 <= len(line.strip()) <= 180
                    and line.strip().lower() not in excluded
                    and not line.strip().startswith(("首頁", "Menu", ":::", "活動訊息 -"))
                ),
                "",
            )
            if content_title:
                title = content_title
        evidence: list[Evidence] = []
        if metadata.get("public_script_sha256"):
            evidence.append(Evidence(metadata["public_script_source"],
                f"從官方頁所連結的公開資料讀取{len(metadata['offer_scopes'])}項回饋摘要；不執行腳本，完整子活動辦法仍待核對。",
                collected.fetched_at, kind="official_public_benefit_data", content_hash=metadata["public_script_sha256"]))
        if metadata.get("member_terms_complete"):
            evidence.append(Evidence(metadata["member_terms_source"],
                f"已逐一核對{metadata['visible_count']}個公開顯示通路的條件；未顯示或已取消的JSON記錄不套用本期日期。個人券況及未公告名額仍請查App。",
                collected.fetched_at, kind="official_modal_terms", content_hash=metadata["member_terms_sha256"]))
        if media:
            evidence.append(Evidence(media["asset_url"], media["excerpt"], collected.fetched_at,
                kind="official_image_terms", content_hash=media["sha256"]))
        if task.adapter in {"gamapay_parking_terms", "twqr_gamapay_detail"}:
            evidence.append(Evidence(document.url, metadata["linked_terms_excerpt"], collected.fetched_at,
                kind="official_organizer_terms", content_hash=document.content_hash))
        if quota_evidence_excerpt:
            quota_api_notice = (
                str(public_quota_status.get("notice", ""))
                if isinstance(public_quota_status, dict)
                else ""
            )
            from_quota_api = bool(quota_api_notice and quota_api_notice in quota_evidence_excerpt)
            evidence.append(
                Evidence(
                    source_url=(
                        str(public_quota_status.get("source_url", task.display_url))
                        if from_quota_api
                        else task.display_url
                    ),
                    excerpt=quota_evidence_excerpt,
                    observed_at=collected.fetched_at,
                    kind="activity_status_api" if from_quota_api else "activity_page",
                    content_hash=document.content_hash,
                )
            )
        available_notice = (
            str(public_quota_status.get("available_notice", ""))
            if isinstance(public_quota_status, dict)
            else ""
        )
        if available_notice:
            evidence.append(
                Evidence(
                    source_url=str(public_quota_status.get("source_url", task.display_url)),
                    excerpt=available_notice[:500],
                    observed_at=collected.fetched_at,
                    kind="activity_status_api",
                    content_hash=document.content_hash,
                )
            )
        conditions_summary = summarize_conditions(document.text)
        if metadata.get('verified_icash_previous_url'):
            evidence.append(Evidence(metadata['verified_icash_previous_url'], document.url,
                collected.fetched_at, kind='official_icash_url_alias', content_hash=document.content_hash))
        if task.adapter == "linepaymoney_detail":
            content = document.text.split("活動內容", 1)[-1].split("活動注意事項", 1)[0]
            conditions_summary = summarize_conditions(content, limit=400)
            if "行銷資訊提供政策" in document.text:
                conditions_summary += " 須先同意行銷資訊提供政策；資格、邀請操作及券使用限制以官方辦法為準。"
            if "任務進度" in document.text:
                conditions_summary += " 個人任務進度與券況請查App，公開無法確認。"
        directory_reason = review_reason(task.provider["id"], task.display_url, document.text, date_range)
        is_directory = (directory_reason.startswith("本頁彙整") or bool(metadata.get('offer_scopes'))) and not metadata.get("member_terms_complete")
        review_required = (
            is_directory
            or date_range.confidence in {"none", "low"}
            or lifecycle == "unknown"
            or "monitor_review_required: true" in document.text
            or quota_status == "unknown_source_failure"
            or pxmart_quota_has_unknown
            or bool(metadata.get("media_review_issue"))
        )
        return Activity(
            provider_id=task.provider["id"],
            provider_name=task.provider["name"],
            title=title,
            url=task.display_url,
            source_url=document.url,
            external_id=task.external_id or external_id_from_url(task.display_url) or external_id_from_url(document.url),
            start_date=date_range.start.isoformat() if date_range.start else None,
            end_date=date_range.end.isoformat() if date_range.end else None,
            lifecycle=lifecycle,
            quota_status=quota_status,
            quota_evidence_complete=quota_evidence_complete,
            review_required=review_required,
            date_confidence=date_range.confidence,
            conditions_summary=conditions_summary,
            fetched_at=collected.fetched_at,
            content_hash=document.content_hash,
            evidence=evidence,
            components=quota_components,
            review_reasons=[metadata.get("media_review_issue") or metadata.get("monitor_review_reason") or review_reason(task.provider["id"], task.display_url, document.text, date_range)] if review_required else [],
            offer_scopes=metadata.get("offer_scopes", []),
        )

    @staticmethod
    def _deduplicate(activities: list[Activity]) -> list[Activity]:
        selected: dict[tuple[str, str], Activity] = {}
        for item in activities:
            key = (item.provider_id, f"id:{item.external_id}" if item.external_id else canonical_url(item.url))
            current = selected.get(key)
            if current is None or (current.review_required and not item.review_required):
                selected[key] = item
        return list(selected.values())

    def _collapse_partner_aliases(self, activities):
        canonical_offers = {(a.provider_id, canonical_url(a.url)) for a in activities}
        for provider in self.config["providers"]:
            for source in provider.get("sources", []):
                if source.get("adapter") != "official_partner_status":
                    continue
                target = (provider["id"], canonical_url(source["display_url"]))
                if target not in canonical_offers:
                    continue
                for activity in activities:
                    if activity.provider_id == provider["id"] and canonical_url(activity.url) == canonical_url(source["url"]):
                        activity.record_kind = "source_asset"
                        activity.lifecycle = "reference"
                        activity.review_required = False
                        activity.review_reasons = []
                        activity.conditions_summary = "原活動的主辦銀行辦法來源；名額證據已合併至原活動，不重複計入優惠數。"

    def _reconcile_offer_scopes(self, activities):
        by_url = {(a.provider_id, canonical_url(a.url)): a for a in activities}
        for activity in activities:
            for proof in activity.evidence:
                if proof.kind == 'official_icash_url_alias' and proof.observed_at == activity.fetched_at:
                    by_url[(activity.provider_id, canonical_url(proof.source_url))] = activity
        for activity in activities:
            if not activity.offer_scopes or not activity.review_required:
                continue
            remaining = 0
            for row in activity.offer_scopes:
                if row.get("end_date") and row["end_date"] < self.now.date().isoformat():
                    row["verification"] = "expired_official_card"
                    continue
                leaf = by_url.get((activity.provider_id, canonical_url(row.get("terms_url", ""))))
                if leaf is None and activity.provider_id == 'icashpay':
                    current_url = self._icash_alias_urls.get(canonical_url(row.get('terms_url', '')))
                    if current_url:
                        leaf = by_url.get((activity.provider_id, current_url))
                if leaf and leaf is not activity and not leaf.review_required and leaf.fetched_at == activity.fetched_at:
                    if row['terms_url'] != leaf.url:
                        row['original_terms_url'] = row['terms_url']
                        row['terms_url'] = leaf.url
                    row.update(verification="linked_official_terms_verified", linked_start_date=leaf.start_date,
                               linked_end_date=leaf.end_date, quota_status=leaf.quota_status)
                    if row.get("end_date") and row["end_date"] != leaf.end_date:
                        row["verification"] = "directory_detail_period_conflict"
                        remaining += 1
                else:
                    remaining += 1
            activity.review_reasons = [f"已分列{len(activity.offer_scopes)}項子優惠的期間、摘要與官方辦法；仍有{remaining}項缺完整辦法或總覽與明細期間不同，不能用單一日期或額滿狀態代表全頁。"]

    def _apply_announcements(self, activities: list[Activity]) -> None:
        activity_docs = {
            (item.task.provider["id"], canonical_url(item.task.display_url)): item.document.text
            for item in self.activity_documents
        }
        for announcement in self.announcement_documents:
            assessment = analyze_quota(announcement.document.text)
            if assessment.status not in {"partial_sold_out", "sold_out"}:
                continue
            for activity in activities:
                if activity.lifecycle == "withdrawn":
                    continue
                if activity.provider_id != announcement.task.provider["id"]:
                    continue
                direct_partner = (announcement.task.adapter == "official_partner_status"
                    and canonical_url(activity.url) == canonical_url(announcement.task.display_url))
                if canonical_url(activity.url) == canonical_url(announcement.task.display_url) and not direct_partner:
                    # mixed_detail pages are already assessed as activity pages;
                    # applying the identical document again duplicates evidence
                    # and partial-period components.
                    continue
                activity_text = activity_docs.get((activity.provider_id, canonical_url(activity.url)), "")
                matched, method, score = (True, "configured_official_partner", 1.0) if direct_partner else match_announcement(
                    activity_url=activity.url,
                    activity_title=activity.title,
                    activity_text=activity_text,
                    announcement_url=announcement.task.display_url,
                    announcement_title=announcement.task.title_hint or announcement.document.title,
                    announcement_text=announcement.document.text,
                )
                if not matched:
                    continue
                if assessment.status == "sold_out" or activity.quota_status != "sold_out":
                    activity.quota_status = assessment.status
                activity.quota_evidence_complete = True
                for component in assessment.components:
                    if component not in activity.components:
                        activity.components.append(component)
                activity.evidence.append(
                    Evidence(
                        source_url=announcement.document.url if direct_partner else announcement.task.display_url,
                        excerpt=assessment.evidence_excerpt,
                        observed_at=announcement.fetched_at,
                        kind=f"latest_announcement:{method}:{score:.2f}",
                        content_hash=announcement.document.content_hash,
                    )
                )
