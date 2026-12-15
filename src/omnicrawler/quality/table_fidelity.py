"""表格结构保真度的二值判据（B4-2）。

## 为什么需要它

「置信度 0.8」不是用户能据以行动的判据 —— 分数低的时候用户不知道该去看什么。
表格抽取的失败形态却是**结构性的**、可以逐项二值判定的：

* 表头 5 列、数据行只有 3 个单元格 ⇒ 后两列缺失或整行错位；
* 源表格用了 colspan/rowspan ⇒ 网格展开后语义不确定；
* 某一列本来全是数字，突然出现一段文字 ⇒ 很可能就是错位。

本模块把四类检查写成**确定性**判据，每一项都给出「判定规则 + 一句用户看得懂的
``problems`` 文案」，并把「任一项不过」作为 ``review_required`` 的判据。
不需要模型、零新依赖、零许可风险。

## 四项判据

| 键 | 检查 | 判定规则 |
| --- | --- | --- |
| ``shape`` | 行数/列数与源一致 | :data:`_SHAPE_RULE` |
| ``header`` | 表头是否识别 | :data:`_HEADER_RULE` |
| ``cells`` | 单元格是否为空/跨列 | :data:`_CELLS_RULE` |
| ``numeric`` | 数值列是否可解析为数字 | :data:`_NUMERIC_RULE` |

## 判据纪律

* **保守优先**：任何不确定都标记复核，不猜。colspan/rowspan 只做**列对齐**展开，
  不做语义还原 —— 被覆盖的列在数据里留空，原始 span 记进 evidence。
* **不适用 ≠ 通过**：``numeric`` 在识别不出数值列时 ``assessed`` 为 False，
  不会被读成「已验证全部是数字」。
* **空集合不判绿**：``applicable=False``（这条记录不是表格行）时
  ``review_required`` 恒为 False —— 调用方不得把它当成「表格没问题」，
  必须与 ``applicable`` 一起读。

## 数据来源

判据只读 :class:`~omnicrawler.extraction.extractors.TableProcessor` 写进
``record.evidence["_table_structure"]`` 的**源结构事实**（含数值列的本行原值），
自己不解析 HTML —— 抽取侧与判定侧因此不会各写一套「什么算表头」。

★ 判据读的是**源表格的值**而不是 ``record.data``：配了 ``extract.fields`` 时
``data`` 的键被用户改过名，用它判「这一列是不是数值列」会永远判不出来。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .numeric_literal import is_numeric_literal

#: 数值列的判定阈值：该列非空值里可解析为数字的比例 ≥ 此值才视为「数值列」。
#:
#: 取 0.6 而不是 1.0：真实表格里数值列常夹一个「合计」「—」这类非数字，
#: 比例取 1.0 会让**整列**永远不被判为数值列，于是错位那一行反而逃过检查。
#: 取 0.6 的代价是「混合列」里少数非数字值会被标出来 —— 那是**标记复核**，
#: 不是拒绝数据，符合本模块的保守优先。
NUMERIC_COLUMN_RATIO = 0.6

#: 数值列判定的最小样本数：非空值少于它时不做判定（``assessed=False``）。
#:
#: 只有 1 个值时「可解析比例」只能是 0% 或 100%，拿它判「这是不是数值列」
#: 等于把单个单元格的形态当成列形态 —— 那是猜测。
NUMERIC_COLUMN_MIN_VALUES = 2

#: 一次问题文案里最多列举的列名个数（超出用「等 N 列」收尾）。
_PROBLEM_LIST_LIMIT = 5

_SHAPE_RULE = (
    "① 本行展开后的列数必须等于参照列数"
    "（有表头时是表头列数，无表头时是本表最宽行的列数）；"
    "② 本表实际产出的记录数必须等于源表格的数据行数；"
    "③ 展开过程不得触发列数上限截断。"
)
_HEADER_RULE = (
    "① 必须存在表头行（首行含 th 单元格或位于 thead 内）；"
    "② 表头只能有一行；"
    "③ 表头名不得为空、不得重复。"
)
_CELLS_RULE = (
    "① 本行不得有 colspan>1 或 rowspan>1 的源单元格；"
    "② 本行不得有文本为空的源单元格；"
    "③ 本行不得有被上方 rowspan 或本行 colspan 覆盖的列（源表格未提供独立值）；"
    "④ span 属性必须是合法正整数。"
)
_NUMERIC_RULE = (
    "对每个「数值列」（该列非空值 ≥2 个且其中 ≥60% 可解析为数字），"
    "本行该列的非空值必须可解析为数字。"
)


def is_numeric_text(value: Any) -> bool:
    """这个值能不能解析成数字。

    复用叶子模块 :mod:`omnicrawler.quality.numeric_literal`（同一个十进制判据，
    不另写一套正则），并额外放行**单个尾随百分号** —— 百分比列本来是数值列，
    若按「不是数字」处理，整列会被判成文本列，于是错位那一行反而逃过检查。

    ★ 刻意**不** import ``quality.quality``：那会与本模块构成 import 环。
    """
    if value is None or isinstance(value, bool):
        return False
    text = str(value).strip()
    if not text:
        return False
    if text[-1] in "%\uff05":
        text = text[:-1].strip()
    if not text:
        return False
    # U+2212 is a typographic minus, not a dash/missing-value marker.
    # Fold only a leading sign for this check, never mutate the archived cell.
    if text.startswith("−"):
        return is_numeric_literal("-" + text[1:])
    return is_numeric_literal(text, money=True)


def is_numeric_column(values: Sequence[Any]) -> bool:
    """这一列是不是「数值列」（判定规则见 :data:`_NUMERIC_RULE`）。"""
    filled = [str(item).strip() for item in values if item is not None and str(item).strip()]
    if len(filled) < NUMERIC_COLUMN_MIN_VALUES:
        return False
    parsed = sum(1 for item in filled if is_numeric_text(item))
    return parsed / len(filled) >= NUMERIC_COLUMN_RATIO


def _join_limited(names: Sequence[Any]) -> str:
    listed = [str(name) for name in names[:_PROBLEM_LIST_LIMIT]]
    text = "、".join(listed)
    if len(names) > _PROBLEM_LIST_LIMIT:
        text += f" 等 {len(names)} 列"
    return text


def _structure_problems(structure: Mapping[str, Any], check: str) -> list[str]:
    """抽取侧登记的、归属本项判据的结构问题（表头为空、span 非法、截断……）。"""
    messages: list[str] = []
    raw = structure.get("structure_problems")
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return messages
    for item in raw:
        if isinstance(item, Mapping) and str(item.get("check", "")) == check:
            message = str(item.get("message", "")).strip()
            if message:
                messages.append(message)
    return messages


def _check(problems: list[str], rule: str, *, assessed: bool = True) -> dict[str, Any]:
    return {"passed": not problems, "assessed": assessed, "rule": rule, "problems": problems}


def _check_shape(structure: Mapping[str, Any]) -> dict[str, Any]:
    problems: list[str] = []
    row_columns = int(structure.get("row_columns") or 0)
    # ★ 参照列数与它的说法必须一起取：无表头时拿「本表最宽行」当参照，
    #   文案却说「表头 N 列」会把用户引向不存在的东西。
    if structure.get("header_detected"):
        reference = int(structure.get("header_columns") or 0)
        reference_label = "表头"
    else:
        reference = int(structure.get("table_columns") or 0)
        reference_label = "本表最宽行"
    if reference and row_columns != reference:
        problems.append(
            f"列数与源不一致：本行展开后 {row_columns} 列，{reference_label} {reference} 列"
            " —— 多出的列缺失，或整行值错位到了错误的列"
        )
    data_rows = int(structure.get("data_rows") or 0)
    emitted_rows = int(structure.get("emitted_rows") or 0)
    if emitted_rows != data_rows:
        problems.append(
            f"行数与源不一致：源表格有 {data_rows} 个数据行，只抽出 {emitted_rows} 行"
            " —— 有行被丢弃，导出结果不完整"
        )
    problems.extend(_structure_problems(structure, "shape"))
    return _check(problems, _SHAPE_RULE)


def _check_header(structure: Mapping[str, Any]) -> dict[str, Any]:
    problems: list[str] = []
    if not structure.get("header_detected"):
        problems.append(
            "未识别到表头行（首行既没有 th 单元格也不在 thead 内）："
            "列名由位置推断（column_N），无法确认每一列代表什么"
        )
    else:
        header_rows = int(structure.get("header_rows") or 0)
        if header_rows > 1:
            problems.append(
                f"检测到 {header_rows} 行表头，只按第一行取列名 —— "
                "多行表头或行内表头的列语义无法确定"
            )
    problems.extend(_structure_problems(structure, "header"))
    return _check(problems, _HEADER_RULE)


def _check_cells(structure: Mapping[str, Any]) -> dict[str, Any]:
    problems: list[str] = []
    spanned = structure.get("spanned_cells")
    if isinstance(spanned, Sequence) and not isinstance(spanned, (str, bytes)) and spanned:
        described = "、".join(
            f"第 {item.get('column')} 列（colspan={item.get('colspan')}、rowspan={item.get('rowspan')}）"
            for item in spanned[:_PROBLEM_LIST_LIMIT]
            if isinstance(item, Mapping)
        )
        if len(spanned) > _PROBLEM_LIST_LIMIT:
            described += f" 等 {len(spanned)} 个"
        problems.append(
            f"本行有 {len(spanned)} 个跨列/跨行单元格（{described}）："
            "展开只修列对齐、不做语义还原，被覆盖的列留空，需人工确认各列含义"
        )
    covered = structure.get("covered_columns")
    if isinstance(covered, Sequence) and not isinstance(covered, (str, bytes)) and covered:
        problems.append(
            f"本行有 {len(covered)} 列没有自己的源单元格（{_join_limited(covered)}）："
            "它们被本行的 colspan 或上方行的 rowspan 覆盖，源表格未提供独立值"
        )
    empty = structure.get("empty_columns")
    if isinstance(empty, Sequence) and not isinstance(empty, (str, bytes)) and empty:
        problems.append(f"本行有 {len(empty)} 个空单元格（{_join_limited(empty)}）")
    problems.extend(_structure_problems(structure, "cells"))
    return _check(problems, _CELLS_RULE)


def _check_numeric(structure: Mapping[str, Any]) -> dict[str, Any]:
    """判「数值列的值是否可解析」。

    ★ 读 ``numeric_values``（抽取侧按**源列名**记的本行原值）而不是 ``record.data``：
      配了 ``extract.fields`` 时 data 的键被用户改过名，用它判会永远找不到列。
    """
    numeric_values = structure.get("numeric_values")
    if not isinstance(numeric_values, Mapping) or not numeric_values:
        return _check([], _NUMERIC_RULE, assessed=False)
    unparsable: list[str] = []
    for key, value in numeric_values.items():
        if value is None or not str(value).strip():
            continue  # 空值由 cells 判据负责，这里不重复报
        if not is_numeric_text(value):
            unparsable.append(f"{key}={value!r}")
    problems = (
        [
            "数值列出现无法解析为数字的值："
            + _join_limited(unparsable)
            + " —— 该列其余行可解析，这一行很可能是错位或合并单元格"
        ]
        if unparsable
        else []
    )
    return _check(problems, _NUMERIC_RULE)


def assess_table_fidelity(evidence: Any) -> dict[str, Any]:
    """对一条记录做表格结构保真度二值检查。

    Args:
        evidence: 记录的 ``evidence``（读其中的 ``_table_structure``）。

    Returns:
        ``{"applicable", "checks", "problems", "review_required"}``。
        ``applicable=False`` 表示这条记录不是表格行 —— 此时 ``review_required``
        恒为 False，**不代表「表格没问题」**，调用方必须与 ``applicable`` 一起读。
    """
    structure = evidence.get("_table_structure") if isinstance(evidence, Mapping) else None
    if not isinstance(structure, Mapping):
        return {"applicable": False, "checks": {}, "problems": [], "review_required": False}
    checks = {
        "shape": _check_shape(structure),
        "header": _check_header(structure),
        "cells": _check_cells(structure),
        "numeric": _check_numeric(structure),
    }
    # ★ 去重（保序）：同一条事实可能既由抽取侧登记、又由本模块自己判出来
    #   （例如「多行表头」），用户读两遍同样的文案只会更困惑。
    problems: list[str] = []
    for check in checks.values():
        for message in check["problems"]:
            if message not in problems:
                problems.append(message)
    return {
        "applicable": True,
        "checks": checks,
        "problems": problems,
        "review_required": any(not check["passed"] for check in checks.values()),
    }


__all__ = [
    "NUMERIC_COLUMN_MIN_VALUES",
    "NUMERIC_COLUMN_RATIO",
    "assess_table_fidelity",
    "is_numeric_column",
    "is_numeric_text",
]
