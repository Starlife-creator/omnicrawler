"""B-2 值级数据变换（services/data_transform.py + commands/transform.py）测试。

覆盖：--map 解析、--transform-steps 值级翻译（含非法算子/缺参报错）、
transform_records（追加 _parsed 列、原列保留、求值失败容错）、
transform_file（CSV→JSONL 端到端、max_records、dry-run 不写、preview）、
CLI execute 安全门（默认不写，--confirm 才写）。
"""

from __future__ import annotations

import csv as _csv_module
import json
import tempfile
import unittest
from pathlib import Path

import pytest

from omnicrawler.commands.transform import execute as transform_cli
from omnicrawler.services.data_transform import (
    MapSpec,
    build_specs,
    parse_map,
    transform_file,
    transform_records,
    translate_steps,
)


def _csv(path: Path, rows: list[tuple[str, str]]) -> Path:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = _csv_module.writer(handle)
        writer.writerow(["price", "title"])
        for a, b in rows:
            writer.writerow([a, b])
    return path


def _read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# ── parse_map / build_specs ──────────────────────────────────


def test_parse_map_basic() -> None:
    spec = parse_map("price = parse_money(price)")
    assert spec.column == "price"
    assert spec.expression == "parse_money(price)"
    assert spec.output_column == "price_parsed"


def test_parse_map_rejects_malformed() -> None:
    with pytest.raises(ValueError, match="格式"):
        parse_map("no-equals")
    with pytest.raises(ValueError, match="目标列名"):
        parse_map("  = trim(x)")
    with pytest.raises(ValueError, match="表达式"):
        parse_map("x =   ")


def test_build_specs_requires_at_least_one_mapping() -> None:
    with pytest.raises(ValueError, match="至少一个"):
        build_specs()


def test_build_specs_merges_maps_and_steps() -> None:
    steps = json.dumps([
        {"type": "trim", "field": "title"},
        {"type": "parse_money", "field": "price", "options": {"unit": "元"}},
        {"type": "regex_extract", "field": "code", "options": {"pattern": r"#(\d+)"}},
        {"type": "coalesce", "field": "a", "options": {"fields": ["b", "c"]}},
    ])
    specs = build_specs(["tag = trim(tag)"], transform_steps=steps)
    assert [s.column for s in specs] == ["tag", "title", "price", "code", "a"]
    assert specs[1].expression == 'trim("title")'
    assert specs[2].expression == 'parse_money("price", "元")'
    assert "regex_extract" in specs[3].expression and '"code"' in specs[3].expression
    assert specs[4].expression == 'coalesce("a", "b", "c")'


def test_translate_steps_rejects_non_value_ops() -> None:
    with pytest.raises(ValueError, match="不是值级算子"):
        translate_steps([{"type": "dedupe", "field": "url"}])


def test_translate_steps_requires_field_and_pattern() -> None:
    with pytest.raises(ValueError, match="缺少 field"):
        translate_steps([{"type": "trim"}])
    with pytest.raises(ValueError, match="pattern"):
        translate_steps([{"type": "regex_extract", "field": "x"}])


# ── transform_records ────────────────────────────────────────


def test_transform_records_appends_parsed_columns() -> None:
    records = [{"price": "¥1,299 元", "title": "  A  "}]
    specs = [MapSpec("price", "parse_money(price)"), MapSpec("title", "trim(title)")]
    new, stats = transform_records(records, specs)
    assert new[0]["price"] == "¥1,299 元"  # 原列永不改写
    assert new[0]["price_parsed"] == "1299"
    assert new[0]["title_parsed"] == "A"
    assert stats.columns_added == ("price_parsed", "title_parsed")
    assert stats.rows == 1
    assert stats.eval_failures == 0


def test_transform_records_keeps_original_column_untouched() -> None:
    records = [{"price": "¥20"}]
    specs = [MapSpec("price", "concat(price, '_x')")]
    new, _ = transform_records(records, specs)
    assert new[0]["price"] == "¥20"
    assert new[0]["price_parsed"] == "¥20_x"


def test_late_collision_with_null_source_column_precedes_any_in_place_mutation() -> None:
    records = [{"price": 2}, {"price": 3, "price_parsed": None}]
    with pytest.raises(ValueError, match="price_parsed"):
        transform_records(records, [MapSpec("price", "price * 10")], batch_size=1)
    assert records == [{"price": 2}, {"price": 3, "price_parsed": None}]


