"""B4-2：TableProcessor 的网格展开与嵌套表归属（判据部分在 tests/unit/quality）。

## 为什么这些守卫必须存在

`TableProcessor` 此前有**三处结构性缺陷**，每一条都会让导出结果静默错误：

1. ``select_nodes(table, "tr")`` 是**后代**选择器 —— 嵌套表的行被当外层表的行，
   外层行因此多出几列、内层行被重复导出；
2. colspan/rowspan **完全不看** —— 「表头 5 列、数据行 3 个单元格」时后两列直接
   缺失或错位，而用户拿到的表看不出任何异常；
3. 行归属只看标签 —— ``tfoot`` 汇总行、``thead`` 多行表头都被当普通数据行。

## 判据纪律

* **保守优先**：展开只修**列对齐**，不做语义还原。被 colspan/rowspan 覆盖的列
  在数据里**留空**并由判据标记复核 —— 猜错比留空更糟。
* 每条守卫都断言**行为**（records 的 data / evidence），不用源码文本匹配。
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

from omnicrawler.core.config import AppConfig
from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.extraction.extractors import TableProcessor


def _config(**extract: Any) -> AppConfig:
    root = Path(tempfile.mkdtemp())
    raw = {
        "project": {"name": "t"},
        "source": {"kind": "static_html", "seeds": ["https://example.org/"]},
        "extract": {"mode": "table", **extract},
    }
    return AppConfig(root / "c.yaml", root, raw, root / "work")


def _result(body: str) -> FetchResult:
    request = CrawlRequest("https://example.org/")
    return FetchResult(request, request.url, 200, {"content-type": "text/html"}, body.encode(), 0.1)


def _records(body: str, **extract: Any):
    return TableProcessor(_config(**extract)).process(_result(body)).records


# ── 嵌套表归属 ────────────────────────────────────────────────


def test_nested_table_rows_are_not_outer_table_rows() -> None:
    """★ 嵌套表的行不得算外层表的行（`select_nodes(table, "tr")` 是后代选择器）。"""
    body = (
        '<table id="outer">'
        "<tr><th>A</th><th>B</th></tr>"
        '<tr><td>1</td><td><table id="inner">'
        "<tr><td>x</td><td>y</td></tr></table></td></tr>"
        "</table>"
    )
    outer_records = _records(body)
    # 外层表 1 个数据行 + 内层表 1 个数据行 = 2 条（外层行不因内层行而变宽）
    assert len(outer_records) == 2, outer_records
    outer = next(record for record in outer_records if record.data.get("A") == "1")
    # 内层文本并进单元格（不拆解），但**不产生额外列**
    assert set(outer.data) == {"A", "B"}, outer.data
    assert "x" in outer.data["B"] and "y" in outer.data["B"]


def test_nested_table_cell_does_not_widen_its_parent_row() -> None:
    """外层行的列数必须是**外层**的列数，不因内层表的单元格而变宽。"""
    body = (
        "<table><tr><th>A</th><th>B</th></tr>"
        "<tr><td>1</td><td><table><tr><td>x</td><td>y</td><td>z</td></tr></table></td></tr>"
        "</table>"
    )
    outer = next(r for r in _records(body) if r.data.get("A") == "1")
    assert outer.evidence["_table_structure"]["row_columns"] == 2


# ── colspan / rowspan 展开 ────────────────────────────────────


def test_colspan_expands_to_column_aligned_grid_without_guessing() -> None:
    """★ colspan 展开后各列对齐；被覆盖的列**留空**，不猜它该填什么。"""
    body = (
        "<table><tr><th>A</th><th>B</th><th>C</th></tr>"
        '<tr><td colspan="2">merged</td><td>3</td></tr>'
        "<tr><td>1</td><td>2</td><td>3</td></tr></table>"
    )
    records = _records(body)
    merged = records[0]
    assert merged.data == {"A": "merged", "B": "", "C": "3"}, merged.data
    structure = merged.evidence["_table_structure"]
    assert structure["row_columns"] == 3
    assert structure["spanned_cells"] == [{"column": "A", "colspan": 2, "rowspan": 1}]
    assert structure["covered_columns"] == ["B"]


def test_rowspan_keeps_following_rows_aligned() -> None:
    """★ rowspan 让后续行**左移对齐**到正确的列（否则整行错位一列）。"""
    body = (
        "<table><tr><th>A</th><th>B</th></tr>"
        '<tr><td rowspan="2">group</td><td>1</td></tr>'
        "<tr><td>2</td></tr></table>"
    )
    records = _records(body)
    assert records[0].data == {"A": "group", "B": "1"}
    # 第二行只有 1 个源单元格，但它必须落在 **B** 列而不是 A 列
    assert records[1].data == {"A": "", "B": "2"}, records[1].data
    assert records[1].evidence["_table_structure"]["covered_columns"] == ["A"]


def test_rowspan_spanning_past_last_row_is_clamped() -> None:
    """rowspan 超出表尾时按剩余行数钳制 —— 不产生悬空占位。"""
    body = (
        "<table><tr><th>A</th><th>B</th></tr>"
        '<tr><td rowspan="99">x</td><td>1</td></tr></table>'
    )
    records = _records(body)
    assert len(records) == 1
    assert records[0].data == {"A": "x", "B": "1"}


def test_short_row_is_reported_not_padded_silently() -> None:
    """★ 某行少一个单元格：数据里该列不出现，但必须由判据标为「列数与源不一致」。

    展开算法按列连续放置，**结构上不会**产生「列空洞」—— 所以这条不靠一个永不
    触发的空洞计数器，而靠 ``row_columns != header_columns`` 这个真判据。
    """
    body = (
        "<table><tr><th>A</th><th>B</th><th>C</th></tr>"
        "<tr><td>1</td><td>2</td></tr></table>"
    )
    record = _records(body)[0]
    assert record.data == {"A": "1", "B": "2"}
    structure = record.evidence["_table_structure"]
    assert structure["row_columns"] == 2
    assert structure["header_columns"] == 3
    assert "gap_columns" not in structure, "已删除的恒零判据不该再出现在 evidence 里"


def test_invalid_span_value_is_reported_not_guessed() -> None:
    """★ 非法 span（`colspan="abc"` / `colspan=0`）按 1 处理并**记问题** —— 不猜。"""
    for value in ("abc", "0", "-2", "1.5"):
        body = (
            "<table><tr><th>A</th><th>B</th></tr>"
            f'<tr><td colspan="{value}">x</td><td>2</td></tr></table>'
        )
        record = _records(body)[0]
        problems = record.evidence["_table_structure"]["structure_problems"]
        assert any(item["check"] == "cells" for item in problems), (value, problems)
        assert record.data["A"] == "x"


def test_colspan_overflow_is_truncated_with_a_problem() -> None:
    """★ 病态 colspan 被列数上限截断并记问题 —— 不静默产出超宽行，也不 OOM。"""
    body = (
        "<table><tr><th>A</th><th>B</th></tr>"
        '<tr><td colspan="99999">x</td><td>2</td></tr></table>'
    )
    record = _records(body)[0]
    structure = record.evidence["_table_structure"]
    assert structure["row_columns"] <= 513, structure["row_columns"]
    assert any(item["check"] == "shape" for item in structure["structure_problems"])


# ── 分组归属 ──────────────────────────────────────────────────


def test_thead_row_is_the_header_even_without_th() -> None:
    """``thead`` 里的行是表头（哪怕全用 td 写）。"""
    body = (
        "<table><thead><tr><td>A</td><td>B</td></tr></thead>"
        "<tbody><tr><td>1</td><td>2</td></tr></tbody></table>"
    )
    records = _records(body)
    assert len(records) == 1, records
    assert records[0].data == {"A": "1", "B": "2"}
    assert records[0].evidence["_table_structure"]["header_detected"] is True


def test_tfoot_rows_are_exported_but_flagged() -> None:
    """★ tfoot 汇总行按数据行导出（不静默丢弃），并记一条可读问题。"""
    body = (
        "<table><thead><tr><th>A</th><th>B</th></tr></thead>"
        "<tbody><tr><td>1</td><td>2</td></tr></tbody>"
        "<tfoot><tr><td>合计</td><td>3</td></tr></tfoot></table>"
    )
    records = _records(body)
    assert len(records) == 2, "汇总行被静默丢弃了"
    assert records[1].data == {"A": "合计", "B": "3"}
    problems = records[1].evidence["_table_structure"]["structure_problems"]
    assert any(item["check"] == "shape" and "tfoot" in item["message"] for item in problems), problems


def test_multi_row_header_reports_ambiguity() -> None:
    """★ 多行表头只取第一行做列名，并**如实报告**多级表头语义不确定。"""
    body = (
        "<table><thead>"
        "<tr><th>A</th><th>B</th></tr><tr><th>A2</th><th>B2</th></tr>"
        "</thead><tbody><tr><td>1</td><td>2</td></tr></tbody></table>"
    )
    record = _records(body)[0]
    assert record.data == {"A": "1", "B": "2"}
    assert record.evidence["_table_structure"]["header_rows"] == 2


def test_row_header_th_inside_body_is_flagged() -> None:
    """数据行里出现 th（行内表头）时如实报告 —— 不猜它的语义。"""
    body = (
        "<table><thead><tr><th>A</th><th>B</th></tr></thead>"
        "<tbody><tr><th>行标题</th><td>1</td></tr></tbody></table>"
    )
    record = _records(body)[0]
    problems = record.evidence["_table_structure"]["structure_problems"]
    assert any(item["check"] == "header" and "行内表头" in item["message"] for item in problems), problems


# ── 列名 ──────────────────────────────────────────────────────


def test_duplicate_header_names_are_disambiguated_not_dropped() -> None:
    """★ 重名列**加序号区分**（不丢数据、不覆盖），并记问题。"""
    body = "<table><tr><th>金额</th><th>金额</th></tr><tr><td>1</td><td>2</td></tr></table>"
    record = _records(body)[0]
    assert record.data == {"金额": "1", "金额_2": "2"}, record.data
    assert any(item["check"] == "header" for item in record.evidence["_table_structure"]["structure_problems"])


def test_empty_header_cell_falls_back_to_position_and_reports() -> None:
    body = "<table><tr><th>A</th><th></th></tr><tr><td>1</td><td>2</td></tr></table>"
    record = _records(body)[0]
    assert record.data == {"A": "1", "column_2": "2"}
    assert any(item["check"] == "header" for item in record.evidence["_table_structure"]["structure_problems"])


# ── extract.fields 与网格 ─────────────────────────────────────


def test_fields_column_index_reads_the_expanded_grid() -> None:
    """★ `column: N` 索引**展开后**的网格 —— 有 colspan 时按源单元格数会指错列。"""
    body = (
        "<table><tr><th>A</th><th>B</th><th>C</th></tr>"
        '<tr><td colspan="2">merged</td><td>3</td></tr></table>'
    )
    record = _records(body, fields={"c": {"column": 2}})[0]
    assert record.data == {"c": "3"}, record.data


def test_fields_selector_still_reads_the_row() -> None:
    body = "<table><tr><th>A</th><th>B</th></tr><tr><td>1</td><td>2</td></tr></table>"
    record = _records(body, fields={"a": {"selector": "td:nth-child(1)"}})[0]
    assert record.data == {"a": "1"}


def test_row_count_reflects_emitted_records_not_source_rows() -> None:
    """★ 配了 fields 时行会被过滤 —— ``emitted_rows`` 必须是**实际产出**数。"""
    body = (
        "<table><tr><th>A</th><th>B</th></tr>"
        "<tr><td>x</td><td>1</td></tr>"
        "<tr><td>y</td><td></td></tr></table>"
    )
    records = _records(body, fields={"b": {"column": "B"}})
    assert len(records) == 1
    structure = records[0].evidence["_table_structure"]
    assert structure["data_rows"] == 2
    assert structure["emitted_rows"] == 1


def test_structure_evidence_is_json_serializable() -> None:
    """evidence 会被 ``json_text`` 落库 —— 不能含 DOM 节点。"""
    import json

    body = (
        "<table><thead><tr><th>A</th><th>B</th></tr></thead>"
        '<tbody><tr><td rowspan="2">x</td><td>1</td></tr><tr><td>2</td></tr></tbody></table>'
    )
    for record in _records(body):
        json.dumps(record.evidence, ensure_ascii=False, default=str)
