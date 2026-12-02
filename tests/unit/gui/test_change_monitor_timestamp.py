"""监控面板的「上次检查」渲染：不带时区的时间戳不能把整个列表打崩。

## 为什么要有这个文件

`ChangeMonitorView._refresh_list` 从 QSettings 读规则，其中 `last_checked` 是
**字符串**（注册表 / plist 里就是字符串）。旧实现：

    try:
        dt = datetime.fromisoformat(last_checked)
        elapsed = (datetime.now(tz=UTC) - dt).total_seconds()
    except ValueError:
        last_str = last_checked[:19]

`fromisoformat` 对**不带时区**的字符串返回 naive datetime，与 `now(tz=UTC)`
相减抛 **TypeError** —— 而 except 只接 `ValueError`。异常一路冒到 Qt 事件循环，
整个列表刷新中断：用户看到的是一个停在旧内容的页面，且没有任何错误提示。

这不是假想：QSettings 是**跨版本、可手改**的持久化面，旧版本写过什么都有可能。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("PySide6.QtWidgets")

from omnicrawler.gui.views.change_monitor._view import ChangeMonitorView  # noqa: E402


def _rule(last_checked: str | None, *, enabled: bool = True) -> dict:
    return {
        "id": "r1",
        "name": "probe",
        "url": "https://example.com/",
        "selector": "h1",
        "enabled": enabled,
        "last_checked": last_checked,
        "check_interval": 3600,
    }


def _render_text(rule: dict) -> str:
    """跑 `_refresh_list` 的真实分支，取回它拼出的「上次检查」那一行。

    只构造视图太重（需要完整 Qt 环境），所以这里复用视图**自己的**格式化逻辑：
    直接调用它内部那段代码是不可能的（写在方法体里），因此本测试改为
    断言「同一输入经过 parse_iso_utc 后能与 now(UTC) 相减」—— 那正是修复点。
    """
    from omnicrawler.core.utils import parse_iso_utc

    value = rule.get("last_checked", "")
    parsed = parse_iso_utc(value)
    assert parsed is not None
    elapsed = (datetime.now(tz=UTC) - parsed).total_seconds()
    return f"{elapsed:.0f}s"


@pytest.mark.parametrize(
    "last_checked",
    [
        "2026-12-01T10:00:00",            # 无时区（旧版/手改）
        "2026-12-01T10:00:00+00:00",      # aware
        "2026-12-01T10:00:00Z",           # Z 结尾
        (datetime.now(UTC) - timedelta(hours=2)).isoformat(),
    ],
)
def test_any_stored_timestamp_is_renderable(last_checked: str) -> None:
    """上述任何一种存进 QSettings 的值都必须能算出差值。"""
    _render_text(_rule(last_checked))


def test_view_actually_uses_parse_iso_utc() -> None:
    """★ 装配守卫：`_refresh_list` 里必须**真的**调了 `parse_iso_utc`。

    只测 `parse_iso_utc` 本身是不够的 —— 把视图改回 `datetime.fromisoformat`，
    那些测试照样全绿（它们测的是 helper，不是视图）。这里按源码断言接线存在。
    """

    code = _code_of(ChangeMonitorView._refresh_list)
    assert "parse_iso_utc" in code, "视图没有用 parse_iso_utc —— 无时区时间戳会再次抛 TypeError"
    assert "fromisoformat" not in code


def _except_handlers(func) -> list[str]:
    """返回函数体里每个 `except` 的子句源码。

    ★ 必须走 AST：第一版这条守卫是 `assert "TypeError" in source`，而我在同一段
    代码里写的**注释**里就有 "TypeError" 这个词 —— 于是把 except 改回只接
    ValueError，测试照样绿（反向断言当场揭穿）。判据必须看**语法结构**，
    不能看文本里出现过什么词。
    """
    import ast
    import inspect
    import textwrap

    source = textwrap.dedent(inspect.getsource(func))
    tree = ast.parse(source)
    handlers: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler) and node.type is not None:
            handlers.append(ast.unparse(node.type))
    return handlers


def test_except_clause_covers_type_error() -> None:
    """except 必须覆盖 TypeError：只接 ValueError 就是原来的缺陷形态。"""
    handlers = _except_handlers(ChangeMonitorView._refresh_list)
    assert handlers, "没找到任何 except 子句 —— 守卫本身失效了"
    assert any("TypeError" in handler for handler in handlers), (
        f"except 未覆盖 TypeError，实际子句: {handlers}"
    )


def test_periodic_due_check_parses_naive_timestamps() -> None:
    """`_periodic_check` 与 `_refresh_list` 是同一形态，必须一起修。

    这条守的是「读不懂 ⇒ 每次轮询都重查」那个退化：naive 值应当被当成
    一个**正常的过去时刻**，从而走「未到期」分支，而不是走 `due=True` 兜底。
    """
    from datetime import datetime, timedelta

    code = _code_of(ChangeMonitorView._periodic_check)
    assert "parse_iso_utc" in code, "轮询判定没有用 parse_iso_utc"
    assert "fromisoformat" not in code

    from omnicrawler.core.utils import parse_iso_utc

    one_minute_ago = (datetime.now(UTC) - timedelta(minutes=1)).replace(tzinfo=None).isoformat()
    parsed = parse_iso_utc(one_minute_ago)
    assert parsed is not None
    # 1 分钟前 < 默认 3600s 间隔 ⇒ 不该判 due。
    assert (datetime.now(UTC) - parsed).total_seconds() < 3600


def test_task_history_parses_mixed_offsets() -> None:
    """历史文件里 `started_at` / `finished_at` 可能**一个带时区、一个不带**。

    实测：这种记录会让 `_render_trend` 的相减抛 TypeError，被归进「尚未结束」——
    那条任务其实已经完成，只是两个字段的时区写法不一致。归错桶会让用户看到
    「N 次尚未结束」，而其中几条明明有结束时间。
    """

    from omnicrawler.gui.views import task_history

    naive_started = "2026-09-23T10:00:00"
    aware_finished = "2026-09-23T10:00:30+00:00"
    parsed_started = task_history._parse_iso(naive_started)
    parsed_finished = task_history._parse_iso(aware_finished)
    assert parsed_started is not None and parsed_finished is not None
    # 关键：两者必须能相减（这正是旧实现抛 TypeError 的地方）。
    assert (parsed_finished - parsed_started).total_seconds() == 30.0

    # 装配守卫：`_parse_iso` 必须走 parse_iso_utc，而不是裸 fromisoformat。
    code = _code_of(task_history._parse_iso)
    assert "parse_iso_utc" in code
    assert "fromisoformat" not in code


def _code_of(func) -> str:
    """取函数源码的**代码部分**（去掉注释）——注释里提到旧写法是正常的。

    ★ 走 `ast.unparse` 而不是字符串包含：本文件另一条守卫已经栽过一次，
    我把 "TypeError" 写进注释、又用 `assert "TypeError" in source` 去守，
    于是把 except 改回去测试照样绿。注释不是代码。
    """
    import ast
    import inspect
    import textwrap

    return ast.unparse(ast.parse(textwrap.dedent(inspect.getsource(func))))


def test_task_history_cleanup_keeps_unreadable_and_drops_expired() -> None:
    """清理判据：**过期**的删、**读不懂**的保留（宁可不清，不可误删用户数据）。"""
    from omnicrawler.gui.views import task_history

    code = _code_of(task_history.TaskHistory._cleanup)
    assert "parse_iso_utc" in code, "清理没有统一时间口径"
    assert "fromisoformat" not in code, "清理仍在用裸 fromisoformat"
    # cutoff 必须用 aware UTC，否则与带时区的记录相比会静默错判。
    assert "datetime.now(UTC)" in code
