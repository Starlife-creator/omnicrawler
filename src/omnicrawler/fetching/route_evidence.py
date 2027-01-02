"""Versioned HTTP/browser route evidence table for one verified fetch group."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..core.config import AppConfig
from ..core.models import CrawlRequest
from . import session_state

DECISIONS = ("http_equivalent", "browser_required")
DEFAULT_TTL_SECONDS = 7 * 86_400
MINIMUM_SAMPLES = 3


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def route_group(config: AppConfig, request: CrawlRequest) -> dict[str, Any]:
    """Group identity: anything that can change the route output is pinned here."""
    browser = config.section("browser")
    http = config.section("http")
    template = config.section("template")
    headers = http.get("headers", {}) or {}
    language = headers.get("accept-language") or headers.get("Accept-Language") or ""
    fields = hashlib.sha256(_canonical({
        "extract": config.section("extract"), "template": template,
    }).encode("utf-8")).hexdigest()[:16]
    interaction = hashlib.sha256(_canonical({
        "actions": browser.get("actions", []), "wait_until": browser.get("wait_until", ""),
        "readiness": browser.get("readiness", {}), "collection": browser.get("collection", {}),
    }).encode("utf-8")).hexdigest()[:16]
    parts = {
        "host": urlsplit(request.url).netloc.lower(),
        "kind": str(request.kind),
        "source_kind": config.source_kind,
        "template_id": str(template.get("id") or template.get("name") or ""),
        "fields": fields, "interaction": interaction,
        "compartment": session_state.context_key_for_request(config, request),
        "language": str(language),
    }
    return {"key": hashlib.sha256(_canonical(parts).encode("utf-8")).hexdigest(), "parts": parts}


def _path(config: AppConfig) -> Path:
    return config.workspace / "route_evidence.sqlite3"


class RouteEvidenceStore:
    """Small durable table; absent file means no group has been verified yet."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def _open(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute("CREATE TABLE IF NOT EXISTS route_evidence("
                           "group_key TEXT PRIMARY KEY,decision TEXT NOT NULL,"
                           "evidence_json TEXT NOT NULL,verified_at REAL NOT NULL,"
                           "expires_at REAL NOT NULL,invalidated TEXT NOT NULL DEFAULT '')")
        connection.execute("CREATE TABLE IF NOT EXISTS route_samples("
                           "group_key TEXT NOT NULL,sample_key TEXT NOT NULL,decision TEXT,"
                           "comparison_json TEXT NOT NULL,observed_at REAL NOT NULL,"
                           "PRIMARY KEY(group_key,sample_key))")
        return connection

    def lookup(self, key: str, now: float | None = None) -> dict[str, Any] | None:
        if not self.path.is_file():
            return None
        with closing(self._open()) as connection:
            row = connection.execute(
                "SELECT * FROM route_evidence WHERE group_key=? AND invalidated='' AND expires_at>?",
                (key, time.time() if now is None else now)).fetchone()
            return None if row is None else dict(row)

    def record(self, key: str, decision: str, evidence: dict[str, Any],
               verified_at: float, expires_at: float) -> None:
        if decision not in DECISIONS:
            raise ValueError("未知路线结论")
        if expires_at <= verified_at:
            raise ValueError("路线证据过期时间必须晚于验证时间")
        with closing(self._open()) as connection:
            connection.execute(
                "INSERT INTO route_evidence(group_key,decision,evidence_json,verified_at,expires_at,invalidated) "
                "VALUES(?,?,?,?,?,'') ON CONFLICT(group_key) DO UPDATE SET decision=excluded.decision,"
                "evidence_json=excluded.evidence_json,verified_at=excluded.verified_at,"
                "expires_at=excluded.expires_at,invalidated=''",
                (key, decision, _canonical(evidence), verified_at, expires_at))
            connection.commit()

    def invalidate(self, key: str, reason: str, now: float | None = None) -> None:
        if not self.path.is_file():
            return
        with closing(self._open()) as connection:
            connection.execute(
                "UPDATE route_evidence SET invalidated=? WHERE group_key=?",
                (str(reason)[:200], key))
            connection.commit()

    def rows(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        with closing(self._open()) as connection:
            return [dict(row) for row in connection.execute("SELECT * FROM route_evidence")]

    def samples(self, group_key: str) -> list[dict[str, Any]]:
        """Return distinct page samples for one group (never a supplied count)."""
        if not self.path.is_file():
            return []
        with closing(self._open()) as connection:
            return [dict(row) for row in connection.execute(
                "SELECT * FROM route_samples WHERE group_key=? ORDER BY observed_at, sample_key", (group_key,))]

    def record_sample(self, group_key: str, sample_key: str, decision: str | None,
                      comparison: dict[str, Any], observed_at: float) -> None:
        with closing(self._open()) as connection:
            connection.execute(
                "INSERT INTO route_samples(group_key,sample_key,decision,comparison_json,observed_at) "
                "VALUES(?,?,?,?,?) ON CONFLICT(group_key,sample_key) DO UPDATE SET "
                "decision=excluded.decision,comparison_json=excluded.comparison_json,"
                "observed_at=excluded.observed_at",
                (group_key, sample_key, decision, _canonical(comparison), observed_at))
            connection.commit()

    def clear_samples(self, group_key: str) -> None:
        if not self.path.is_file():
            return
        with closing(self._open()) as connection:
            connection.execute("DELETE FROM route_samples WHERE group_key=?", (group_key,))
            connection.commit()


def route_decision_for_request(config: AppConfig, request: CrawlRequest, now: float | None = None) -> str | None:
    info = route_group(config, request)
    row = RouteEvidenceStore(_path(config)).lookup(info["key"], now)
    return None if row is None else str(row["decision"])


def invalidate_route_for_request(config: AppConfig, request: CrawlRequest, reason: str) -> None:
    info = route_group(config, request)
    RouteEvidenceStore(_path(config)).invalidate(info["key"], reason)


def _record_rows(records: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for record in records or []:
        if isinstance(record, dict):
            kind = record.get("record_type", "")
            data = record.get("data", {})
        else:
            kind = getattr(record, "record_type", "")
            data = getattr(record, "data", {})
        if not isinstance(data, dict):
            data = {"value": data}
        rows.append({"record_type": kind, "data": data})
    return rows


def _canonical_records(rows: list[dict[str, Any]]) -> list[str]:
    return sorted(_canonical(row) for row in rows)


def _nonempty(data: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in data.items() if value not in (None, "", [], {}, ())}


def _row_covers(big: dict[str, Any], small: dict[str, Any], *, strict: bool) -> bool:
    if (big["record_type"] != small["record_type"] or not isinstance(big["data"], dict)
            or not isinstance(small["data"], dict)):
        return False
    big_values = _nonempty(big["data"])
    small_values = _nonempty(small["data"])
    if not all(key in big_values and big_values[key] == value
               for key, value in small_values.items()):
        return False
    return (len(big_values) > len(small_values)) if strict else True


def _browser_covers_http(browser: list[dict[str, Any]], http: list[dict[str, Any]]) -> bool:
    if len(browser) < len(http) or not browser:
        return False
    if not http:
        # HTTP delivered no records while the browser delivered real ones.
        return True
    used: set[int] = set()
    strict = False
    for small in http:
        matched = False
        for index, big in enumerate(browser):
            if index in used:
                continue
            if _row_covers(big, small, strict=True):
                used.add(index)
                matched = True
                strict = True
                break
            if _row_covers(big, small, strict=False):
                used.add(index)
                matched = True
                break
        if not matched:
            return False
    return strict or len(browser) > len(http)


def _discovery_rows(discovery: Any) -> list[str]:
    rows: list[str] = []
    for item in discovery or []:
        if isinstance(item, str):
            rows.append(_canonical({"method": "GET", "url": item}))
        elif isinstance(item, dict):
            rows.append(_canonical({"method": str(item.get("method", "GET")), "url": str(item.get("url", ""))}))
        else:
            rows.append(_canonical({"method": str(getattr(item, "method", "GET")),
                                    "url": str(getattr(item, "url", ""))}))
    return sorted(set(rows))


def compare_route_outputs(
    http_records: Any, browser_records: Any, *,
    http_discovery: Any = None, browser_discovery: Any = None,
) -> dict[str, Any]:
    """Compare extracted records and discovered follow-up requests from both routes."""
    http_rows = _record_rows(http_records)
    browser_rows = _record_rows(browser_records)
    same = _canonical_records(http_rows) == _canonical_records(browser_rows)
    browser_superset = False if same else _browser_covers_http(browser_rows, http_rows)
    http_links = set(_discovery_rows(http_discovery))
    browser_links = set(_discovery_rows(browser_discovery))
    links_cover = http_links <= browser_links
    if same and http_links == browser_links:
        decision = "http_equivalent"
    elif links_cover and (browser_superset or (same and browser_links > http_links)):
        decision = "browser_required"
    else:
        decision = None
    return {
        "decision": decision, "http_records": len(http_rows), "browser_records": len(browser_rows),
        "same": same, "browser_superset": browser_superset,
        "http_discovery": len(http_links), "browser_discovery": len(browser_links),
        "discovery_same": http_links == browser_links, "browser_discovery_superset": browser_links > http_links,
    }


def _observation_sample_key(request: CrawlRequest) -> str:
    """Stable page identity; repeated observations of one page are one sample."""
    return hashlib.sha256(_canonical({
        "method": request.method.upper(), "url": request.url, "kind": request.kind,
    }).encode("utf-8")).hexdigest()


def record_paired_observation(
    config: AppConfig, request: CrawlRequest, http_records: Any, browser_records: Any, *,
    ttl_seconds: int = DEFAULT_TTL_SECONDS, now: float | None = None,
    samples: int | None = None, minimum_samples: int = MINIMUM_SAMPLES,
    details: dict[str, Any] | None = None,
    http_discovery: Any = None, browser_discovery: Any = None,
) -> dict[str, Any]:
    """Record one independently paired page observation, never a supplied count.

    A group becomes eligible only after at least three *distinct* pages have
    matching paired outcomes. ``samples`` is retained for signature
    compatibility but deliberately ignored: a caller cannot promote one page by
    passing a number, and repeating one page cannot add independent samples.
    A page whose HTTP and browser outputs disagree invalidates the group.
    Mixed page decisions keep the safe group choice: browser_required.
    """
    if ttl_seconds <= 0:
        raise ValueError("路线证据有效期必须为正")
    moment = time.time() if now is None else now
    threshold = max(MINIMUM_SAMPLES, int(minimum_samples))
    info = route_group(config, request)
    store = RouteEvidenceStore(_path(config))
    comparison = compare_route_outputs(
        http_records, browser_records, http_discovery=http_discovery, browser_discovery=browser_discovery,
    )
    decision = comparison["decision"]
    sample_key = _observation_sample_key(request)
    store.record_sample(info["key"], sample_key, decision, comparison, moment)
    window = [row for row in store.samples(info["key"])
              if float(row["observed_at"]) >= moment - ttl_seconds]
    decisions = {row["decision"] for row in window if row["decision"] is not None}
    common = {"key": info["key"], "samples": len(window), "minimum_samples": threshold,
              "sample_key": sample_key}
    if decision is None or any(row["decision"] is None for row in window):
        store.invalidate(info["key"], "paired_output_mismatch")
        # Start calibration from scratch after an invalidating observation.
        store.clear_samples(info["key"])
        return {**comparison, **common, "decision": None, "reason": "paired_output_mismatch"}
    if len(window) < threshold:
        return {**comparison, **common, "decision": None, "reason": "insufficient_samples"}
    # A group may contain both HTTP-equivalent and browser-required pages (for
    # example a dynamic parent with static detail pages).  Never reuse HTTP
    # evidence for the mixed group: the safe group decision is browser_required.
    group_decision = "browser_required" if len(decisions) > 1 else next(iter(decisions), decision)
    evidence = {**comparison, "samples": len(window), "minimum_samples": threshold,
                "sample_keys": sorted(str(row["sample_key"]) for row in window),
                "page_decisions": {str(row["sample_key"]): row["decision"] for row in window},
                **(details or {})}
    store.record(info["key"], group_decision, evidence, moment, moment + ttl_seconds)
    return {"decision": group_decision, "key": info["key"], "parts": info["parts"], "evidence": evidence,
            "samples": len(window), "minimum_samples": threshold}