def test_transform_records_failure_writes_none_and_counts() -> None:
    records = [{"x": "1"}]
    specs = [MapSpec("x", "missing_fn(x)")]  # 未允许函数 → safe_eval 拒绝
    new, stats = transform_records(records, specs)
    assert new[0]["x_parsed"] is None
    assert stats.eval_failures == 1
    assert stats.failure_samples


# ── transform_file ───────────────────────────────────────────


def test_transform_file_csv_to_jsonl(tmp_path: Path) -> None:
    src = _csv(tmp_path / "in.csv", [("¥1,299 元", "A"), ("¥20", "B")])
    dst = tmp_path / "out.jsonl"
    result = transform_file(src, dst, [MapSpec("price", "parse_money(price)")])
    assert result["written"] is True
    assert result["rows"] == 2
    rows = _read_jsonl(dst)
    assert rows[0]["price"] == "¥1,299 元"
    assert rows[0]["price_parsed"] == "1299"
    assert rows[1]["price_parsed"] == "20"


def test_transform_file_dry_run_writes_nothing(tmp_path: Path) -> None:
    src = _csv(tmp_path / "in.csv", [("¥1", "A")])
    result = transform_file(src, None, [MapSpec("price", "parse_money(price)")])
    assert result["written"] is False
    assert result["output"] is None
    assert result["rows"] == 1


def test_transform_file_max_records(tmp_path: Path) -> None:
    src = _csv(tmp_path / "in.csv", [("¥1", "A"), ("¥2", "B"), ("¥3", "C")])
    dst = tmp_path / "out.jsonl"
    result = transform_file(src, dst, [MapSpec("price", "parse_money(price)")], max_records=2)
    assert result["rows"] == 2
    assert len(_read_jsonl(dst)) == 2


def test_transform_file_preview_limited_columns(tmp_path: Path) -> None:
    src = _csv(tmp_path / "in.csv", [("¥1", "A")])
    result = transform_file(
        src, None, [MapSpec("price", "parse_money(price)")], preview_limit=1,
    )
    assert len(result["preview"]) == 1
    assert set(result["preview"][0]) == {"price", "price_parsed"}


