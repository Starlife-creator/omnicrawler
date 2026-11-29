"""Explainable bounded execution tuning that cannot expand authorization scope."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class RuntimeSignals:
    latency_seconds: float
    error_rate: float
    rate_limited: bool
    dom_stability: float
    text_layer_quality: float
    free_disk_bytes: int


@dataclass(frozen=True, slots=True)
class Adjustment:
    parameter: str
    before: Any
    after: Any
    reason: str
    lower_bound: Any
    upper_bound: Any


#: ``tuning.adaptive_*`` 的默认值（与 ``config_defaults`` 一致）。
#:
#: ★ 2026-11-29：这两个键此前**零读取点** —— ``adaptive_window: 30`` 与
#: ``adaptive_audit_limit: 200`` 在 ``config_defaults`` 里声明（校验器还管着
#: 「不能小于 1」），而 ``AdaptiveController`` 里写死的是 ``[-500:]``，
#: ``AutoPilot`` 里写死的是 ``SignalHistory(window_size=30)``。改配置毫无效果。
ADAPTIVE_AUDIT_LIMIT_DEFAULT = 200
ADAPTIVE_WINDOW_DEFAULT = 30


class AdaptiveController:
    def __init__(
        self, *, enabled: bool = True, minimum_concurrency: int = 1,
        maximum_concurrency: int = 8, minimum_free_disk: int = 536_870_912,
        audit_limit: int = ADAPTIVE_AUDIT_LIMIT_DEFAULT,
    ) -> None:
        self.enabled = enabled
        self.minimum_concurrency = minimum_concurrency
        self.maximum_concurrency = maximum_concurrency
        self.minimum_free_disk = minimum_free_disk
        self._audit_limit = max(1, int(audit_limit))
        self.audit: list[Adjustment] = []

    def propose(self, current: dict[str, Any], signals: RuntimeSignals) -> tuple[Adjustment, ...]:
        if not self.enabled:
            return ()
        result: list[Adjustment] = []
        concurrency = max(self.minimum_concurrency, min(self.maximum_concurrency, int(current.get("concurrency", 2))))
        if signals.rate_limited or signals.error_rate > 0.2:
            result.append(Adjustment("concurrency", concurrency, max(self.minimum_concurrency, concurrency - 1), "限流或错误率升高", self.minimum_concurrency, self.maximum_concurrency))
        elif signals.latency_seconds <= float(current.get("healthy_latency_seconds", 0.8)) * 1.25 and signals.error_rate < 0.02:
            result.append(Adjustment("concurrency", concurrency, min(self.maximum_concurrency, concurrency + 1), "响应稳定且符合健康延迟基线", self.minimum_concurrency, self.maximum_concurrency))
        wait = float(current.get("wait_seconds", 1))
        if signals.dom_stability > 0.95:
            result.append(Adjustment("wait_seconds", wait, max(0.2, wait * 0.75), "DOM连续样本稳定", 0.2, 30.0))
        elif signals.dom_stability < 0.5:
            result.append(Adjustment("wait_seconds", wait, min(30.0, wait * 1.5), "动态页面尚未稳定", 0.2, 30.0))
        ocr = bool(current.get("ocr", True))
        if ocr and signals.text_layer_quality >= 0.95:
            result.append(Adjustment("ocr", True, False, "PDF文本层质量充分", False, True))
        if signals.free_disk_bytes < self.minimum_free_disk:
            result.append(Adjustment("run_state", "running", "pause", "磁盘低于安全阈值；不会自动删除证据", "pause", "running"))
        # S2.5.27：audit 有界，不无限增长（上限由 ``tuning.adaptive_audit_limit`` 决定）
        self.audit = (self.audit + result)[-self._audit_limit:]
        return tuple(result)

    def audit_mapping(self) -> list[dict[str, Any]]:
        return [asdict(item) for item in self.audit]


def attachment_duplicate(url: str, headers: dict[str, str], sha256: str, known: set[tuple[str, str, str]]) -> bool:
    identity = (url, headers.get("etag", headers.get("last-modified", "")), sha256)
    return identity in known

