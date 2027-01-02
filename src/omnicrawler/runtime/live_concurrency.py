"""Bounded admission control using real responses and local resource pressure."""

from __future__ import annotations

import time
from collections import deque
from dataclasses import asdict
from typing import Any

from .adaptive_execution import (
    ADAPTIVE_AUDIT_LIMIT_DEFAULT,
    AdaptiveController,
    RuntimeSignals,
)
from .user_priority import PriorityDecision, PrioritySignals, UserPriorityPolicy

#: ``tuning.live_*`` 的默认值（与 ``config_defaults`` 一致）。
#:
#: ★ 2026-11-29：这三个键此前**零读取点** —— ``live_history_window: 16``、
#: ``live_audit_limit: 200``、``live_domain_capacity: 1000`` 在
#: ``config_defaults`` 里声明并在 ``validate_config` 里做区间校验
#: （"不能小于1"），但这里的 ``deque(maxlen=16)`` / ``[-200:]`` / ``>= 1000``
#: 全是硬编码。改配置不会有任何效果。
#:
#: 接线方式：``DomainAdmission`` 构造时把配置值传进来，缺省用这里的常量 ——
#: 这样纯逻辑单测仍可无参构造（既有 20 余条用例不用改）。
LIVE_HISTORY_WINDOW_DEFAULT = 16
LIVE_AUDIT_LIMIT_DEFAULT = 200
LIVE_DOMAIN_CAPACITY_DEFAULT = 1000
MACHINE_SAMPLE_SECONDS = 1.0
_MACHINE_SAMPLE_MAX_AGE = 3 * MACHINE_SAMPLE_SECONDS
OUTCOME_PLATEAU_COOLDOWN_SECONDS = 30.0


