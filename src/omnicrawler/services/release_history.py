"""Published release history with public and local observation cutoffs."""
from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_DATE_ONLY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_ACTIONS = frozenset({"release", "withdraw"})
_BASES = frozenset({"public", "local"})
_ZONES = {
    "UTC": "UTC", "ET": "America/New_York", "EST": "America/New_York", "EDT": "America/New_York",
    "CT": "America/Chicago", "CST": "America/Chicago", "CDT": "America/Chicago",
    "MT": "America/Denver", "MST": "America/Denver", "MDT": "America/Denver",
    "PT": "America/Los_Angeles", "PST": "America/Los_Angeles", "PDT": "America/Los_Angeles",
}


class ReleaseHistoryError(ValueError):
    """A fixed reason code, never the rejected input value."""


@dataclass(frozen=True, slots=True)
class _Event:
    version_id: str
    release_id: str
    period: str
    measure: str
    unit: str
    action: str
    value: Any
    quote: str
    source_url: str
    document_sha256: str
    published_at: str
    published_text: str
    published_timezone: str
    public_from: datetime
    date_only: bool
    local_date: date
    observed_at: datetime | None
    observed_text: str | None


def _zone(name: str) -> ZoneInfo:
    raw = name.strip()
    key = raw.upper()
    try:
        return ZoneInfo(_ZONES.get(key, raw))
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ReleaseHistoryError("invalid_timezone") from exc


