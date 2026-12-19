from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .fetch import canonical_url
from .models import Activity, RunResult
from .status import analyze_quota


SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS activities (
    activity_id TEXT PRIMARY KEY,
    provider_id TEXT NOT NULL,
    provider_name TEXT NOT NULL,
    external_id TEXT,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    source_url TEXT NOT NULL,
    start_date TEXT,
    end_date TEXT,
    lifecycle TEXT NOT NULL,
    quota_status TEXT NOT NULL,
    quota_evidence_complete INTEGER NOT NULL,
    review_required INTEGER NOT NULL,
    date_confidence TEXT NOT NULL,
    conditions_summary TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_activities_lifecycle ON activities(lifecycle);
CREATE INDEX IF NOT EXISTS idx_activities_provider ON activities(provider_id);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    mode TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    run_status TEXT NOT NULL,
    expected_sources INTEGER NOT NULL,
    succeeded_sources INTEGER NOT NULL,
    failed_sources INTEGER NOT NULL,
    activity_count INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS source_attempts (
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    provider_id TEXT NOT NULL,
    provider_name TEXT NOT NULL,
    source_name TEXT NOT NULL,
    role TEXT NOT NULL,
    url TEXT NOT NULL,
    ok INTEGER NOT NULL,
    status_code INTEGER,
    final_url TEXT,
    error TEXT,
    fetched_at TEXT NOT NULL,
    discovered_count INTEGER NOT NULL,
    coverage_issue TEXT
);
CREATE TABLE IF NOT EXISTS discovery_state (
    provider_id TEXT PRIMARY KEY,
    highest_valid_event_id INTEGER NOT NULL,
    scan_frontier_event_id INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
"""


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.connection = sqlite3.connect(path)
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript(SCHEMA)
        # Explicitly begin before the first ALTER so schema changes and their
        # data backfill commit or roll back as one migration.  Relying on the
        # connection context alone would not start a transaction until the
        # UPDATE, leaving ALTER TABLE committed separately.
        with self.connection:
            self.connection.execute("BEGIN")
            self._remove_legacy_unique_url_constraint()
            self._normalize_jkopay_legacy_external_ids()
            self._ensure_column("source_attempts", "coverage_issue", "TEXT")
            self._ensure_column(
                "discovery_state",
                "scan_frontier_event_id",
                "INTEGER NOT NULL DEFAULT 0",
            )
            self.connection.execute(
                """
                UPDATE discovery_state
                SET scan_frontier_event_id = highest_valid_event_id
                WHERE scan_frontier_event_id = 0 AND highest_valid_event_id > 0
                """
            )

    def _remove_legacy_unique_url_constraint(self) -> None:
        row = self.connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'activities'"
        ).fetchone()
        schema = str(row["sql"] or "") if row else ""
        if not re.search(r"\burl\s+TEXT\s+NOT\s+NULL\s+UNIQUE\b", schema, re.I):
            return
        self.connection.execute(
            """
            CREATE TABLE activities_without_unique_url (
                activity_id TEXT PRIMARY KEY,
                provider_id TEXT NOT NULL,
                provider_name TEXT NOT NULL,
                external_id TEXT,
                title TEXT NOT NULL,
                url TEXT NOT NULL,
                source_url TEXT NOT NULL,
                start_date TEXT,
                end_date TEXT,
                lifecycle TEXT NOT NULL,
                quota_status TEXT NOT NULL,
                quota_evidence_complete INTEGER NOT NULL,
                review_required INTEGER NOT NULL,
                date_confidence TEXT NOT NULL,
                conditions_summary TEXT NOT NULL,
                fetched_at TEXT NOT NULL,
                content_hash TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL
            )
            """
        )
        self.connection.execute(
            """
            INSERT INTO activities_without_unique_url
            SELECT
                activity_id, provider_id, provider_name, external_id, title, url, source_url,
                start_date, end_date, lifecycle, quota_status, quota_evidence_complete,
                review_required, date_confidence, conditions_summary, fetched_at, content_hash,
                payload_json, first_seen_at, last_seen_at
            FROM activities
            """
        )
        self.connection.execute("DROP TABLE activities")
        self.connection.execute(
            "ALTER TABLE activities_without_unique_url RENAME TO activities"
        )
        self.connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_activities_lifecycle ON activities(lifecycle)"
        )
        self.connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_activities_provider ON activities(provider_id)"
        )

    def _ensure_column(self, table: str, column: str, definition: str) -> None:
        columns = {
            str(row["name"])
            for row in self.connection.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if column not in columns:
            self.connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def _normalize_jkopay_legacy_external_ids(self) -> None:
        """Merge IDs from the former route-prefixed JkoPay adapter.

        The official site exposes the same activity under campaign/event route
        aliases. Older runs stored IDs such as ``campaign-jkodrink`` while the
        stable official identity is the route slug. Leaving both IDs in the
        durable store makes every later report count the activity twice.
        """
        rows = self.connection.execute(
            """
            SELECT activity_id, external_id, payload_json, url, fetched_at
            FROM activities
            WHERE provider_id = 'jkopay'
              AND (external_id LIKE 'campaign-%' OR external_id LIKE 'event-%' OR external_id IS NULL)
            """
        ).fetchall()
        for row in rows:
            external_id = str(row["external_id"] or "")
            normalized = re.sub(r"^(?:campaign|event)-", "", external_id, flags=re.I)
            if not external_id:
                url = urlsplit(row["url"])
                match = re.fullmatch(r"/(?:zh-TW/)?(?:event|campaign)/([A-Za-z0-9_-]+)", url.path)
                normalized = match[1] if url.hostname == "mkt.jkopay.com" and match else ""
            if not normalized or normalized == external_id:
                continue
            target_id = self.activity_id(
                Activity(
                    provider_id="jkopay",
                    provider_name="街口支付",
                    title="migration",
                    url="https://mkt.jkopay.com/",
                    source_url="https://mkt.jkopay.com/",
                    external_id=normalized,
                )
            )
            collision = self.connection.execute(
                "SELECT fetched_at FROM activities WHERE activity_id = ?",
                (target_id,),
            ).fetchone()
            if collision:
                def observed(value):
                    try:
                        return datetime.fromisoformat(value).timestamp()
                    except (TypeError, ValueError):
                        return float("-inf")
                # Same official identity: retain the newer verified payload,
                # rather than always retaining the historical canonical row.
                if observed(row["fetched_at"]) <= observed(collision["fetched_at"]):
                    self.connection.execute("DELETE FROM activities WHERE activity_id = ?", (row["activity_id"],))
                    continue
                self.connection.execute("DELETE FROM activities WHERE activity_id = ?", (target_id,))
            payload = json.loads(str(row["payload_json"]))
            payload["external_id"] = normalized
            self.connection.execute(
                """
                UPDATE activities
                SET activity_id = ?, external_id = ?, payload_json = ?
                WHERE activity_id = ?
                """,
                (
                    target_id,
                    normalized,
                    json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    row["activity_id"],
                ),
            )

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @staticmethod
    def activity_id(activity: Activity) -> str:
        identity = f"id:{activity.external_id}" if activity.external_id else canonical_url(activity.url)
        value = f"{activity.provider_id}\0{identity}".encode()
        return hashlib.sha256(value).hexdigest()[:24]

    def reconcile_icash_aliases(self, activities: list[Activity]) -> None:
        """Rekey only aliases proved by a fresh official response/catalogue.

        This is part of saving a run, so quota history and first_seen survive
        the site migration and the old/new URLs do not become two offers.
        """
        for activity in activities:
            if activity.provider_id != 'icashpay':
                continue
            current = urlsplit(activity.url)
            if (current.hostname != 'www.icashpay.com.tw'
                    or not re.fullmatch(r'/Activity/Detail/\d+', current.path, re.I)):
                continue
            for proof in activity.evidence:
                old = urlsplit(proof.source_url)
                if (proof.kind != 'official_icash_url_alias' or proof.observed_at != activity.fetched_at
                        or proof.excerpt != activity.url or old.hostname != current.hostname
                        or not re.fullmatch(r'/advertMessage/view/id/\d+', old.path)):
                    continue
                row = self.connection.execute(
                    "SELECT activity_id, payload_json FROM activities WHERE provider_id = 'icashpay' AND url = ?",
                    (canonical_url(proof.source_url),)).fetchone()
                if not row:
                    continue
                target = self.activity_id(activity)
                collision = self.connection.execute('SELECT 1 FROM activities WHERE activity_id = ?', (target,)).fetchone()
                if collision and target != row['activity_id']:
                    raise ValueError('Conflicting icash URL aliases require review')
                previous = json.loads(row['payload_json'])
                previous['url'] = activity.url
                self.connection.execute('UPDATE activities SET activity_id = ?, url = ?, payload_json = ? WHERE activity_id = ?',
                    (target, activity.url, json.dumps(previous, ensure_ascii=False), row['activity_id']))

    def merge_persistent_status(self, activities: list[Activity]) -> None:
        """Keep confirmed quota evidence until an explicit reopening is observed.

        Latest-news pages are finite lists, so an older sold-out announcement can
        disappear even though the promotion did not reopen.  Absence in a later
        crawl is therefore not evidence for downgrading a confirmed state.
        """
        rank = {"partial_sold_out": 1, "sold_out": 2}
        for activity in activities:
            row = self.connection.execute(
                "SELECT payload_json FROM activities WHERE activity_id = ?",
                (self.activity_id(activity),),
            ).fetchone()
            if not row:
                continue
            previous = activity_from_dict(json.loads(row["payload_json"]))
            # A reused URL/id with a verified later campaign period is a new quota.
            try:
                new_start, new_end = date.fromisoformat(activity.start_date), date.fromisoformat(activity.end_date)
                old_start, old_end = date.fromisoformat(previous.start_date), date.fromisoformat(previous.end_date)
                new_period = (activity.date_confidence == "high" and previous.date_confidence == "high"
                              and old_start <= old_end < new_start <= new_end)
            except (TypeError, ValueError):
                new_period = False
            if new_period or (activity.quota_status == "confirmed_available" and activity.quota_evidence_complete):
                continue
            previous_rank = rank.get(previous.quota_status, 0)
            corrected_pxpay_shared_page = (
                activity.provider_id == "pxpay"
                and activity.url.startswith(
                    "https://www.pxmart.com.tw/campaign/pxpay-card/"
                )
            )
            # Do not perpetuate a historical false positive after the quota
            # parser learns that its sole evidence was a conditional rule.
            # A sentence such as "若交易成功後未收到…即為已額滿" describes
            # eligibility; it is not an official announcement that the quota
            # has actually been filled.
            previous_has_conditional_only_evidence = bool(previous.evidence) and not any(
                analyze_quota(item.excerpt).status in rank
                for item in previous.evidence
            )
            if previous_rank and activity.quota_status in {
                "not_marked_full",
                "unknown_app_only",
                "unknown_source_failure",
                "unknown",
            } and not previous_has_conditional_only_evidence:
                activity.quota_status = previous.quota_status
                activity.quota_evidence_complete = previous.quota_evidence_complete
            elif (
                previous.quota_status == "unknown_app_only"
                and activity.quota_status == "not_marked_full"
                and not corrected_pxpay_shared_page
            ):
                activity.quota_status = "unknown_app_only"
                activity.quota_evidence_complete = False

            preserve_previous_evidence = not (
                corrected_pxpay_shared_page
                and previous.quota_status == "unknown_app_only"
                and activity.quota_status == "not_marked_full"
            ) and not previous_has_conditional_only_evidence
            if preserve_previous_evidence:
                evidence_keys = {
                    (item.source_url, item.excerpt)
                    for item in activity.evidence
                }
                for item in previous.evidence:
                    key = (item.source_url, item.excerpt)
                    if key not in evidence_keys:
                        activity.evidence.insert(0, item)
                        evidence_keys.add(key)
                for component in previous.components:
                    if component not in activity.components:
                        activity.components.insert(0, component)

    def upsert_activity(self, activity: Activity) -> None:
        activity_id = self.activity_id(activity)
        payload = json.dumps(activity.to_dict(), ensure_ascii=False, sort_keys=True)
        self.connection.execute(
            """
            INSERT INTO activities (
                activity_id, provider_id, provider_name, external_id, title, url, source_url,
                start_date, end_date, lifecycle, quota_status, quota_evidence_complete,
                review_required, date_confidence, conditions_summary, fetched_at, content_hash,
                payload_json, first_seen_at, last_seen_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(activity_id) DO UPDATE SET
                provider_name=excluded.provider_name,
                external_id=COALESCE(excluded.external_id, activities.external_id),
                title=excluded.title,
                url=excluded.url,
                source_url=excluded.source_url,
                start_date=excluded.start_date,
                end_date=excluded.end_date,
                lifecycle=excluded.lifecycle,
                quota_status=excluded.quota_status,
                quota_evidence_complete=excluded.quota_evidence_complete,
                review_required=excluded.review_required,
                date_confidence=excluded.date_confidence,
                conditions_summary=excluded.conditions_summary,
                fetched_at=excluded.fetched_at,
                content_hash=excluded.content_hash,
                payload_json=excluded.payload_json,
                last_seen_at=excluded.last_seen_at
            """,
            (
                activity_id,
                activity.provider_id,
                activity.provider_name,
                activity.external_id,
                activity.title,
                canonical_url(activity.url),
                activity.source_url,
                activity.start_date,
                activity.end_date,
                activity.lifecycle,
                activity.quota_status,
                int(activity.quota_evidence_complete),
                int(activity.review_required),
                activity.date_confidence,
                activity.conditions_summary,
                activity.fetched_at,
                activity.content_hash,
                payload,
                activity.fetched_at,
                activity.fetched_at,
            ),
        )

    def save_run(self, run: RunResult) -> None:
        coverage = run.coverage
        with self.connection:
            for activity in run.activities:
                self.upsert_activity(activity)
            self.connection.execute(
                """
                INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run.run_id,
                    run.mode,
                    run.started_at,
                    run.finished_at,
                    coverage["status"],
                    coverage["expected"],
                    coverage["succeeded"],
                    coverage["failed"],
                    len(run.activities),
                ),
            )
            self.connection.executemany(
                """
                INSERT INTO source_attempts (
                    run_id, provider_id, provider_name, source_name, role, url, ok,
                    status_code, final_url, error, fetched_at, discovered_count, coverage_issue
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        run.run_id,
                        item.provider_id,
                        item.provider_name,
                        item.source_name,
                        item.role,
                        item.url,
                        int(item.ok),
                        item.status_code,
                        item.final_url,
                        item.error,
                        item.fetched_at,
                        item.discovered_count,
                        item.coverage_issue,
                    )
                    for item in run.attempts
                ],
            )
            self.connection.executemany(
                """
                INSERT INTO discovery_state (
                    provider_id, highest_valid_event_id, scan_frontier_event_id, updated_at
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(provider_id) DO UPDATE SET
                    highest_valid_event_id=excluded.highest_valid_event_id,
                    scan_frontier_event_id=excluded.scan_frontier_event_id,
                    updated_at=excluded.updated_at
                """,
                [
                    (
                        provider_id,
                        int(values["highest_valid_event_id"]),
                        int(values["scan_frontier_event_id"]),
                        run.finished_at,
                    )
                    for provider_id, values in run.discovery_state_updates.items()
                ],
            )

    def load_discovery_state(self) -> dict[str, dict[str, int]]:
        rows = self.connection.execute(
            """
            SELECT provider_id, highest_valid_event_id, scan_frontier_event_id
            FROM discovery_state
            """
        ).fetchall()
        return {
            str(row["provider_id"]): {
                "highest_valid_event_id": int(row["highest_valid_event_id"]),
                "scan_frontier_event_id": int(row["scan_frontier_event_id"]),
            }
            for row in rows
        }

    def load_current(self) -> list[Activity]:
        rows = self.connection.execute("SELECT payload_json FROM activities ORDER BY provider_name, title").fetchall()
        return [activity_from_dict(json.loads(row["payload_json"])) for row in rows]

    def load_recheck_targets(self, today: date | None = None) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            """
            SELECT provider_id, provider_name, external_id, title, url, source_url, start_date, end_date,
                   CASE WHEN provider_id = 'icashpay' THEN payload_json END AS icash_payload
            FROM activities
            WHERE lifecycle IN ('active', 'upcoming', 'unknown')
            ORDER BY provider_id, url
            """
        ).fetchall()
        targets = []
        for row in rows:
            if today is not None and row['end_date'] and row['end_date'] < today.isoformat():
                continue
            target = dict(row)
            payload = target.pop('icash_payload')
            if payload:
                target['url_aliases'] = [e['source_url'] for e in json.loads(payload).get('evidence', [])
                    if e.get('kind') == 'official_icash_url_alias' and e.get('excerpt') == target['url']]
            targets.append(target)
        return targets

    def status_snapshot(self) -> dict[str, dict[str, str]]:
        rows = self.connection.execute(
            "SELECT activity_id, quota_status, lifecycle, title, url FROM activities"
        ).fetchall()
        return {row["activity_id"]: dict(row) for row in rows}

    def has_activities(self) -> bool:
        row = self.connection.execute("SELECT EXISTS(SELECT 1 FROM activities LIMIT 1)").fetchone()
        return bool(row[0])


def activity_from_dict(data: dict[str, Any]) -> Activity:
    from .models import Evidence

    evidence = [Evidence(**item) for item in data.pop("evidence", [])]
    return Activity(**data, evidence=evidence)