class LiveConcurrency:
    def __init__(
        self,
        maximum: int,
        *,
        enabled: bool = True,
        initial: int | None = None,
        outcome_aware: bool = False,
        history_window: int = LIVE_HISTORY_WINDOW_DEFAULT,
        audit_limit: int = LIVE_AUDIT_LIMIT_DEFAULT,
        adaptive_audit_limit: int = ADAPTIVE_AUDIT_LIMIT_DEFAULT,
    ) -> None:
        self.maximum = max(1, maximum)
        self.current = (self.maximum if initial is None
                        else max(1, min(self.maximum, int(initial))))
        self._upward_cap = self.maximum
        self.enabled = enabled
        self._audit_limit = max(1, int(audit_limit))
        self._controller = AdaptiveController(
            maximum_concurrency=self.maximum, minimum_free_disk=0, audit_limit=adaptive_audit_limit
        )
        self._samples: deque[tuple[float, bool, bool, float]] = deque(maxlen=max(1, int(history_window)))
        self._healthy = 0
        self._healthy_latency: float | None = None
        self.audit: list[dict[str, Any]] = []
        self._outcome_aware = outcome_aware
        self._outcomes: dict[str, deque[tuple[int, float, float, int]]] = {}
        self._plateau_until: dict[int, float] = {}

    def observe_outcome(self, accepted_records: int, elapsed_seconds: float, *,
                        task_kind: str = "default", sampled_at: float | None = None) -> None:
        """Record accepted new results per task bucket for effective-output gating."""
        if not self.enabled or type(accepted_records) is not int or accepted_records < 0:
            return
        if not isinstance(elapsed_seconds, (int, float)) or elapsed_seconds <= 0:
            return
        now = time.monotonic() if sampled_at is None else float(sampled_at)
        bucket = self._outcomes.setdefault(str(task_kind or "default"), deque(maxlen=32))
        bucket.append((accepted_records, float(elapsed_seconds), now, self.current))
        self._prune_outcomes(bucket, now)

    @staticmethod
    def _prune_outcomes(bucket: deque[tuple[int, float, float, int]], now: float) -> None:
        while bucket and now - bucket[0][2] > 120.0:
            bucket.popleft()

    def outcome_summary(self, *, now: float | None = None) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        current = time.monotonic() if now is None else float(now)
        for kind, bucket in self._outcomes.items():
            fresh = [item for item in bucket if current - item[2] <= 120.0]
            records = sum(item[0] for item in fresh)
            seconds = sum(item[1] for item in fresh)
            span = max(0.0, fresh[-1][2] - fresh[0][2]) if len(fresh) >= 2 else 0.0
            result[kind] = {"samples": len(fresh), "expired": len(bucket) - len(fresh),
                            "records": records, "seconds": round(seconds, 6),
                            "window_seconds": round(span, 6),
                            "records_per_second": round(records / span, 6) if span > 0 else None}
        return result

    @staticmethod
    def _outcome_tier_rates(fresh: list[tuple[int, float, float, int]]) -> dict[int, float]:
        grouped: dict[int, list[tuple[int, float, float, int]]] = {}
        for item in fresh:
            grouped.setdefault(item[3], []).append(item)
        rates: dict[int, float] = {}
        for tier, items in grouped.items():
            # The first concurrency-wide completion wave reflects requests
            # admitted before this tier. Excluding that warm-up from the
            # numerator while timing from the first completion prevents the
            # startup burst from inflating a lower tier and inventing a
            # plateau at the next tier.
            if len(items) < tier + 2:
                continue
            span = items[-1][2] - items[0][2]
            steady = items[tier:]
            if span > 0 and steady:
                rates[tier] = sum(item[0] for item in steady) / span
        return rates

    @property
    def outcome_aware(self) -> bool:
        return self._outcome_aware

    @property
    def outcome_ready(self) -> bool:
        return self._outcome_allows_increase()

    def _outcome_allows_increase(self, *, now: float | None = None) -> bool:
        if not self._outcome_aware:
            return True
        current = time.monotonic() if now is None else float(now)
        target = min(self.maximum, self.current + 1)
        blocked_until = self._plateau_until.get(target)
        if blocked_until is not None:
            if current < blocked_until:
                return False
            self._plateau_until.pop(target, None)
        if self.current <= 2:
            total_samples = 0
            total_records = 0
            for bucket in self._outcomes.values():
                fresh = [item for item in bucket if current - item[2] <= 120.0]
                total_samples += len(fresh)
                total_records += sum(item[0] for item in fresh)
            return total_samples >= max(3, self.current + 2) and total_records > 0
        for bucket in self._outcomes.values():
            fresh = [item for item in bucket if current - item[2] <= 120.0]
            rates = self._outcome_tier_rates(fresh)
            current_rate = rates.get(self.current)
            if current_rate is None:
                continue
            lower_rates = [rate for tier, rate in rates.items() if tier < self.current]
            if not lower_rates:
                continue
            if current_rate >= max(lower_rates) * 1.05 and current_rate > 0:
                return True
        return False

    def _outcome_plateau(self, *, now: float | None = None) -> bool:
        if not self._outcome_aware:
            return False
        current = time.monotonic() if now is None else float(now)
        for bucket in self._outcomes.values():
            fresh = [item for item in bucket if current - item[2] <= 120.0]
            current_items = [item for item in fresh if item[3] == self.current]
            rates = self._outcome_tier_rates(fresh)
            current_rate = rates.get(self.current)
            if current_rate is None or len(current_items) < 6:
                continue
            lower_rates = [rate for tier, rate in rates.items() if tier < self.current]
            if not lower_rates:
                continue
            prior = max(lower_rates)
            if prior > 0 and current_rate <= prior * 1.02:
                blocked_tier = self.current if self.current > 2 else self.current + 1
                self._plateau_until[blocked_tier] = current + OUTCOME_PLATEAU_COOLDOWN_SECONDS
                return True
        return False

    def reset_healthy_streak(self) -> None:
        """Responses from a previous recovery window do not count toward a new step."""
        self._healthy = 0

    def step_down(self, reason: str) -> int:
        """Apply one explainable, audited concurrency reduction."""
        if not self.enabled or self.current <= 1:
            return self.current
        before = self.current
        after = max(1, before - 1)
        self.current = after
        item = {"parameter": "concurrency", "before": before, "after": after,
                "reason": reason, "lower_bound": 1, "upper_bound": self.maximum}
        self.audit = (self.audit + [item])[-self._audit_limit:]
        return self.current

    def step_up(self, reason: str) -> int:
        """Apply one audited recovery step without bypassing priority/outcome gates."""
        if not self.enabled or self.current >= self.maximum:
            return self.current
        before = self.current
        after = min(self.maximum, self._upward_cap, before + 1)
        if after <= before:
            return self.current
        self.current = after
        item = {"parameter": "concurrency", "before": before, "after": after,
                "reason": reason, "lower_bound": 1, "upper_bound": self.maximum}
        self.audit = (self.audit + [item])[-self._audit_limit:]
        return self.current

    def observe(self, latency: float, *, failed: bool = False, rate_limited: bool = False,
                resource_pressure: bool = False) -> int:
        if not self.enabled:
            return self.current
        now = time.monotonic()
        if self._samples and now - self._samples[-1][3] > 120:
            self._healthy = 0
            self._healthy_latency = None
        while self._samples and now - self._samples[0][3] > 120:
            self._samples.popleft()
        if not resource_pressure:
            self._samples.append((max(0.0, latency), failed, rate_limited, now))
        if not (failed or rate_limited or resource_pressure):
            self._healthy_latency = (max(0.0, latency) if self._healthy_latency is None
                                     else self._healthy_latency * 0.8 + max(0.0, latency) * 0.2)
        self._healthy = 0 if failed or rate_limited or resource_pressure else self._healthy + 1
        threshold = 4 if self._outcome_aware else 8
        if not (failed or rate_limited or resource_pressure or self._healthy >= threshold):
            return self.current
        signals = RuntimeSignals(
            latency_seconds=sum(item[0] for item in self._samples) / max(1, len(self._samples)),
            error_rate=sum(item[1] for item in self._samples) / max(1, len(self._samples)),
            rate_limited=rate_limited or resource_pressure, dom_stability=0.5,
            text_layer_quality=0.5, free_disk_bytes=0,
        )
        for adjustment in self._controller.propose({"concurrency": self.current, "ocr": False,
                                                  "healthy_latency_seconds": self._healthy_latency or 0.8}, signals):
            if adjustment.parameter == "concurrency" and adjustment.before != adjustment.after:
                if adjustment.after > adjustment.before:
                    target = min(int(adjustment.after), self._upward_cap)
                    if target <= self.current:
                        continue
                    if self._outcome_plateau():
                        if self.current > 2:
                            self.step_down("有效产出进入平台期，回退较省资源档")
                        self._healthy = 0
                        return self.current
                    if not self._outcome_allows_increase():
                        continue
                else:
                    target = int(adjustment.after)
                self.current = target
                item = asdict(adjustment)
                item["after"] = target
                if resource_pressure:
                    item["reason"] = "本机 CPU 或内存压力，降低新请求认领量"
                self.audit = (self.audit + [item])[-self._audit_limit:]
        self._healthy = 0
        return self.current


