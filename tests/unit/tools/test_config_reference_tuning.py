"""``docs/CONFIG_REFERENCE.md`` 的 tuning 段必须与 ``DEFAULTS`` 逐值一致。

## 为什么需要

2026-11-29 之前的 shape 是：**代码里声明了键、校验器校验了它、文档里一个字没有**。
用户读文档不知道它存在；等文档终于补上时，如果抄错默认值，
比没有文档更糟（用户按错的值去调，还以为自己调对了）。

这条守卫把「文档写的默认值」与「代码真的用的默认值」绑在一起：
改 ``config_defaults`` 忘了改文档 ⇒ 立刻红。

## 判据边界

只校验**文档里以 ``key: value`` 形式给出的数值/布尔**，
不校验散文说明（那是人写的，机器不该管）。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

_DOC = Path(__file__).resolve().parents[3] / "docs" / "CONFIG_REFERENCE.md"


def _tuning_section() -> str:
    text = _DOC.read_text(encoding="utf-8")
    start = text.index("## tuning")
    end = text.index("\n## ", start + 3)
    return text[start:end]


def _documented_tuning_values() -> dict[str, str]:
    """抽取 tuning 段 yaml 块里的 ``key: value``（只取 tuning 段内出现的）。"""
    from omnicrawler.core.config import DEFAULTS

    known = set(DEFAULTS["tuning"])
    found: dict[str, str] = {}
    for match in re.finditer(r"^\s{2}([a-z_]+):\s*(\S+)\s*$", _tuning_section(), re.MULTILINE):
        key, value = match.group(1), match.group(2)
        if key in known:
            found[key] = value
    return found


def test_tuning_section_exists() -> None:
    """没有段就红 —— 否则下面的断言会因「读到空集合」而恒真。"""
    section = _tuning_section()
    assert "live_history_window" in section, section[:200]


def test_documented_defaults_match_code() -> None:
    """★ 核心判据：文档写的默认值必须等于 ``DEFAULTS`` 里的值。"""
    from omnicrawler.core.config import DEFAULTS

    documented = _documented_tuning_values()
    assert documented, "tuning 段里没抽到任何键（解析失败或文档被删）"
    for key, raw in documented.items():
        actual = DEFAULTS["tuning"][key]
        assert str(actual).lower() == raw.lower() or actual == pytest.approx(float(raw)), (
            f"docs/CONFIG_REFERENCE.md 的 tuning.{key} 写的是 {raw!r}，"
            f"而 DEFAULTS 里是 {actual!r}"
        )


def test_all_wired_tuning_keys_are_documented() -> None:
    """已接线的键必须都在文档里出现 —— 否则用户无从发现。"""
    documented = _documented_tuning_values()
    for key in (
        "live_history_window",
        "live_audit_limit",
        "live_domain_capacity",
        "run_control_poll_min_seconds",
        "run_control_poll_max_seconds",
    ):
        assert key in documented, f"tuning.{key} 已接线但文档里没有"