def _parse_datetime(text: str) -> datetime:
    value = text.strip()
    if value.endswith(("z", "Z")):
        value = value[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(value)
    except ValueError as exc:
        raise ReleaseHistoryError("invalid_timestamp") from exc


def _utc_instant(value: Any, reason: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ReleaseHistoryError(reason)
    parsed = _parse_datetime(value)
    if parsed.tzinfo is None:
        raise ReleaseHistoryError(reason)
    return parsed.astimezone(UTC)


def _utc_text(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _value_key(value: Any) -> tuple[Any, ...]:
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            raise ReleaseHistoryError("invalid_value")
        try:
            number = Decimal(str(value)).normalize()
        except (InvalidOperation, ValueError) as exc:
            raise ReleaseHistoryError("invalid_value") from exc
        return ("number", str(number))
    if value is None:
        return ("null",)
    if isinstance(value, str):
        return ("string", value)
    try:
        return ("json", json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    except (TypeError, ValueError) as exc:
        raise ReleaseHistoryError("invalid_value") from exc


def _text(item: dict[str, Any], key: str, *, required: bool = True) -> str:
    value = item.get(key)
    if value is None and not required:
        return ""
    if not isinstance(value, str) or not value.strip():
        raise ReleaseHistoryError("invalid_observation")
    return value


def _publication(raw: Any, timezone_name: Any) -> tuple[datetime, bool, date, str]:
    if not isinstance(raw, str) or not raw.strip():
        raise ReleaseHistoryError("invalid_published_at")
    text = raw.strip()
    zone_name = timezone_name.strip() if isinstance(timezone_name, str) else ""
    zone: ZoneInfo | None = None
    if _DATE_ONLY.fullmatch(text):
        if not zone_name:
            raise ReleaseHistoryError("missing_published_timezone")
        zone = _zone(zone_name)
        day = date.fromisoformat(text)
        known_from = datetime.combine(day, time.max, tzinfo=zone).astimezone(UTC)
        return known_from, True, day, zone_name
    parsed = _parse_datetime(text)
    if parsed.tzinfo is None:
        if not zone_name:
            raise ReleaseHistoryError("missing_published_timezone")
        zone = _zone(zone_name)
        parsed = parsed.replace(tzinfo=zone)
        label = zone_name
    elif zone_name:
        zone = _zone(zone_name)
        label = zone_name
    else:
        zone = None
        label = str(parsed.tzinfo)
    local = parsed.astimezone(zone).date() if zone is not None else parsed.date()
    return parsed.astimezone(UTC), False, local, label


def _version_id(
    release_id: str, period: str, measure: str, unit: str, action: str,
    value: Any, public_from: datetime, date_only: bool, published_at: str,
    source_url: str, document_sha256: str, quote: str,
) -> str:
    payload = json.dumps([release_id, period, measure, unit, action, _value_key(value),
                          _utc_text(public_from), date_only, published_at, source_url,
                          document_sha256, quote], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _parse_event(item: Any) -> _Event:
    if not isinstance(item, dict):
        raise ReleaseHistoryError("invalid_observation")
    release_id = _text(item, "release_id").strip()
    period = _text(item, "period").strip()
    measure = _text(item, "measure").strip()
    unit = _text(item, "unit").strip()
    action = item.get("action", "release")
    if action not in _ACTIONS:
        raise ReleaseHistoryError("invalid_action")
    if action == "release":
        if "value" not in item:
            raise ReleaseHistoryError("missing_value")
        value = item["value"]
        _value_key(value)
    else:
        value = None
    quote = _text(item, "quote")
    source_url = _text(item, "source_url").strip()
    digest = item.get("document_sha256", "")
    if not isinstance(digest, str):
        raise ReleaseHistoryError("invalid_observation")
    public_from, date_only, local_date, timezone = _publication(
        item.get("published_at"), item.get("published_timezone"))
    published_at = str(item.get("published_at")).strip()
    published_text = item.get("published_text", "")
    if not isinstance(published_text, str):
        raise ReleaseHistoryError("invalid_observation")
    observed_at: datetime | None = None
    observed_text: str | None = None
    raw_observed = item.get("observed_at")
    if isinstance(raw_observed, str) and raw_observed.strip():
        try:
            parsed = _parse_datetime(raw_observed)
        except ReleaseHistoryError:
            parsed = None
        if parsed is not None and parsed.tzinfo is not None:
            observed_at = parsed.astimezone(UTC)
            observed_text = raw_observed.strip()
    version = _version_id(release_id, period, measure, unit, action, value,
                          public_from, date_only, published_at, source_url, digest, quote)
    return _Event(version, release_id, period, measure, unit, action, value, quote,
                  source_url, digest, published_at, published_text, timezone,
                  public_from, date_only, local_date, observed_at, observed_text)


def _parse_events(observations: Any) -> list[_Event]:
    if not isinstance(observations, (list, tuple)):
        raise ReleaseHistoryError("invalid_observations")
    unique: dict[str, _Event] = {}
    for item in observations:
        event = _parse_event(item)
        previous = unique.get(event.version_id)
        if previous is None:
            unique[event.version_id] = event
        elif event.observed_at is not None and (previous.observed_at is None
                                               or event.observed_at < previous.observed_at):
            unique[event.version_id] = replace(
                event, observed_text=event.observed_text or previous.observed_text)
    return list(unique.values())


def _order_key(event: _Event) -> tuple[datetime, int, str]:
    return (event.public_from, 1 if event.date_only else 0, event.version_id)


def _signature(event: _Event) -> tuple[str, tuple[Any, ...]]:
    return (event.action, _value_key(event.value))


def _same_local_day(date_only: _Event, other: _Event) -> bool:
    zone = _zone(date_only.published_timezone)
    return other.public_from.astimezone(zone).date() == date_only.local_date


def _event_fields(event: _Event) -> dict[str, Any]:
    return {
        "version_id": event.version_id,
        "release_id": event.release_id,
        "action": event.action,
        "value": event.value,
        "unit": event.unit,
        "quote": event.quote,
        "published_at": event.published_at,
        "published_precision": "date" if event.date_only else "instant",
        "published_timezone": event.published_timezone,
        "published_text": event.published_text,
        "published_local_date": event.local_date.isoformat(),
        "published_utc": None if event.date_only else _utc_text(event.public_from),
        "available_from_utc": _utc_text(event.public_from),
        "observed_at": event.observed_text,
        "source_url": event.source_url,
        "document_sha256": event.document_sha256,
    }


def _history_item(event: _Event, edition: int, supersedes: str | None,
                  ambiguous: bool) -> dict[str, Any]:
    item = _event_fields(event)
    item.update({"edition": edition, "supersedes": supersedes, "order_ambiguous": ambiguous})
    return item


def _response_reasons(basis: str, period_public: list[_Event]) -> str:
    if basis == "local" and period_public:
        return "not_locally_observed_by_as_of"
    return "no_public_evidence_by_as_of"


def _base_result(status: str, basis: Any, cutoff: datetime, period: str, measure: str,
                 unit: str | None) -> dict[str, Any]:
    return {
        "profile": "published_release_v1",
        "status": status,
        "basis": basis,
        "as_of": _utc_text(cutoff),
        "period": period,
        "measure": measure,
        "unit": unit,
        "history": [],
        "sources": [],
        "network_requests": 0,
        "notifications_sent": 0,
        "applied": False,
    }


def _replay(observations: Any, *, as_of: Any, basis: Any, period: Any, measure: Any,
            unit: Any, expected_publications: Any) -> dict[str, Any]:
    if basis not in _BASES:
        raise ReleaseHistoryError("invalid_basis")
    if not isinstance(period, str) or not period.strip():
        raise ReleaseHistoryError("invalid_period")
    if not isinstance(measure, str) or not measure.strip():
        raise ReleaseHistoryError("invalid_measure")
    if unit is not None and (not isinstance(unit, str) or not unit.strip()):
        raise ReleaseHistoryError("invalid_unit")
    cutoff = _utc_instant(as_of, "invalid_as_of")
    expected: list[datetime] = []
    if expected_publications is not None:
        if not isinstance(expected_publications, (list, tuple)):
            raise ReleaseHistoryError("invalid_expected_publications")
        expected = [_utc_instant(item, "invalid_expected_publications")
                    for item in expected_publications]
    period = period.strip()
    measure = measure.strip()
    requested_unit = unit.strip() if isinstance(unit, str) else None
    events = _parse_events(observations)
    editions: dict[str, int] = {}
    tracks: dict[tuple[str, str, str], list[_Event]] = {}
    for event in events:
        tracks.setdefault((event.period, event.measure, event.unit), []).append(event)
    for group in tracks.values():
        for index, event in enumerate(sorted(group, key=_order_key), 1):
            editions[event.version_id] = index
    public_period = [event for event in events
                     if event.period == period and event.public_from <= cutoff]
    if basis == "local":
        eligible = [event for event in public_period
                    if event.observed_at is not None and event.observed_at <= cutoff]
    else:
        eligible = public_period
    base = _base_result("unavailable", basis, cutoff, period, measure, requested_unit)
    if not eligible:
        base["reason"] = _response_reasons(basis, public_period)
        return base
    by_measure = [event for event in eligible if event.measure == measure]
    if not by_measure:
        base["reason"] = "measure_not_evidenced"
        base["available_measures"] = sorted({event.measure for event in eligible})
        return base
    units = sorted({event.unit for event in by_measure})
    if requested_unit is None:
        if len(units) > 1:
            base.update({"status": "unit_required", "available_units": units,
                         "reason": "unit_required"})
            return base
        requested_unit = units[0]
        base["unit"] = requested_unit
    if requested_unit not in units:
        base["reason"] = "unit_not_evidenced"
        base["available_units"] = units
        return base
    track_events = [event for event in by_measure if event.unit == requested_unit]
    track_events.sort(key=_order_key)
    base["unit"] = requested_unit
    if expected_publications is not None:
        expected_by_as_of = sum(1 for stamp in expected if stamp <= cutoff)
        if len(track_events) < expected_by_as_of:
            base["evidence_gap"] = {
                "expected_publications_by_as_of": expected_by_as_of,
                "observed_publications": len(track_events),
            }
    ambiguous: set[str] = set()
    for event in track_events:
        if not event.date_only:
            continue
        if any(other.version_id != event.version_id and _same_local_day(event, other)
               for other in track_events):
            ambiguous.add(event.version_id)
            ambiguous.update(other.version_id for other in track_events
                             if _same_local_day(event, other))
    latest_moment = max(event.public_from for event in track_events)
    latest = {event.version_id: event for event in track_events
              if event.public_from == latest_moment}
    for event in [item for item in latest.values() if item.date_only]:
        for other in track_events:
            if _same_local_day(event, other):
                latest[other.version_id] = other
    history: list[dict[str, Any]] = []
    previous: _Event | None = None
    for event in track_events:
        supersedes = None
        if (previous is not None and event.public_from > previous.public_from
                and event.version_id not in ambiguous and previous.version_id not in ambiguous):
            supersedes = previous.version_id
        history.append(_history_item(event, editions[event.version_id], supersedes,
                                     event.version_id in ambiguous))
        previous = event
    base["history"] = history
    seen_sources: set[str] = set()
    for event in track_events:
        if event.version_id in seen_sources:
            continue
        seen_sources.add(event.version_id)
        base["sources"].append({
            "release_id": event.release_id,
            "source_url": event.source_url,
            "document_sha256": event.document_sha256,
            "published_at": event.published_at,
            "published_timezone": event.published_timezone,
            "published_text": event.published_text,
            "published_utc": None if event.date_only else _utc_text(event.public_from),
            "available_from_utc": _utc_text(event.public_from),
            "observed_at": event.observed_text,
        })
    signatures = {_signature(event) for event in latest.values()}
    if len(signatures) > 1:
        base["status"] = "conflict"
        base["reason"] = "unresolved_public_versions"
        base["candidates"] = [_event_fields(event) for event in
                              sorted(latest.values(), key=_order_key)]
        return base
    chosen = sorted(latest.values(), key=_order_key)[-1]
    base.update(_event_fields(chosen))
    base["edition"] = editions[chosen.version_id]
    if chosen.action == "withdraw":
        base["status"] = "withdrawn"
    else:
        base["status"] = "resolved"
    return base


def replay_release_history(
    observations: Any, *, as_of: Any, basis: Any = "public", period: Any,
    measure: Any = "monthly_change", unit: Any = None,
    expected_publications: Any = None,
) -> dict[str, Any]:
    """Reconstruct a fact-period view from archived release observations.

    Each observation has release_id, period, measure, unit, action ("release"
    or "withdraw"), value, quote, source_url, published_at, optional
    published_timezone (required for date-only or naive times), optional
    published_text, document_sha256 and observed_at. `basis="public"` keeps
    items known to be public by `as_of`; `basis="local"` additionally requires
    the local observed_at to be no later than `as_of`. Held-out future values
    are never returned.
    """
    try:
        return _replay(observations, as_of=as_of, basis=basis, period=period,
                       measure=measure, unit=unit, expected_publications=expected_publications)
    except ReleaseHistoryError as exc:
        return {
            "profile": "published_release_v1",
            "status": "needs_review",
            "reason": str(exc),
            "history": [],
            "sources": [],
            "network_requests": 0,
            "notifications_sent": 0,
            "applied": False,
        }
    except (TypeError, ValueError, OverflowError):
        return {
            "profile": "published_release_v1",
            "status": "needs_review",
            "reason": "invalid_observation",
            "history": [],
            "sources": [],
            "network_requests": 0,
            "notifications_sent": 0,
            "applied": False,
        }


__all__ = ["ReleaseHistoryError", "replay_release_history"]