class DomainAdmission:
    """Separate host feedback from global machine pressure and scheduling slots."""

    def __init__(
        self,
        maximum: int,
        *,
        enabled: bool = True,
        initial: int | None = None,
        outcome_aware: bool = False,
        user_priority: UserPriorityPolicy | None = None,
        per_domain: int = 0,
        history_window: int = LIVE_HISTORY_WINDOW_DEFAULT,
        audit_limit: int = LIVE_AUDIT_LIMIT_DEFAULT,
        domain_capacity: int = LIVE_DOMAIN_CAPACITY_DEFAULT,
        adaptive_audit_limit: int = ADAPTIVE_AUDIT_LIMIT_DEFAULT,
    ) -> None:
        self._adaptive_audit_limit = max(1, int(adaptive_audit_limit))
        self._history_window = max(1, int(history_window))
        self._audit_limit = max(1, int(audit_limit))
        self._domain_capacity = max(1, int(domain_capacity))
        self.global_control = LiveConcurrency(
            maximum,
            enabled=enabled,
            initial=initial,
            outcome_aware=outcome_aware,
            history_window=self._history_window,
            audit_limit=self._audit_limit,
            adaptive_audit_limit=self._adaptive_audit_limit,
        )
        self.per_domain = max(1, min(maximum, per_domain or maximum))
        self._domains: dict[str, LiveConcurrency] = {}
        self._machine_hold = False
        self._machine_samples = 0
        self._machine_unknown = 0
        self._machine_latest = "unmeasured" if enabled else "disabled"
        self._last_clear: float | None = None
        self._clear_streak = 0
        self._user_priority = user_priority
        self._last_priority: PriorityDecision | None = None

    @property
    def machine_pressure(self) -> dict[str, Any]:
        return {
            "latest": self._machine_latest, "samples": self._machine_samples, "hold": self._machine_hold,
            "unknown_samples": self._machine_unknown, "healthy_samples_since_step": self._clear_streak,
        }

    def _reset_clearance(self) -> None:
        self._last_clear = None
        self._clear_streak = 0
        self.global_control.reset_healthy_streak()

    def observe_machine_pressure(self, pressure: bool | None, *, sampled_at: float | None = None) -> int:
        """Only explicit machine samples can release a pressure reduction.

        Missing telemetry leaves an unpressured run alone, but cannot release
        an existing hold. Require distinct healthy periods for each upward step.
        """
        if not self.enabled:
            return self.current
        self._machine_samples += 1
        if pressure is None:
            self._machine_latest = "unknown"
            self._machine_unknown += 1
            # Missing telemetry is not an idle machine. Fall back to a
            # conservative ceiling (never above the static profile) instead
            # of silently keeping an exploratory high-concurrency tier.
            conservative = min(2, self.maximum)
            if self.current > conservative:
                self._reset_clearance()
                while self.current > conservative:
                    self.global_control.step_down("机器遥测不可用，回退保守档")
                self._machine_hold = True
            elif self._machine_hold:
                self._reset_clearance()
            return self.current
        if pressure:
            self._machine_latest = "pressure"
            self._reset_clearance()
            self.global_control.observe(0, resource_pressure=True)
            self._machine_hold = self.current < self.maximum
            return self.current
        self._machine_latest = "normal"
        if self._machine_hold:
            now = time.monotonic() if sampled_at is None else sampled_at
            if self._last_clear is not None:
                gap = now - self._last_clear
                if gap < 0 or gap > _MACHINE_SAMPLE_MAX_AGE:
                    self._reset_clearance()
                elif gap < MACHINE_SAMPLE_SECONDS:
                    return self.current
            self._last_clear = now
            self._clear_streak = min(2, self._clear_streak + 1)
        return self.current

    def observe_user_priority(self, signals: PrioritySignals) -> PriorityDecision | None:
        if self._user_priority is None:
            return None
        decision = self._user_priority.observe(signals)
        self._last_priority = decision
        cap = max(1, min(self.maximum, int(decision.limit)))
        self.set_upward_cap(cap)
        while self.current > cap:
            self.global_control.step_down(decision.reason)
        if (decision.mode == "auto" and decision.limit > self.current
                and not self._machine_hold and self.global_control._outcome_allows_increase()):
            self.global_control.step_up(decision.reason)
        return decision

    @property
    def user_priority(self) -> dict[str, Any] | None:
        return self._last_priority.to_dict() if self._last_priority is not None else None

    def set_upward_cap(self, cap: int | None) -> None:
        """Bound upward steps until the next priority decision; downward safety is untouched."""
        self.global_control._upward_cap = (self.maximum if cap is None else
                                           max(1, min(self.maximum, int(cap))))

    @property
    def maximum(self) -> int:
        return self.global_control.maximum

    @property
    def current(self) -> int:
        return self.global_control.current

    @property
    def enabled(self) -> bool:
        return self.global_control.enabled

    def domain_limit(self, scope: str) -> int:
        control = self._domains.get(scope)
        return control.current if control else self.per_domain

    def observe(self, latency: float, *, domain: str = "", failed: bool = False, rate_limited: bool = False,
                resource_pressure: bool = False) -> int:
        if resource_pressure:
            return self.observe_machine_pressure(True)
        if not domain:
            return self.current
        if domain not in self._domains and len(self._domains) >= self._domain_capacity:
            self._domains.pop(next(iter(self._domains)))
        control = self._domains.setdefault(
            domain,
            LiveConcurrency(
                self.per_domain,
                enabled=self.enabled,
                history_window=self._history_window,
                audit_limit=self._audit_limit,
                adaptive_audit_limit=self._adaptive_audit_limit,
            ),
        )
        control.observe(latency, failed=failed, rate_limited=rate_limited)
        if not failed and not rate_limited:
            if self._machine_hold:
                if self._last_clear is None or self._clear_streak < 2:
                    return self.current
                if time.monotonic() - self._last_clear > _MACHINE_SAMPLE_MAX_AGE:
                    self._reset_clearance()
                    return self.current
            before = self.current
            self.global_control.observe(latency)
            if self._machine_hold and self.current > before:
                self._machine_hold = self.current < self.maximum
                self._reset_clearance()
        return self.current

    def observe_outcome(self, accepted_records: int, elapsed_seconds: float, *,
                        task_kind: str = "default", sampled_at: float | None = None) -> None:
        """Report validated new delivery records for effective-output gating."""
        self.global_control.observe_outcome(accepted_records, elapsed_seconds, task_kind=task_kind,
                                            sampled_at=sampled_at)

    def outcome_summary(self) -> dict[str, dict[str, Any]]:
        return self.global_control.outcome_summary()

    @property
    def outcome_aware(self) -> bool:
        return self.global_control.outcome_aware

    @property
    def outcome_ready(self) -> bool:
        return self.global_control.outcome_ready

    @property
    def audit(self) -> list[dict[str, Any]]:
        entries = [{**item, "scope": "machine"} for item in self.global_control.audit]
        for scope, control in self._domains.items():
            entries.extend({**item, "scope": scope} for item in control.audit)
        return entries[-self._audit_limit:]


