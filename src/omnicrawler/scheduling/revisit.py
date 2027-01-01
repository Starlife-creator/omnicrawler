"""Per-object revisit scheduling for monitors.

The ``ChangeDetector`` owns one logical monitor rule per source/entity/field group.
Fixed rules keep their historical interval behaviour.  Adaptive rules use this
module to derive the next worthwhile check from a verified success, a calendar or
event trigger, and a Gamma-Poisson estimate of the effective change rate.

Only a complete, verified body renews evidence.  304 without a matched baseline,
204/205/206 and failed attempts leave the evidence deadline in place and only set
a separate retry time for politeness; they never look like an unchanged page.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MAX_IMPORTANCE = 1_000_000.0
MAX_COST = 1_000_000.0


def _utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


def _iso(epoch: float | None) -> str | None:
    return None if epoch is None else datetime.fromtimestamp(epoch, UTC).isoformat()


def _parse_local_time(value: str) -> time:
    parts = value.split(":")
    if len(parts) != 2:
        raise ValueError("revisit calendar daily time must be HH:MM")
    hour, minute = int(parts[0]), int(parts[1])
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        raise ValueError("revisit calendar daily time must be HH:MM")
    return time(hour, minute)


def _local_datetime(day: Any, at: time, zone: ZoneInfo) -> datetime:
    candidate = datetime(day.year, day.month, day.day, at.hour, at.minute, tzinfo=zone)
    stamp = candidate.timestamp()
    round_trip = datetime.fromtimestamp(stamp, zone)
    # A nonexistent local time (spring-forward gap) is postponed to the next
    # existing minute, keeping the intended local wall-clock trigger.
    for _ in range(1500):
        if (round_trip.year, round_trip.month, round_trip.day, round_trip.hour, round_trip.minute) == (
            candidate.year, candidate.month, candidate.day, candidate.hour, candidate.minute,
        ):
            return candidate
        candidate += timedelta(minutes=1)
        stamp = candidate.timestamp()
        round_trip = datetime.fromtimestamp(stamp, zone)
    return candidate


@dataclass(slots=True)
class RevisitPolicy:
    """User-selectable policy; all intervals are seconds, rate hints are per day."""

    importance: float = 1.0
    cost: float = 1.0
    min_interval: int = 60
    max_interval: int = 86_400
    latest_interval: int = 0
    target_probability: float = 0.5
    rate_hint_per_day: float | None = None
    followup_interval: int = 0
    followup_window: int = 0
    timezone: str = "UTC"
    calendar: list[str] = field(default_factory=list)
    daily: list[str] = field(default_factory=list)
    weekdays: list[int] = field(default_factory=lambda: [0, 1, 2, 3, 4, 5, 6])
    holidays: list[str] = field(default_factory=list)

    @classmethod
    def from_mapping(cls, data: Any, check_interval: int) -> RevisitPolicy:
        if not isinstance(data, dict):
            raise ValueError("revisit 必须是字典")
        allowed = {
            "importance", "cost", "min_interval", "max_interval", "latest_interval",
            "target_probability", "rate_hint_per_day", "followup_interval", "followup_window",
            "timezone", "calendar", "daily", "weekdays", "holidays",
        }
        unknown = set(data) - allowed
        if unknown:
            raise ValueError(f"revisit 未知设置: {sorted(unknown)}")
        maximum = int(data.get("max_interval") or max(1, check_interval))
        policy = cls(
            importance=float(data.get("importance", 1.0)),
            cost=float(data.get("cost", 1.0)),
            min_interval=int(data.get("min_interval", min(60, maximum))),
            max_interval=maximum,
            latest_interval=int(data.get("latest_interval", 0) or maximum),
            target_probability=float(data.get("target_probability", 0.5)),
            rate_hint_per_day=(None if data.get("rate_hint_per_day") is None
                               else float(data["rate_hint_per_day"])),
            followup_interval=int(data.get("followup_interval", 0)),
            followup_window=int(data.get("followup_window", 0)),
            timezone=str(data.get("timezone", "UTC")),
            calendar=list(data.get("calendar", [])),
            daily=list(data.get("daily", [])),
            weekdays=[int(item) for item in data.get("weekdays", [0, 1, 2, 3, 4, 5, 6])],
            holidays=list(data.get("holidays", [])),
        )
        policy.validate()
        return policy

    def validate(self) -> None:
        if not (math.isfinite(self.importance) and 0 < self.importance <= MAX_IMPORTANCE):
            raise ValueError("revisit.importance 需要是 (0, 1000000] 的有限数")
        if not (math.isfinite(self.cost) and 0 < self.cost <= MAX_COST):
            raise ValueError("revisit.cost 需要是 (0, 1000000] 的有限数")
        if type(self.min_interval) is not int or self.min_interval < 0:
            raise ValueError("revisit.min_interval 需要是非负整数秒")
        if type(self.max_interval) is not int or self.max_interval < 1:
            raise ValueError("revisit.max_interval 需要是正整数秒")
        if self.min_interval > self.max_interval:
            raise ValueError("revisit.min_interval 不能大于 max_interval")
        if type(self.latest_interval) is not int or not 1 <= self.latest_interval <= 10 * 366 * 86400:
            raise ValueError("revisit.latest_interval 超出范围")
        if not math.isfinite(self.target_probability) or not 0 < self.target_probability < 1:
            raise ValueError("revisit.target_probability 需要在 (0,1) 之间")
        if self.rate_hint_per_day is not None and (
            not math.isfinite(self.rate_hint_per_day) or self.rate_hint_per_day < 0
        ):
            raise ValueError("revisit.rate_hint_per_day 需要是非负有限数")
        if type(self.followup_interval) is not int or self.followup_interval < 0:
            raise ValueError("revisit.followup_interval 需要是非负整数秒")
        if type(self.followup_window) is not int or self.followup_window < 0:
            raise ValueError("revisit.followup_window 需要是非负整数秒")
        if (self.followup_interval > 0) != (self.followup_window > 0):
            raise ValueError("revisit.followup_interval 与 followup_window 需同时启用")
        if self.followup_interval > self.max_interval or self.followup_window > self.max_interval * 12:
            raise ValueError("revisit 变更后复核窗口超出允许范围")
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"revisit.timezone 无效: {self.timezone}") from exc
        for item in self.calendar:
            self._parse_calendar(item)
        for item in self.daily:
            _parse_local_time(item)
        if any(type(day) is not int or not 0 <= day <= 6 for day in self.weekdays):
            raise ValueError("revisit.weekdays 只接受 0(周一) 到 6(周日)")
        for item in self.holidays:
            datetime.strptime(item, "%Y-%m-%d")

    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def _parse_calendar(self, value: str) -> float:
        zone = self.zone()
        moment = datetime.fromisoformat(value)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=zone)
        return _utc(moment).timestamp()

    def next_calendar_trigger(self, after: float) -> float | None:
        """Earliest absolute or recurring slot strictly after ``after``."""
        candidates = [self._parse_calendar(item) for item in self.calendar]
        upcoming = [stamp for stamp in candidates if stamp > after + 1e-6]
        if not self.daily:
            return min(upcoming) if upcoming else None
        zone = self.zone()
        local = datetime.fromtimestamp(after, zone)
        holiday_dates = {datetime.strptime(item, "%Y-%m-%d").date() for item in self.holidays}
        times = [_parse_local_time(item) for item in self.daily]
        # An explicit one-off slot may also be further out than one year.
        horizon_days = 367
        for offset in range(horizon_days + 1):
            day = (local + timedelta(days=offset)).date()
            if day.weekday() not in self.weekdays or day in holiday_dates:
                continue
            added_this_day = False
            for at in times:
                stamp = _local_datetime(day, at, zone).timestamp()
                if stamp > after + 1e-6:
                    upcoming.append(stamp)
                    added_this_day = True
            if added_this_day:
                break
        return min(upcoming) if upcoming else None

    def latest_at(self, last_success: float) -> float:
        return last_success + self.latest_interval

    def hazard_priority(self, state: RevisitState, now: float) -> float:
        age = max(0.0, now - (state.last_success if state.last_success is not None else now))
        lam = state.rate(now, self.max_interval, self.rate_hint_per_day)
        return self.importance * (1.0 - math.exp(-lam * age)) / self.cost

    def schedule(self, state: RevisitState, now: float) -> tuple[float | None, float | None, str]:
        """Return (next_due, latest_due, reason) after a verified success at ``now``."""
        if state.last_success is None:
            return now, now, "no_baseline"
        latest = self.latest_at(state.last_success)
        calendar_next = self.next_calendar_trigger(now)
        lam = state.rate(now, self.max_interval, self.rate_hint_per_day)
        # importance/cost scale the acceptable risk: a more important or
        # cheaper object becomes due earlier, so due-index order is the rank.
        risk = min(self.target_probability * self.cost / self.importance, 0.999999)
        if lam > 0:
            hazard_delta = -math.log1p(-risk) / lam
            hazard_at = now + hazard_delta
        else:
            hazard_at = latest
        has_evidence_of_change = state.changes > 0 or self.rate_hint_per_day is not None
        if calendar_next is not None and calendar_next <= latest:
            if has_evidence_of_change:
                due = min(hazard_at, calendar_next)
                reason = "calendar" if calendar_next <= hazard_at else "hazard"
            else:
                due = calendar_next
                reason = "calendar"
        elif has_evidence_of_change:
            due = min(hazard_at, latest)
            reason = "hazard"
        else:
            due = latest
            reason = "latest"
        if (self.followup_interval > 0 and state.last_change is not None
                and 0.0 <= now - state.last_change <= self.followup_window):
            followup = now + self.followup_interval
            if followup < due:
                due = followup
                reason = "followup"
        if self.min_interval > 0:
            due = max(due, now + self.min_interval)
        due = min(due, latest)
        return due, max(latest, due), reason


@dataclass(slots=True)
class RevisitState:
    rule_id: str = ""
    last_success: float | None = None
    evidence_version: str = ""
    etag: str = ""
    last_modified: str = ""
    next_due: float | None = None
    latest_due: float | None = None
    retry_after: float | None = None
    exposure_seconds: float = 0.0
    changes: int = 0
    rate_samples: int = 0
    last_change: float | None = None
    last_attempt: float | None = None
    last_outcome: str = ""
    unverified: int = 0
    schedule_reason: str = ""
    version: int = 0

    def rate(self, now: float, max_interval: int, hint: float | None) -> float:
        """Posterior Gamma-Poisson rate with a weak, unitless prior."""
        beta0 = float(max_interval)
        prior_mean = (hint / 86_400.0) if hint is not None else (0.5 / float(max_interval))
        alpha0 = max(1e-6, prior_mean * beta0) if prior_mean > 0 else 1e-6
        exposure = max(0.0, self.exposure_seconds)
        posterior = (self.changes + alpha0) / (exposure + beta0)
        # An explicit rate hint is a floor: observations may show an even
        # higher rate, but quiet checks must not dilute the known baseline risk
        # (for example an official announcement that is often corrected).
        return max(posterior, hint / 86_400.0) if hint is not None else posterior

    def confidence(self, max_interval: int) -> float:
        beta0 = float(max_interval)
        return min(1.0, max(0.0, self.exposure_seconds) / (max(0.0, self.exposure_seconds) + beta0))


    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id, "last_success": self.last_success,
            "evidence_version": self.evidence_version, "etag": self.etag,
            "last_modified": self.last_modified, "next_due": self.next_due,
            "latest_due": self.latest_due, "retry_after": self.retry_after,
            "exposure_seconds": self.exposure_seconds, "changes": self.changes,
            "rate_samples": self.rate_samples, "last_change": self.last_change,
            "last_attempt": self.last_attempt,
            "last_outcome": self.last_outcome, "unverified": self.unverified,
            "schedule_reason": self.schedule_reason, "version": self.version,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RevisitState:
        def number(name: str) -> float | None:
            value = data.get(name)
            return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None

        def integer(name: str) -> int:
            value = data.get(name)
            return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0

        return cls(
            rule_id=str(data.get("rule_id") or ""),
            last_success=number("last_success"),
            evidence_version=str(data.get("evidence_version") or ""),
            etag=str(data.get("etag") or ""), last_modified=str(data.get("last_modified") or ""),
            next_due=number("next_due"),
            latest_due=number("latest_due"),
            retry_after=number("retry_after"),
            exposure_seconds=number("exposure_seconds") or 0.0,
            changes=integer("changes"),
            rate_samples=integer("rate_samples"),
            last_change=number("last_change"),
            last_attempt=number("last_attempt"),
            last_outcome=str(data.get("last_outcome") or ""),
            unverified=integer("unverified"),
            schedule_reason=str(data.get("schedule_reason") or ""),
            version=integer("version"),
        )

    def public(self, now: float, policy: RevisitPolicy) -> dict[str, Any]:
        return {
            "last_success": _iso(self.last_success),
            "age_seconds": None if self.last_success is None else max(0.0, now - self.last_success),
            "evidence_version": self.evidence_version,
            "conditional": bool(self.etag or self.last_modified),
            "next_due": _iso(self.next_due), "latest_due": _iso(self.latest_due),
            "retry_after": _iso(self.retry_after), "last_attempt": _iso(self.last_attempt),
            "last_outcome": self.last_outcome, "unverified": self.unverified,
            "change_rate_per_day": None if self.last_success is None
            else self.rate(now, policy.max_interval, policy.rate_hint_per_day) * 86_400.0,
            "rate_samples": self.rate_samples,
            "confidence": self.confidence(policy.max_interval),
            "schedule_reason": self.schedule_reason,
            "overdue": self.latest_due is not None and self.latest_due <= now,
            "priority": policy.hazard_priority(self, now),
        }


def observe_success(
    policy: RevisitPolicy, state: RevisitState, now: float, evidence_version: str, *, changed: bool,
) -> None:
    """Record one complete verified observation and derive the next due time."""
    if state.last_success is not None and now >= state.last_success:
        state.exposure_seconds += now - state.last_success
        state.rate_samples += 1
        if changed:
            state.changes += 1
            state.last_change = now
    state.last_success = now
    state.evidence_version = evidence_version
    state.last_attempt = now
    state.last_outcome = "changed" if changed else "unchanged"
    state.unverified = 0
    state.retry_after = None
    due, latest, reason = policy.schedule(state, now)
    state.next_due, state.latest_due, state.schedule_reason = due, latest, reason
    state.version += 1


def observe_unverified(
    policy: RevisitPolicy, state: RevisitState, now: float, outcome: str,
) -> None:
    """Keep evidence and its deadline; defer only the next physical attempt."""
    state.last_attempt = now
    state.last_outcome = outcome
    state.unverified += 1
    backoff = policy.min_interval or 1
    backoff = max(1, min(policy.max_interval, backoff * (2 ** min(state.unverified - 1, 12))))
    state.retry_after = now + backoff
    state.version += 1


def plan_due(
    states: list[RevisitState], policies: dict[str, RevisitPolicy], urls: dict[str, str],
    now: float, budget: int,
) -> dict[str, Any]:
    """Select at most ``budget`` distinct URLs from the due index.

    ``states`` must already be in due order (the SQLite query uses the next_due
    index).  All due rules sharing a selected URL ride the same physical fetch,
    unless another URL needs the budget.  Overdue rules are never dropped from
    the report even when the budget cannot serve them this cycle.
    """
    due = [
        state for state in states
        if state.rule_id in policies and state.next_due is not None and state.next_due <= now
        and (state.retry_after is None or state.retry_after <= now)
    ]
    overdue = [state.rule_id for state in states if state.latest_due is not None and state.latest_due <= now]
    selected: list[str] = []
    selected_urls: set[str] = set()
    deferred: list[str] = []
    for state in due:
        url = urls.get(state.rule_id, state.rule_id)
        if url in selected_urls:
            selected.append(state.rule_id)
        elif len(selected_urls) < budget:
            selected.append(state.rule_id)
            selected_urls.add(url)
        else:
            deferred.append(state.rule_id)
    blocked = [state.rule_id for state in states if state.rule_id in policies
               and (state.retry_after is None or state.retry_after <= now)
               and state.next_due is not None and state.next_due <= now
               and state.rule_id not in selected and state.rule_id not in deferred]
    return {
        "selected": selected, "deferred": deferred, "overdue": overdue,
        "retry_later": blocked, "physical_fetches": len(selected_urls),
        "due_objects": len(due), "budget": budget,
        "feasible": not deferred,
    }
