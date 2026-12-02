"""时间戳解析：naive 与 aware 混用会**静默退化**，必须统一成 aware UTC。

## 为什么要有这个文件

本仓所有时间戳由 `core.utils.utcnow()` 写出，形态是 `...+00:00`（aware）。
但只要有一条路径不是：

* QSettings（Windows 注册表 / macOS plist）里存的是**字符串**，用户手改、
  旧版本写入、别的进程写入的值都可能不带时区；
* 市场/模板复验历史来自**外部产物**，同样不保证带时区。

`datetime.fromisoformat()` 对这类值返回 **naive** datetime，而与之相减的是
`datetime.now(UTC)`（aware）—— 结果是 TypeError（偏移不可比）。这**不是**
一个漂亮的报错，而是两个真实后果：

1. `gui/views/change_monitor/_view._refresh_list` 的 `except` 只接 `ValueError`，
   于是 TypeError 冒到 Qt 事件循环 —— **整个监控面板的列表不再刷新**，
   用户看到的是一个永远停在旧内容的页面。
2. `templates/template_catalog` 的 `except (ValueError, TypeError)` 接住了，
   但结果是「日期需要复核」：一个**正确的模板永远排不进来**，而且看不出原因。

判据：**naive 一律按 UTC 解释**（与产生方 `utcnow()` 一致）。
反过来猜本地时区会给出偏差几小时的年龄 —— 那是静默的错误答案。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from omnicrawler.core.utils import parse_iso_utc


def test_naive_is_interpreted_as_utc() -> None:
    """缺时区时按 UTC 解释（不是本地时区，也不是拒绝）。"""
    parsed = parse_iso_utc("2026-12-01T10:00:00")
    assert parsed == datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    assert parsed.tzinfo is not None


def test_aware_values_are_normalised_to_utc() -> None:
    """带时区的值转成 UTC：同一时刻只应有一种表示。"""
    assert parse_iso_utc("2026-12-01T18:00:00+08:00") == datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    assert parse_iso_utc("2026-12-01T10:00:00+00:00") == datetime(2026, 12, 1, 10, 0, tzinfo=UTC)


@pytest.mark.parametrize("suffix", ["Z", "z"])
def test_zulu_suffix_is_accepted(suffix: str) -> None:
    """ISO 8601 允许 Z；小写 z 是常见手写形态，fromisoformat 不认。"""
    assert parse_iso_utc(f"2026-12-01T10:00:00{suffix}") == datetime(2026, 12, 1, 10, 0, tzinfo=UTC)


@pytest.mark.parametrize("value", ["", "   ", "nope", None, 123, "2026-13-45T99:99:99"])
def test_unparseable_returns_none_instead_of_raising(value: object) -> None:
    """解析失败必须返回 None（调用方据此走「不可读」分支），不能抛。"""
    assert parse_iso_utc(value) is None


def test_result_is_always_comparable_with_now_utc() -> None:
    """核心不变式：任何能解析的值都必须能直接与 datetime.now(UTC) 相减。"""
    samples = [
        "2026-12-01T10:00:00",
        "2026-12-01T10:00:00+00:00",
        "2026-12-01T10:00:00Z",
        "2026-12-01T18:00:00+08:00",
        "2026-12-01T02:00:00-08:00",
    ]
    now = datetime.now(UTC)
    for raw in samples:
        parsed = parse_iso_utc(raw)
        assert isinstance(parsed, datetime)
        delta = now - parsed  # 这里抛 TypeError 就是本文件要防的形态
        assert isinstance(delta, timedelta)


def test_same_instant_from_different_offsets_is_equal() -> None:
    """同一时刻的不同写法必须相等：否则去重/排序会给出两个不同答案。"""
    values = [
        "2026-12-01T10:00:00",
        "2026-12-01T10:00:00+00:00",
        "2026-12-01T10:00:00Z",
        "2026-12-01T18:00:00+08:00",
        "2026-12-01T02:00:00-08:00",
    ]
    parsed = {parse_iso_utc(v) for v in values}
    assert len(parsed) == 1, f"同一时刻被解析成多个值: {parsed}"