def admission_from_tuning(config: Any, maximum: int) -> DomainAdmission:
    """按配置构造 :class:`DomainAdmission`（``tuning.live_*`` 的唯一读取点）。

    ★ 为什么把它抽成函数：2026-11-29 接线这三个键时，我的第一版守卫只测
    ``DomainAdmission` 能接受参数 —— 把 pipeline 里**读取配置的那几行**删掉，
    测试仍然全绿（反向断言当场拆穿，这是本会话第 5 次假守卫）。

    真正的判据必须是「配置 → 构造」这一步。抽成函数后可以直接喂一个
    ``AppConfig` 断言结果，而不用真跑一次 pipeline。
    """
    tuning = config.section("tuning") if config is not None else {}
    resources = config.section("resources") if config is not None else {}
    crawl = config.section("crawl") if config is not None else {}
    adaptive_enabled = bool(resources.get("adaptive_concurrency", True))
    return DomainAdmission(
        maximum,
        enabled=adaptive_enabled,
        initial=min(2, maximum) if adaptive_enabled else maximum,
        outcome_aware=True,
        user_priority=UserPriorityPolicy(maximum),
        per_domain=int(crawl.get("per_domain_concurrency", 0)),
        history_window=int(tuning.get("live_history_window", LIVE_HISTORY_WINDOW_DEFAULT)),
        audit_limit=int(tuning.get("live_audit_limit", LIVE_AUDIT_LIMIT_DEFAULT)),
        domain_capacity=int(tuning.get("live_domain_capacity", LIVE_DOMAIN_CAPACITY_DEFAULT)),
        # ★ 2026-11-29：``tuning.adaptive_audit_limit`` 此前**零读取点** ——
        #   ``AdaptiveController`` 里写死 ``[-500:]``，而配置声明的是 200。
        adaptive_audit_limit=int(tuning.get("adaptive_audit_limit", ADAPTIVE_AUDIT_LIMIT_DEFAULT)),
    )


