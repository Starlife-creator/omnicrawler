"""``tuning.live_*`` 三个键必须真的控制现场并发控制器（配置键接线守卫）。

## 接线前的状态

``config_defaults`` 声明并在 ``validate_config`` 里做区间校验（"不能小于1"）：

| 键 | 默认 | 代码里的样子 |
|---|---|---|
| ``live_history_window`` | 16 | ``deque(maxlen=16)`` 硬编码 |
| ``live_audit_limit`` | 200 | ``[-200:]`` 硬编码 |
| ``live_domain_capacity`` | 1000 | ``>= 1000`` 硬编码 |

⇒ **改这三个配置不会有任何效果**，而校验器还在管它们的下限 ——
典型的「配置项存在、校验通过、运行时毫无效果」。

## 判据

不是「函数能接受参数」（那太容易满足），而是**行为**：
把 ``history_window`` 设为 3，采满 5 条样本后内部 deque 长度必须是 3；
把 ``audit_limit`` 设为 2，触发 5 次降并发后 audit 长度必须是 2。
"""

from __future__ import annotations

from omnicrawler.runtime.live_concurrency import (
    LIVE_AUDIT_LIMIT_DEFAULT,
    LIVE_HISTORY_WINDOW_DEFAULT,
    DomainAdmission,
    LiveConcurrency,
)


def test_defaults_still_match_config_defaults() -> None:
    """常量必须与 ``config_defaults`` 同值 —— 否则「缺省不变」这句是假的。"""
    from omnicrawler.core.config import DEFAULTS

    tuning = DEFAULTS["tuning"]
    assert LIVE_HISTORY_WINDOW_DEFAULT == tuning["live_history_window"]
    assert LIVE_AUDIT_LIMIT_DEFAULT == tuning["live_audit_limit"]


def test_history_window_is_honoured() -> None:
    """行为判据：样本窗口真的按配置值裁剪。"""
    control = LiveConcurrency(4, history_window=3)
    for _ in range(6):
        control.observe(0.1)
    assert len(control._samples) == 3, f"窗口未按配置裁剪: {len(control._samples)}"


def test_audit_limit_is_honoured() -> None:
    """行为判据：审计条数真的按配置值裁剪。"""
    control = LiveConcurrency(8, audit_limit=2)
    for _ in range(8):
        # rate_limited 会触发降并发 -> 产生 audit 记录
        control.observe(0.5, rate_limited=True)
    assert len(control.audit) <= 2, f"审计未按配置裁剪: {len(control.audit)}"


def test_domain_capacity_is_honoured() -> None:
    """行为判据：按域容量的淘汰真的按配置值发生。"""
    admission = DomainAdmission(4, domain_capacity=2)
    for index in range(5):
        admission.observe(0.2, domain=f"site{index}.example")
    assert len(admission._domains) <= 2, f"按域容量未生效: {len(admission._domains)}"


def test_config_values_reach_the_admission_controller() -> None:
    """**配置 → 构造**这一环（第一版守卫漏掉的正是这里）。

    第一版只测「DomainAdmission 能接受参数」，于是把 pipeline 里读配置的那几行
    删掉测试仍然全绿 —— 反向断言当场拆穿。现在直接喂一个 AppConfig。
    """
    from pathlib import Path

    from omnicrawler.core.config import AppConfig
    from omnicrawler.runtime.live_concurrency import admission_from_tuning

    raw = {
        "tuning": {"live_history_window": 4, "live_audit_limit": 7, "live_domain_capacity": 3},
        "resources": {"adaptive_concurrency": True},
        "crawl": {},
    }
    config = AppConfig(path=Path("c.yaml"), root=Path.cwd(), raw=raw, workspace=Path("ws"))
    admission = admission_from_tuning(config, 4)

    assert admission.global_control._samples.maxlen == 4
    assert admission.global_control._audit_limit == 7
    assert admission._domain_capacity == 3


def test_unconfigured_config_falls_back_to_constants() -> None:
    """配置缺失时必须退回常量（不能因为接线而要求用户配这三项）。"""
    from pathlib import Path

    from omnicrawler.core.config import AppConfig
    from omnicrawler.runtime.live_concurrency import admission_from_tuning

    config = AppConfig(
        path=Path("c.yaml"), root=Path.cwd(), raw={"tuning": {}, "resources": {}, "crawl": {}}, workspace=Path("ws")
    )
    admission = admission_from_tuning(config, 4)
    assert admission.global_control._samples.maxlen == LIVE_HISTORY_WINDOW_DEFAULT
    assert admission.global_control._audit_limit == LIVE_AUDIT_LIMIT_DEFAULT


def test_defaults_are_unchanged_when_unconfigured() -> None:
    """反向保护：不传参数时仍是既有默认（既有 20 余条纯逻辑用例依赖它）。"""
    control = LiveConcurrency(4)
    for _ in range(40):
        control.observe(0.1)
    assert len(control._samples) == LIVE_HISTORY_WINDOW_DEFAULT
