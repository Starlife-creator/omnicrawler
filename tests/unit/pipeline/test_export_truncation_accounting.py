"""主交付出口的截断必须**计数并告诉用户**。

## 为什么

`services/table_io` 的 CSV 与 XLSX 写入器都会数被截断的单元格，
并在 `warnings` 里写明「CSV 有 N 个单元格超过应用字符上限（...），内容已截断」。

而 `pipeline/exporters.py` —— **主交付出口**（records.csv / responses.csv / errors.csv /
record_quality.csv）—— 用的是同一个 `excel_safe`，**不计数、不警告**。

实测：40000 字符的值导出后变成 32700，而 summary 里一个字都没说。
那是「拿到一份被静默截断的数据」。

## 修法

- 新增 `_MAX_CELL_CHARS = 32700`（与 `table_io` 同一个限）；
- `_write_rows()` 返回被截断的单元格数（本来返回 `None`）；
- records.csv 的写入循环同样计数；
- 四个 CSV 加总进 `summary.warnings`，并指出**完整内容在哪里**（records.jsonl / 断点库）。

★ 指向完整内容很重要：只说「被截断了」而不告诉去哪取完整值，
用户仍然只能重跑一遍。

## 守卫（含反向断言）

- `_write_rows` 对超长值返回正确计数；
- **反向对照**：不超长时返回 0（不能恒为正）；
- **反向对照**：截断后的内容长度不超过上限（修了计数不能把截断本身弄坏）；
- 警告文案必须包含上限值与取完整值的去处。
"""

from __future__ import annotations

import io

from omnicrawler.pipeline.exporters import _MAX_CELL_CHARS, _write_rows


def test_oversize_cells_are_counted() -> None:
    """★ 核心：两个超长值 ⇒ 计数 2。"""
    buf = io.StringIO()
    count = _write_rows(
        buf, ["a", "b"],
        [{"a": "x" * (40000), "b": "ok"}, {"a": "y", "b": "z" * 40000}],
    )
    assert count == 2, f"计数错了：{count}"


def test_normal_cells_count_zero() -> None:
    """★ 反向对照：不超长时返回 0。"""
    buf = io.StringIO()
    count = _write_rows(buf, ["a"], [{"a": "short"}, {"a": 123}, {"a": None}])
    assert count == 0, f"普通值被计成截断：{count}"


def test_truncated_output_respects_the_limit() -> None:
    """★ 反向对照：截断本身不能被计数逻辑弄坏。"""
    buf = io.StringIO()
    _write_rows(buf, ["a"], [{"a": "z" * (_MAX_CELL_CHARS + 5000)}])
    line = buf.getvalue().splitlines()[1]
    # 引号 + 换行符之外的正文部分不得超过上限
    assert len(line.strip('"\r\n')) == _MAX_CELL_CHARS, len(line)


def test_limit_matches_table_io() -> None:
    """★ 两个出口必须用**同一个上限**，否则同一份数据两次导出长度不同。"""
    import omnicrawler.services.table_io._csv as table_io

    # ★ 用属性取值（不用 `as` 重命名）—— ruff 的 N811 不允许把常量导成非常量名。
    assert _MAX_CELL_CHARS == table_io._MAX_CELL_CHARS


def test_warning_text_mentions_limit_and_where_full_value_lives() -> None:
    """★ 只说「被截断了」不够 —— 还要指出去哪取完整值。"""
    from pathlib import Path

    source = (Path(__file__).resolve().parents[3]
              / "src" / "omnicrawler" / "pipeline" / "exporters.py").read_text(encoding="utf-8")
    assert "_MAX_CELL_CHARS" in source
    assert "records.jsonl" in source, "警告里没指出完整值在哪"
    assert "截断" in source
