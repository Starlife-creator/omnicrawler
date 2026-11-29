"""``_validate_policy_sections`` 拆分必须**行为等价**（结构性重构的守卫）。

## 这次拆的是什么

``validate_config` 一度是 **610 行**的单个函数。2026-11-29 把其中**最独立**的一组
（egress / audit / tuning / browser 四个策略段的区间与枚举校验）抽成
``_validate_policy_sections``。

## 为什么需要一条「等价性」守卫

重构最容易犯的错不是语法错（那会被 ruff/mypy 抓到），而是**判据悄悄少了**：
漏搬一条 ``errors.append``，测试全绿，但某类非法配置从此不再报错。
那是**功能退化**，不是重构。

所以这里逐条钉住抽出去的每一类校验 —— 每条都断言「这个非法值必须报错」，
且错误文本包含原来的关键片段（改了措辞也算退化，因为用户/文档引用了它）。

## 为什么不搬走剩下的部分（也在本文件里说明）

- 顶层段白名单要先算 ``known_sections`` 再给 ``flag`` 用；
- 分页与 body 判据共享 ``_source_section``；
- 路径校验要读 ``project.root``。

把这些也拆开会把「一处判据」变成「多处需要同步的判据」。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from omnicrawler.core.config import DEFAULTS, AppConfig, validate_config


def _errors(overrides: dict[str, dict[str, object]], tmp_path: Path) -> list[str]:
    # ★ 必须**先合并 DEFAULTS** 再校验：``validate_config`` 的多条判据读
    # ``section(...).get(key, DEFAULTS[...])``，只给空段会让它们看到 None。
    # 这不是「为了让测试过」，而是复现真实调用方的形状（``load_config``
    # 在 validate 之前就做了 ``deep_merge(DEFAULTS, ...)``）。
    raw: dict[str, object] = {
        **{
            section: dict(values) if isinstance(values, dict) else values
            for section, values in DEFAULTS.items()
        },
        "project": {"name": "p"},
        "source": {"kind": "incremental", "seeds": ["https://example.com/"]},
        "extract": {"mode": "html", "fields": {"title": {"selector": "title"}}},
    }
    for section, values in overrides.items():
        raw[section] = {**raw.get(section, {}), **values}  # type: ignore[dict-item]
    config = AppConfig(
        path=tmp_path / "c.yaml",
        root=tmp_path,
        raw=raw,  # type: ignore[arg-type]
        workspace=tmp_path / "ws",
    )
    errors, _warnings = validate_config(config)
    return errors


@pytest.mark.parametrize(
    ("overrides", "needle"),
    [
        # egress 协议白名单
        ({"egress": {"allowed_schemes": ["ftp"]}}, "egress.allowed_schemes包含不支持的协议"),
        # egress 预算非负
        ({"egress": {"maximum_requests": -1}}, "egress.maximum_requests不能为负数"),
        ({"egress": {"maximum_cost": -0.5}}, "egress.maximum_cost不能为负数"),
        # egress 熔断
        ({"egress": {"circuit_failure_threshold": 0}}, "egress.circuit_failure_threshold必须至少为1"),
        # audit 键类型
        ({"audit": {"chain_enabled": "yes"}}, "audit.chain_enabled必须是true或false"),
        ({"audit": {"chain_path": "   "}}, "audit.chain_path不能为空字符串"),
        # tuning 权重非负
        ({"tuning": {"review_weights": {"missing_required": -1}}}, "tuning.review_weights.missing_required不能为负数"),
        # tuning 阈值下界
        ({"tuning": {"adaptive_window": 0}}, "tuning.adaptive_window不能小于1"),
        # tuning 轮询区间
        (
            {"tuning": {"run_control_poll_min_seconds": 5, "run_control_poll_max_seconds": 1}},
            "tuning.run_control_poll 区间非法",
        ),
        # browser 枚举
        ({"browser": {"selenium_fallback_engine": "chrome"}}, "browser.selenium_fallback_engine只能是none或playwright"),
        ({"browser": {"stealth_level": "max"}}, "browser.stealth_level 非法"),
    ],
)
def test_extracted_validations_still_fire(
    overrides: dict[str, dict[str, object]], needle: str, tmp_path: Path
) -> None:
    errors = _errors(overrides, tmp_path)
    assert any(needle in error for error in errors), f"抽取后漏掉了这条判据: {needle}\n实际: {errors}"


def test_clean_config_produces_no_policy_errors(tmp_path: Path) -> None:
    """反向保护：合法配置不能被新拆出来的函数误报。"""
    errors = _errors({}, tmp_path)
    assert errors == [], errors
