"""B4-2：表格结构保真度二值判据 —— 「列错位的表必须被标记 review_required」。

## 这组守卫守住什么

借鉴「视觉单元测试」的思路：把表格抽取的质量从**主观分数**变成**可断言的二值判据**。
四项检查各自给出判定规则与一条用户看得懂的文案：

| 键 | 检查 | 判定规则 |
| --- | --- | --- |
| ``shape`` | 行数/列数与源一致 | 本行展开列数 == 参照列数；产出记录数 == 源数据行数；无截断 |
| ``header`` | 表头是否识别 | 存在表头行；表头只一行；表头名不空不重 |
| ``cells`` | 单元格是否为空/跨列 | 无 colspan/rowspan>1；无空单元格；无被覆盖列；span 合法 |
| ``numeric`` | 数值列是否可解析 | 数值列（非空值 ≥2 且 ≥60% 可解析）本行非空值必须可解析 |

## 判据纪律

* **反向断言**：`test_column_misaligned_table_must_be_marked_for_review` 是本组的核心 ——
  把保真度判据从 `assess_record` 的 `review_required` 里摘掉，这条必须红
  （已实测，见交付报告）。
* **空集合不判绿**：`applicable=False` 时 `review_required` 恒为 False，但那是
  「这条记录不是表格行」，**不代表表格没问题** —— 单独有一条守卫钉住这个语义。
* **不适用 ≠ 通过**：`numeric` 判不出数值列时 `assessed=False`，不被读成「已验证」。
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

from omnicrawler.core.config import AppConfig
from omnicrawler.core.models import CrawlRequest, ExtractedRecord, FetchResult
from omnicrawler.extraction.extractors import TableProcessor
from omnicrawler.quality.quality import assess_record, assess_records
from omnicrawler.quality.table_fidelity import (
    NUMERIC_COLUMN_MIN_VALUES,
    assess_table_fidelity,
    is_numeric_column,
    is_numeric_text,
)


def _config(**extract: Any) -> AppConfig:
    root = Path(tempfile.mkdtemp())
    raw = {
        "project": {"name": "t"},
        "source": {"kind": "static_html", "seeds": ["https://example.org/"]},
        "extract": {"mode": "table", **extract},
    }
    return AppConfig(root / "c.yaml", root, raw, root / "work")


def _records(body: str, **extract: Any):
    request = CrawlRequest("https://example.org/")
    result = FetchResult(request, request.url, 200, {"content-type": "text/html"}, body.encode(), 0.1)
    return TableProcessor(_config(**extract)).process(result).records


def _fidelity(body: str, index: int = 0, **extract: Any) -> dict[str, Any]:
    return assess_table_fidelity(_records(body, **extract)[index].evidence)


# ── 核心：列错位必须被标记 ────────────────────────────────────

#: 表头 5 列、数据行只有 3 个单元格 —— 后两列缺失或整行错位。
#: 这是用户拿到表却看不出异常的典型形态。
_MISALIGNED = (
    "<table><tr><th>A</th><th>B</th><th>C</th><th>D</th><th>E</th></tr>"
    "<tr><td>1</td><td>2</td><td>3</td></tr>"
    "<tr><td>4</td><td>5</td><td>6</td></tr></table>"
)


def test_column_misaligned_table_must_be_marked_for_review() -> None:
    """★ 核心判据：列错位的表**必须**被标记 review_required。

    反向断言的目标：把 `table_fidelity_issues` 从 `assess_record` 的
    `review_required` 里摘掉，这条必须红。
    """
    records = _records(_MISALIGNED)
    assert len(records) == 2
    # 判据自身必须报出 shape 不通过（否则下面 review_required 为真也可能是别的理由）
    fidelity = assess_table_fidelity(records[0].evidence)
    assert fidelity["applicable"] is True
    assert fidelity["checks"]["shape"]["passed"] is False, fidelity["checks"]["shape"]
    assert any("列数与源不一致" in problem for problem in fidelity["problems"]), fidelity["problems"]

    # 关键：走真实的质量评估入口（不是直接调判据）也必须进复核。
    # 字段规则刻意全空且 threshold=0、review_low_confidence=False ——
    # 把「缺必填 / 校验错 / 证据不足 / 低分」四条其它进复核的理由全部排除，
    # 于是 review_required 为真**只可能**来自表格保真度。
    for record in records:
        quality = assess_record(
            record, {"A": {}, "B": {}, "C": {}}, 0.0,
            review_policy="contract", review_low_confidence=False,
        )
        assert quality["review_required"] is True, (
            "列错位的表没有被标记复核 —— 保真度判据没有接进 review_required"
        )


def test_clean_table_is_not_marked_for_review() -> None:
    """★ 反向边界：结构完整的表**不该**被误标（否则判据只会制造噪音）。"""
    body = (
        "<table><thead><tr><th>公司</th><th>金额</th><th>日期</th></tr></thead>"
        "<tbody>"
        "<tr><td>甲</td><td>1,200,000</td><td>2024-03-01</td></tr>"
        "<tr><td>乙</td><td>800,000</td><td>2024-04-02</td></tr>"
        "</tbody></table>"
    )
    for record in _records(body):
        quality = assess_record(
            record, {"公司": {}, "金额": {}, "日期": {}}, 0.0,
            review_policy="contract", review_low_confidence=False,
        )
        assert quality["review_required"] is False, quality["table_fidelity"]["problems"]
        assert all(check["passed"] for check in quality["table_fidelity"]["checks"].values())


def test_batch_path_marks_misaligned_rows() -> None:
    """批量入口（流水线实际走的那条）也必须标记 —— 单条修对不算数。"""
    records = _records(_MISALIGNED)
    summary = assess_records(
        records, {"A": {}, "B": {}, "C": {}}, 0.0,
        review_policy="contract", review_low_confidence=False,
    )
    assert summary["review_required"] == 2, summary


# ── 四项判据各自的判定规则 ────────────────────────────────────


def test_shape_reports_row_count_mismatch() -> None:
    """shape 判据②：产出记录数 != 源数据行数 ⇒ 报「有行被丢弃」。"""
    body = (
        "<table><tr><th>A</th><th>B</th></tr>"
        "<tr><td>x</td><td>1</td></tr>"
        "<tr><td>y</td><td></td></tr></table>"
    )
    fidelity = _fidelity(body, fields={"b": {"column": "B"}})
    assert fidelity["checks"]["shape"]["passed"] is False
    assert any("行数与源不一致" in problem for problem in fidelity["checks"]["shape"]["problems"])


def test_shape_reports_truncation() -> None:
    """shape 判据③：展开触发列数上限 ⇒ 报截断（不静默产出超宽行）。"""
    body = (
        "<table><tr><th>A</th><th>B</th></tr>"
        '<tr><td colspan="99999">x</td><td>2</td></tr></table>'
    )
    shape = _fidelity(body)["checks"]["shape"]
    assert shape["passed"] is False
    assert any("截断" in problem for problem in shape["problems"]), shape["problems"]


def test_header_reports_missing_header_row() -> None:
    """header 判据①：首行既无 th 也不在 thead 内 ⇒ 报「列名由位置推断」。"""
    header = _fidelity("<table><tr><td>1</td><td>2</td></tr></table>")["checks"]["header"]
    assert header["passed"] is False
    assert any("未识别到表头行" in problem for problem in header["problems"]), header["problems"]


def test_header_reports_multiple_header_rows() -> None:
    """header 判据②：表头多行 ⇒ 报「多级表头语义无法确定」。"""
    body = (
        "<table><thead><tr><th>A</th><th>B</th></tr><tr><th>A2</th><th>B2</th></tr></thead>"
        "<tbody><tr><td>1</td><td>2</td></tr></tbody></table>"
    )
    header = _fidelity(body)["checks"]["header"]
    assert header["passed"] is False
    assert any("行表头" in problem for problem in header["problems"]), header["problems"]


def test_header_reports_duplicate_and_empty_names() -> None:
    """header 判据③：表头名重复 / 为空 ⇒ 报出来。"""
    duplicate = _fidelity(
        "<table><tr><th>金额</th><th>金额</th></tr><tr><td>1</td><td>2</td></tr></table>"
    )["checks"]["header"]
    assert duplicate["passed"] is False
    assert any("重复" in problem for problem in duplicate["problems"]), duplicate["problems"]

    blank = _fidelity(
        "<table><tr><th>A</th><th></th></tr><tr><td>1</td><td>2</td></tr></table>"
    )["checks"]["header"]
    assert blank["passed"] is False
    assert any("为空" in problem for problem in blank["problems"]), blank["problems"]


def test_cells_reports_colspan_and_covered_columns() -> None:
    """cells 判据①②③：跨列单元格 + 被覆盖的列 + 空单元格都要报。"""
    body = (
        "<table><tr><th>A</th><th>B</th><th>C</th></tr>"
        '<tr><td colspan="2">merged</td><td></td></tr></table>'
    )
    cells = _fidelity(body)["checks"]["cells"]
    assert cells["passed"] is False
    joined = " ".join(cells["problems"])
    assert "跨列" in joined, cells["problems"]
    assert "没有自己的源单元格" in joined, cells["problems"]
    assert "空单元格" in joined, cells["problems"]


def test_cells_reports_invalid_span() -> None:
    """cells 判据④：非法 span 按 1 处理并报出来（不猜）。"""
    for value in ("abc", "0", "-2"):
        body = (
            "<table><tr><th>A</th><th>B</th></tr>"
            f'<tr><td colspan="{value}">x</td><td>2</td></tr></table>'
        )
        cells = _fidelity(body)["checks"]["cells"]
        assert cells["passed"] is False, value
        assert any("colspan" in problem for problem in cells["problems"]), (value, cells["problems"])


def test_numeric_reports_unparsable_value_in_a_numeric_column() -> None:
    """numeric 判据：数值列里出现非数字 ⇒ 报「很可能是错位或合并单元格」。"""
    body = (
        "<table><tr><th>名称</th><th>金额</th></tr>"
        "<tr><td>甲</td><td>100</td></tr>"
        "<tr><td>乙</td><td>200</td></tr>"
        "<tr><td>丙</td><td>合计</td></tr></table>"
    )
    assert _fidelity(body, 0)["checks"]["numeric"]["passed"] is True
    broken = _fidelity(body, 2)["checks"]["numeric"]
    assert broken["assessed"] is True
    assert broken["passed"] is False
    assert any("合计" in problem for problem in broken["problems"]), broken["problems"]


def test_numeric_reads_source_columns_not_renamed_data_keys() -> None:
    """★ 判据必须读**源列名**的值 —— 配了 extract.fields 时 data 的键被改名。"""
    body = (
        "<table><tr><th>名称</th><th>金额</th></tr>"
        "<tr><td>甲</td><td>100</td></tr>"
        "<tr><td>乙</td><td>200</td></tr>"
        "<tr><td>丙</td><td>合计</td></tr></table>"
    )
    records = _records(body, fields={"company": {"column": "名称"}, "amount": {"column": "金额"}})
    assert records[2].data == {"company": "丙", "amount": "合计"}
    numeric = assess_table_fidelity(records[2].evidence)["checks"]["numeric"]
    assert numeric["assessed"] is True, "改名后判据读不到列，数值列检查整体失效"
    assert numeric["passed"] is False, numeric["problems"]


def test_numeric_is_not_assessed_when_no_numeric_column_exists() -> None:
    """★ 不适用 ≠ 通过：识别不出数值列时 ``assessed`` 为 False，不被读成「已验证」。"""
    body = "<table><tr><th>A</th><th>B</th></tr><tr><td>x</td><td>y</td></tr></table>"
    numeric = _fidelity(body)["checks"]["numeric"]
    assert numeric["passed"] is True
    assert numeric["assessed"] is False


# ── 判据纪律 ──────────────────────────────────────────────────


def test_non_table_record_is_not_applicable_and_never_marked() -> None:
    """★ 空集合不判绿：非表格记录 ``applicable=False``、``review_required`` 恒 False ——
    但那**不代表表格没问题**，调用方必须与 ``applicable`` 一起读。"""
    record = ExtractedRecord("https://example.org/", "item", {"title": "A"})
    fidelity = assess_table_fidelity(record.evidence)
    assert fidelity["applicable"] is False
    assert fidelity["review_required"] is False
    assert fidelity["checks"] == {}

    # 非表格记录不因本判据进复核（其它判据照旧生效）。
    quality = assess_record(record, {"title": {}}, 0.0, review_policy="contract", review_low_confidence=False)
    assert quality["review_required"] is False
    assert quality["table_fidelity"]["applicable"] is False


def test_every_check_carries_an_explainable_rule_and_problems() -> None:
    """★ 可解释性：每项判据都带判定规则（rule）与用户看得懂的问题文案。"""
    fidelity = _fidelity(_MISALIGNED)
    assert set(fidelity["checks"]) == {"shape", "header", "cells", "numeric"}
    for name, check in fidelity["checks"].items():
        assert isinstance(check["rule"], str) and check["rule"], name
        assert isinstance(check["problems"], list), name
        assert isinstance(check["passed"], bool), name
        assert isinstance(check["assessed"], bool), name
    # 有问题时 problems 非空，且每条都是完整的中文句子（不是标签或代码）。
    assert fidelity["problems"]
    for problem in fidelity["problems"]:
        assert len(problem) > 10, problem


def test_problem_messages_are_deduplicated() -> None:
    """同一条事实只报一次 —— 用户读到两条近义的话只会更困惑。"""
    body = (
        "<table><thead><tr><th>A</th><th>B</th></tr><tr><th>A2</th><th>B2</th></tr></thead>"
        "<tbody><tr><td>1</td><td>2</td></tr></tbody></table>"
    )
    problems = _fidelity(body)["problems"]
    assert len(problems) == len(set(problems)), problems


def test_numeric_column_detection_thresholds() -> None:
    """数值列判定规则：非空值 ≥2 且其中 ≥60% 可解析。"""
    assert is_numeric_column(["1", "2", "3"]) is True
    assert is_numeric_column(["1", "2", "合计"]) is True, "2/3 ≥ 60% ⇒ 仍是数值列"
    assert is_numeric_column(["1", "合计", "N/A"]) is False
    assert is_numeric_column(["1"]) is False, "样本不足不做判定"
    assert NUMERIC_COLUMN_MIN_VALUES == 2


def test_numeric_text_accepts_money_and_percent_but_not_dates_or_text() -> None:
    """数字判据复用 ``_numeric_value``（同一个十进制判据），并放行单个尾随百分号。"""
    for value in ("100", "1,200,000", "¥1,200", "-3.5", "1.5e3", "50%", "50％", "+5", "-.5",
                  "−0.3", "−1,200.5", "−.5%", "−3％"):
        assert is_numeric_text(value) is True, value
    for value in ("abc", "", "  ", "2024-03-01", "N/A", "12,99", "1.2.3", "NaN", None, True, "1 234",
                  "—", "–1", "−", "1−2", "−−2", "− 3", "−3%%", "−¥1"):
        assert is_numeric_text(value) is False, value


def test_prior_table_fidelity_problem_is_not_overwritten() -> None:
    """★ 前置阶段判过的结构问题不能被本次「表格看起来没问题」覆盖。"""
    record = ExtractedRecord("https://example.org/", "html_table_row", {"A": "1"}, {
        "_table_structure": {"header_detected": True, "header_columns": 1, "row_columns": 1,
                             "table_columns": 1, "data_rows": 1, "emitted_rows": 1},
        "_quality": {"table_fidelity": {
            "applicable": True, "review_required": True,
            "problems": ["上一轮发现的结构问题"],
        }},
    })
    assess_records([record], {"A": {}}, 0.0, review_policy="contract", review_low_confidence=False)
    quality = record.evidence["_quality"]
    assert quality["review_required"] is True, "前置阶段标过的问题被本次覆盖了"
    assert "上一轮发现的结构问题" in quality["table_fidelity"]["problems"]
