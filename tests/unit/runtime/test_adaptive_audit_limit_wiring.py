"""``tuning.adaptive_audit_limit`` 必须真的限制 AdaptiveController 的审计条数。

## 接线前的状态

``config_defaults`` 声明 ``adaptive_audit_limit: 200``（``validate_config`` 还管着
「不能小于 1」），而 ``AdaptiveController.propose`` 里写死的是 ``[-500:]`` ——
**改配置不会有任何效果**，而且实际生效的 500 与声明的 200 差了 2.5 倍。

## 判据

不是「构造函数能接受参数」，而是**配置 → 构造 → 行为**整条链：

1. ``AdaptiveController(audit_limit=3)`` 触发 5 次调整后 ``len(audit) == 3``；
2. ``admission_from_tuning`` 把配置里的值传下去（喂一个 AppConfig 断言）；
3. 不配置时退回默认常量（既有行为不回归）。
"""

from __future__ import annotations

from pathlib import Path

from omnicrawler.runtime.adaptive_execution import (
    ADAPTIVE_AUDIT_LIMIT_DEFAULT,
    AdaptiveController,
    RuntimeSignals,
)
from omnicrawler.runtime.live_concurrency import admission_from_tuning


def _signals() -> RuntimeSignals:
    # rate_limited=True ⇒ 必产生一条 concurrency 调整
    return RuntimeSignals(
        latency_seconds=1.0,
        error_rate=0.5,
        rate_limited=True,
        dom_stability=0.5,
        text_layer_quality=0.5,
        free_disk_bytes=10**12,
    )


def test_default_matches_config_defaults() -> None:
    """常量必须与 config_defaults 同值 —— 否则「缺省不变」这句是假的。"""
    from omnicrawler.core.config import DEFAULTS

    assert ADAPTIVE_AUDIT_LIMIT_DEFAULT == DEFAULTS["tuning"]["adaptive_audit_limit"]


def test_audit_limit_is_honoured_by_behaviour() -> None:
    """★ 核心判据：审计条数真的按配置裁剪。"""
    controller = AdaptiveController(maximum_concurrency=8, audit_limit=3)
    for _ in range(10):
        controller.propose({"concurrency": 4}, _signals())
    assert len(controller.audit) == 3, f"审计未按配置裁剪: {len(controller.audit)}"


def test_config_value_reaches_the_controller() -> None:
    """配置 → 构造这一环（只测叶子函数时漏掉的正是这里）。"""
    from omnicrawler.core.config import AppConfig

    config = AppConfig(
        path=Path("c.yaml"),
        root=Path.cwd(),
        raw={"tuning": {"adaptive_audit_limit": 2}, "resources": {}, "crawl": {}},
        workspace=Path("ws"),
    )
    admission = admission_from_tuning(config, 4)
    assert admission.global_control._controller._audit_limit == 2


def test_unconfigured_falls_back_to_default() -> None:
    from omnicrawler.core.config import AppConfig

    config = AppConfig(
        path=Path("c.yaml"), root=Path.cwd(), raw={"tuning": {}, "resources": {}, "crawl": {}},
        workspace=Path("ws"),
    )
    admission = admission_from_tuning(config, 4)
    assert admission.global_control._controller._audit_limit == ADAPTIVE_AUDIT_LIMIT_DEFAULT