def process_tree_rss(pid: int | None = None) -> tuple[int | None, bool]:
    """Return (observed RSS bytes, complete); an unreadable tree is not a zero."""
    try:
        import psutil
    except ImportError:
        return None, False
    try:
        owner = psutil.Process() if pid is None else psutil.Process(pid)
    except (OSError, psutil.Error, AttributeError, TypeError, ValueError):
        return None, False
    complete = True
    try:
        processes = [owner, *owner.children(recursive=True)]
    except psutil.NoSuchProcess:
        return None, False
    except (OSError, psutil.Error, AttributeError, TypeError, ValueError):
        processes = [owner]
        complete = False

    total: int | None = None
    seen: set[int] = set()
    for process in processes:
        process_id = getattr(process, "pid", None)
        if process_id is not None:
            if process_id in seen:
                continue
            seen.add(process_id)
        try:
            rss = getattr(process.memory_info(), "rss", None)
        except psutil.NoSuchProcess:
            if process is owner:
                return None, False
            continue  # A departed child is no longer resident.
        except (OSError, psutil.Error, AttributeError, TypeError, ValueError):
            complete = False
            continue
        if type(rss) is not int or rss < 0:
            complete = False
            continue
        total = (total or 0) + rss
    return total, complete and total is not None


def _percentage(value: Any) -> float | None:
    if type(value) in (int, float) and 0 <= value <= 100:
        return float(value)
    return None


def local_resource_pressure(maximum_memory_bytes: int = 0) -> bool | None:
    """Only complete normal samples count toward recovery; a known high load still protects."""
    try:
        import psutil
    except ImportError:
        return None
    try:
        memory = _percentage(getattr(psutil.virtual_memory(), "percent", None))
        if memory is not None and memory >= 90:
            return True
        cpu = _percentage(psutil.cpu_percent(interval=None))
        if cpu is not None and cpu >= 95:
            return True
    except (OSError, psutil.Error, AttributeError, TypeError, ValueError):
        return None
    if maximum_memory_bytes:
        total, complete = process_tree_rss()
        if total is not None and total >= maximum_memory_bytes * 0.85:
            return True  # Even this lower bound exceeds the configured pressure threshold.
        if not complete:
            return None
    return False if memory is not None and cpu is not None else None