def test_transform_file_missing_source(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        transform_file(tmp_path / "nope.csv", None, [MapSpec("x", "trim(x)")])


# ── commands.transform 安全门 ────────────────────────────────


class TransformCliTest(unittest.TestCase):
    def test_default_is_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            temp = Path(temp)
            src = _csv(temp / "in.csv", [("¥1", "A")])
            result = transform_cli(str(src), str(temp / "out.jsonl"), maps=["price = parse_money(price)"])
            self.assertEqual(result["mode"], "dry-run")
            self.assertFalse((temp / "out.jsonl").exists())
            self.assertIn("note", result)

    def test_confirm_writes_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            temp = Path(temp)
            src = _csv(temp / "in.csv", [("¥1", "A")])
            dst = temp / "out.jsonl"
            result = transform_cli(str(src), str(dst), maps=["price = parse_money(price)"], confirm=True)
            self.assertEqual(result["mode"], "write")
            self.assertTrue(dst.exists())
            self.assertEqual(result["written"], True)

    def test_dry_run_beats_confirm(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            temp = Path(temp)
            src = _csv(temp / "in.csv", [("¥1", "A")])
            dst = temp / "out.jsonl"
            result = transform_cli(str(src), str(dst), maps=["x = trim(x)"], dry_run=True, confirm=True)
            self.assertEqual(result["mode"], "dry-run")
            self.assertFalse(dst.exists())

    def test_confirm_requires_target(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            src = _csv(Path(temp) / "in.csv", [("¥1", "A")])
            with self.assertRaises(ValueError, msg="目标文件"):
                transform_cli(str(src), None, maps=["x = trim(x)"], confirm=True)

    def test_no_maps_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            src = _csv(Path(temp) / "in.csv", [("¥1", "A")])
            with self.assertRaises(ValueError):
                transform_cli(str(src), None)


# ── 走查 R2.2：表达式"跑了但没改变值"必须可见 ──────────────────────────────


class IneffectiveTransformVisibilityTest(unittest.TestCase):
    """`parse_money` 这类函数的契约是「无法解析则**返回原值**」——既不算异常，
    也不计入 `eval_failures`。只看 `eval_failures` 会得到 0，用户以为清洗生效了。

    实测（0.13.0，2026-09-18 走查 R2.2）：`--map '价格数字 = parse_money(内容_p)'`
    对 `£51.77` 输出 `£51.77`（值没变），而 `eval_failures: 0`。
    """

    def test_unparsable_values_are_reported_not_silent(self) -> None:
        records = [{"内容_p": "约51.77"}, {"内容_p": "面议"}]
        _, stats = transform_records(records, [MapSpec("价格数字", "parse_money(内容_p)")])
        self.assertEqual(stats.eval_failures, 0, "这不是异常路径 —— 正是它静默的原因")
        self.assertEqual(stats.ineffective_cells, 2)
        self.assertEqual(stats.ineffective_columns, ("价格数字_parsed",))
        self.assertTrue(stats.fully_ineffective)

    def test_effective_transform_is_not_flagged(self) -> None:
        records = [{"内容_p": "£51.77"}, {"内容_p": "£53.74"}]
        _, stats = transform_records(records, [MapSpec("价格数字", "parse_money(内容_p)")])
        self.assertEqual(records[0]["价格数字_parsed"], "51.77")
        self.assertEqual(stats.ineffective_cells, 0)
        self.assertEqual(stats.ineffective_columns, ())
        self.assertFalse(stats.fully_ineffective)

    def test_partially_effective_transform_is_not_a_full_alarm(self) -> None:
        """部分行没变是正常的（例如个别单元格本就无法解析）——不当作"整体无效"。"""
        records = [{"内容_p": "£51.77"}, {"内容_p": "面议"}]
        _, stats = transform_records(records, [MapSpec("价格数字", "parse_money(内容_p)")])
        self.assertEqual(stats.ineffective_cells, 1)
        self.assertFalse(stats.fully_ineffective)

    def test_cli_surfaces_the_notice(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            src = _csv(Path(temp) / "in.csv", [("面议", "A")])
            result = transform_cli(str(src), None, maps=["价格数字 = parse_money(price)"])
            self.assertIn("notice_ineffective", result)
            self.assertIn("没有生效", result["notice_ineffective"])
            self.assertEqual(result["ineffective_columns"], ["价格数字_parsed"])


def test_transform_records_is_in_place_and_documents_it() -> None:
    """契约：**就地修改**并返回同一个列表对象，而不是返回副本。

    为什么要钉这条：函数叫 `transform_records`，而文档曾只写「原列永不修改」，
    读起来像是「不改动记录」。2026-11-24 实测确认传入的 dict 会被追加
    `_parsed` 键，且既有用例（`_, stats = ...` 之后直接读 `records[0]`）
    就依赖这一点。

    本用例把两个方向都钉住：

    * 就地：`out is records`，且入参 dict 确实被加了键；
    * 但**原列的值确实没变** —— 这才是「原列永不修改」的真正含义。

    若将来改成返回副本，这条会红：改的人必须同时改掉依赖就地语义的既有用例，
    并更新文档，而不是悄悄改掉一个被公开依赖的行为。
    """
    records = [{"price": "¥20"}]
    specs = [MapSpec("price", "concat(price, '_x')")]
    out, _stats = transform_records(records, specs)

    assert out is records, "契约是就地修改：返回的必须是同一个列表对象"
    assert records[0]["price_parsed"] == "¥20_x", "入参 dict 应被追加新键"
    assert records[0]["price"] == "¥20", "原列的值不得被改写"


def test_transform_records_two_specs_sharing_a_lhs_do_not_chain() -> None:
    """同名 spec 叠加时，第二步读到的仍是**原列**（写的是 `_parsed`，读的是原列）。

    这条记录就地语义的**代价**：两个 spec 用同一个 `lhs` 时，第二步不会看到第一步
    的结果。这是可接受的，但必须是**已知**的 —— 若将来有人把结果写回原列，
    这条会立刻红。
    """
    records = [{"x": "1"}]
    out, _stats = transform_records(
        records, [MapSpec("x", "concat(x, 'a')"), MapSpec("x", "concat(x, 'b')")]
    )
    assert out[0]["x_parsed"] == "1b", out[0]
    assert out[0]["x"] == "1", "原列不得被覆盖"

if __name__ == "__main__":  # pragma: no cover
    unittest.main()
