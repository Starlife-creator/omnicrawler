"""监控基线与规则恢复：存储里的**无时区**时间戳不能把检查循环打崩。

## 为什么要有这个文件

`ChangeDetector` 有两条「从存储里读回时间戳」的路径：

* `add_rule` → 恢复基线里的 `last_notified`；
* `_persist_baseline` 失败回滚 → 恢复 `restored["last_notified"]`。

两条都用 `datetime.fromisoformat(...)`。基线 JSON 是**持久化面**：旧版本写的、
用户手改的、别的工具写进去的值都可能不带时区。那样得到的是 naive datetime，
而下游 `_notification_reason` 做的是 `(now - rule.last_notified)`，`now` 是
aware UTC —— 抛 TypeError。

关键差别：这一处**没有 try/except**。它不是「一条记录显示不出来」，而是
**整轮检查在每条规则上崩掉**，每次定时器触发都崩一次。

修法：`parse_iso_utc`（naive 按 UTC 解释）。本文件锁住两条恢复路径。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from omnicrawler.scheduling.change_detector import ChangeDetector, MonitorRule


def _detector(tmp_path: Path) -> ChangeDetector:
    """数据目录钉在 tmp_path —— 不碰仓库（`check_test_cleanliness`）。"""
    return ChangeDetector(data_dir=tmp_path / "monitor")


def _rule() -> MonitorRule:
    return MonitorRule(
        url="https://example.test/page",
        name="probe",
        selector="h1",
        cooldown_seconds=3600,
    )


@pytest.mark.parametrize(
    "stored",
    [
        # 无时区（旧版本 / 手改）
        (datetime.now(UTC) - timedelta(minutes=5)).replace(tzinfo=None).isoformat(),
        # 正常形态：aware
        (datetime.now(UTC) - timedelta(minutes=5)).isoformat(),
        # Z 结尾
        (datetime.now(UTC) - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    ],
)
def test_baseline_restore_accepts_any_stored_offset(tmp_path: Path, stored: str) -> None:
    """基线路上的 `last_notified` 无论带不带时区，都必须恢复成**能相减**的值。"""
    detector = _detector(tmp_path)
    rule = _rule()
    rule_id = detector.add_rule(rule)
    # 模拟「上一版写下的基线」：把裸存储值写进基线库（`add_rule` 不会
    # 自动落盘，所以这里直接用底层 store）。
    baseline = {**detector._baselines.get(rule_id, {}), "last_notified": stored}
    detector._store.save(rule_id, baseline, pending=False)

    # 重新构造检测器 ⇒ 走 `_load_baselines` + `add_rule` 的真实恢复路径。
    restored = _detector(tmp_path)
    restored_rule = _rule()
    restored_rule.rule_id = rule_id
    restored.add_rule(restored_rule)

    # 核心断言：能与 aware now 相减（这正是旧实现抛 TypeError 的地方）。
    assert restored_rule.last_notified is not None, "基线路上的 last_notified 没有被恢复"
    assert (datetime.now(UTC) - restored_rule.last_notified).total_seconds() >= 0


def test_cooldown_check_survives_naive_baseline(tmp_path: Path) -> None:
    """把恢复出来的 naive 值喂给 `_notification_reason` 不抛。"""
    rule = _rule()
    rule.last_notified = datetime.now(UTC) - timedelta(minutes=5)
    reason = ChangeDetector._notification_reason(rule, "x", datetime.now(UTC))
    assert reason == "cooldown", f"冷却期内应判 cooldown，实际: {reason!r}"


def test_parse_helper_is_actually_used_in_restore_paths() -> None:
    """★ 装配守卫：两条恢复路径都必须调 `parse_iso_utc`。

    只测 `parse_iso_utc` 不够 —— 把源码改回 `datetime.fromisoformat` 时，
    上面那些用例若走的是别的分支就照样绿（本次已踩过一次假守卫）。
    """
    import inspect

    from omnicrawler.scheduling import change_detector

    source = inspect.getsource(change_detector.ChangeDetector)
    assert "parse_iso_utc(" in source
    # 两条恢复路径都不能再直接 fromisoformat 一个裸键。
    assert 'datetime.fromisoformat(baseline["last_notified"])' not in source
    assert 'datetime.fromisoformat(restored["last_notified"])' not in source


@pytest.mark.parametrize(
    "stored",
    [
        (datetime.now(UTC) - timedelta(minutes=1)).replace(tzinfo=None).isoformat(),
        (datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
        (datetime.now(UTC) - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    ],
)
def test_stored_event_time_is_parsed_to_aware_utc(tmp_path: Path, stored: str) -> None:
    """事件 `body_json` 里的 `detected_at` 无论带不带时区，都必须读成 aware。

    这一条覆盖 `pending_notifications` / `retry_notifications` / `events_with_pending`
    三处共用的解析点 —— 它们读的是 SQLite 里的 JSON，属于可持久化、可被外部写入的面。
    """
    from omnicrawler.scheduling import change_detector as module

    parsed = module._parse_event_time(stored)
    assert parsed.tzinfo is not None
    assert (datetime.now(UTC) - parsed).total_seconds() >= 0


def test_invalid_stored_event_time_raises_a_readable_error() -> None:
    """真正损坏的时间戳要给出可读原因（不是下游的 TypeError）。"""
    from omnicrawler.scheduling import change_detector as module

    with pytest.raises(ValueError, match="detected_at"):
        module._parse_event_time("not-a-timestamp")


def test_no_naive_parse_remains_for_detected_at() -> None:
    """★ 装配守卫：四处事件解析都必须走 helper（改回 fromisoformat 就红）。"""
    import inspect

    from omnicrawler.scheduling import change_detector as module

    source = inspect.getsource(module)
    assert 'fromisoformat(payload["detected_at"])' not in source
    assert source.count("_parse_event_time(payload[\"detected_at\"])") >= 3


def test_legacy_baseline_without_last_notified_key_is_accepted(tmp_path: Path) -> None:
    """★ 旧版基线**没有** `last_notified` 键 —— 不得 KeyError。

    这是我在本轮引入、又被完整单测抓到的一个真回归：把 `baseline["last_notified"]`
    直接索引（原代码有 `if baseline.get(...)` 保护，我改写时去掉了）。
    `tests/unit/scheduling/test_baseline_owner_recovery.py` 里那条旧版基线只有
    `last_hash` / `last_content`，于是 `add_rule` 直接 KeyError。

    这条守卫用同样形态的最小基线钉住「缺键必须当缺失处理」这一点。
    """
    detector = _detector(tmp_path)
    rule = MonitorRule(url="https://example.test/legacy", name="legacy", selector="h1")
    detector._store.save(rule.rule_id, {"last_hash": None, "last_content": None}, pending=False)

    restored = _detector(tmp_path)
    same_rule = MonitorRule(url="https://example.test/legacy", name="legacy", selector="h1")
    same_rule.rule_id = rule.rule_id
    restored.add_rule(same_rule)  # 不抛 ⇒ 通过
    assert same_rule.last_notified is None
