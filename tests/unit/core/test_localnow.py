"""写入端的本地时间戳必须带偏移，否则读取端算出错误的年龄。

## 为什么要有这个文件

GUI 里“给用户看的时间”（任务历史的 `started_at` / `finished_at`、
配置的 `created_at`）原来用 `datetime.now().isoformat()` 写出 —— **naive**，
不带任何时区信息。

而读取端统一走 `parse_iso_utc()`，它对 naive 的解释是「**按 UTC**」
（与产生方 `utcnow()` 一致）。两者碰在一起：

    stored  = datetime.now().isoformat()        -> '2026-12-02T15:40:21'
    elapsed = now(UTC) - parse_iso_utc(stored)  -> -28800.0 秒（UTC+8）

影响不只是显示上的「负数秒」：历史清理的过期边界也跟着整体偏移，
而偏多少取决于**用户在哪个时区**。
"""

from __future__ import annotations

from datetime import UTC, datetime

from omnicrawler.core.utils import localnow, parse_iso_utc


def test_localnow_carries_an_offset() -> None:
    """写出来的字符串必须带时区偏移（不能是裸 naive）。"""
    stored = localnow()
    assert stored != datetime.now().isoformat(), "还是 naive 写法"
    parsed = parse_iso_utc(stored)
    assert parsed is not None
    assert parsed.tzinfo is not None


def test_localnow_round_trips_to_the_same_instant() -> None:
    """★ 核心：写出 → 读回 必须是**同一时刻**（旧写法差 8 小时）。"""
    stored = localnow()
    parsed = parse_iso_utc(stored)
    assert parsed is not None
    delta = abs((datetime.now(UTC) - parsed).total_seconds())
    assert delta < 5, (
        f"{stored} 读回后与当前时刻相差 {delta:.0f} 秒 —— naive 被当成了 UTC"
    )


def test_localnow_is_not_utc_labelled() -> None:
    """不能把本地时间标成 UTC —— 那是另一种说谎。"""
    stored = localnow()
    parsed = parse_iso_utc(stored)
    assert parsed is not None
    # 在 UTC 以外的机器上，这两个壁上时间必须不同。
    if datetime.now().astimezone().utcoffset() != __import__("datetime").timedelta(0):
        assert stored != parsed.astimezone(UTC).isoformat()


def test_parse_iso_utc_still_treats_naive_as_utc() -> None:
    """反向对照：历史数据里的 naive 值仍按 UTC 解释（不能因为改了写入端就变语义）。"""
    assert parse_iso_utc("2026-12-02T15:40:21") == datetime(2026, 12, 2, 15, 40, 21, tzinfo=UTC)
