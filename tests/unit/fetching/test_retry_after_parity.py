"""`Retry-After` 的解析必须**走同一个 helper** —— RFC 7231 允许两种形式。

## 为什么

`fetching/retry.py` 的 `retry_after_seconds()` 已经正确处理了**两种**：

- 秒数：`Retry-After: 120`
- HTTP-date：`Retry-After: Wed, 21 Oct 2026 07:28:00 GMT`
- 且头名大小写不敏感。

但另两处**各自写了一份**，漏掉了 HTTP-date：

| 位置 | 旧写法 | 遇到 HTTP-date |
|---|---|---|
| `scheduling/webhook.py` | `min(300, max(0, float(h["Retry-After"])))` | `ValueError` ⇒ `delay=None` **静默不等** |
| `services/ai_providers.py` | `if str(retry_after).isdigit()` | 不认 ⇒ **静默回退**到指数退避 |

★ 实测（与真实 helper 对比）：

    未来的 HTTP-date  ⇒ helper 119.8s；webhook 自写版 ValueError；ai_providers 不认

## 为什么这不是「小差别」

`Retry-After` 是**服务商明确告诉你该等多久**。不认它 = 直接重试，
而那正是触发限流 / 封 IP 的典型做法；对 AI 服务商还会把 429 变成频繁 429。

它也不会报错——**两处都是静默的**：webhook 那边 `except ValueError: pass`，
ai 那边 `isdigit()` 不成立就没进 if 分支。

## 修法

两处都改用 `fetching.retry.retry_after_seconds()`（已有的唯一实现），
保留各自的上限（webhook 300s，AI 60s）—— 上限是业务取舍，不是解析规则。

## 守卫

- `retry_after_seconds()` 对两种形式都必须返回正确值（含小写头名）；
- **反向对照**：空值 / 垃圾 ⇒ `None`（不能当 0 处理）；
- **反向对照**：过去的 HTTP-date ⇒ `0.0`（已过期，不能返回负数）。
"""

from __future__ import annotations

from datetime import UTC, datetime

from omnicrawler.fetching.retry import retry_after_seconds


def test_delay_seconds_form() -> None:
    """秒数形式（最常见）。"""
    assert retry_after_seconds({"Retry-After": "120"}) == 120.0


def test_http_date_form() -> None:
    """★ RFC 7231 允许的另一种形式——两处自写版都漏了这个。"""
    now = datetime(2026, 10, 21, 7, 26, 0, tzinfo=UTC)
    value = retry_after_seconds({"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}, now=now)
    assert value is not None
    assert 119.0 <= value <= 121.0, value


def test_header_name_is_case_insensitive() -> None:
    """★ 小写头名 —— `ai_providers` 的 `isdigit()` 版认不出它。"""
    assert retry_after_seconds({"retry-after": "90"}) == 90.0


def test_past_http_date_is_zero_not_negative() -> None:
    """★ 反向对照：已过期的时间点 ⇒ 0，不能返回负数去 sleep。"""
    now = datetime(2026, 10, 21, 8, 0, 0, tzinfo=UTC)
    value = retry_after_seconds({"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}, now=now)
    assert value == 0.0


def test_empty_and_garbage_give_none() -> None:
    """★ 反向对照：空值 / 垃圾 ⇒ None（不能当 0 处理 —— 那会“立刻重试”）。"""
    assert retry_after_seconds({"Retry-After": ""}) is None
    assert retry_after_seconds({"Retry-After": "soon"}) is None
    assert retry_after_seconds({}) is None


def test_both_self_written_parsers_are_gone() -> None:
    """★ 装配守卫：两处不得再自写 `float(Retry-After)` / `.isdigit()`。

    只修其中一处的话，另一处会在下一次被发现——
    而且同一个错误修两次本就该被阻止。
    """
    from pathlib import Path

    repo = Path(__file__).resolve().parents[3]
    for rel in ("src/omnicrawler/scheduling/webhook.py", "src/omnicrawler/services/ai_providers.py"):
        text = (repo / rel).read_text(encoding="utf-8")
        assert "retry_after_seconds" in text, f"{rel} 没用共享 helper"
        assert 'float(exc.headers.get("Retry-After"' not in text, f"{rel} 仍在自写秒数解析"
        assert "retry_after).isdigit()" not in text, f"{rel} 仍在用 isdigit 判断"


def test_helper_import_is_reachable() -> None:
    """★ 防宜归：helper 本身仍可导入（不要因为改 import 而断了链）。"""
    from omnicrawler.fetching import retry

    assert callable(retry.retry_after_seconds)
    assert issubclass(type(retry.RETRYABLE_STATUS), frozenset) or isinstance(retry.RETRYABLE_STATUS, frozenset)
