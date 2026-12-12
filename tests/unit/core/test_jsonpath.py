"""JSONPath 子集引擎与在线验证（core/jsonpath.py）单元测试。

覆盖：compile_path 合法/非法语法、json_path 求值、与提取引擎等价性、
validate（样本 JSON 字符串、无效样本、匹配数与截断）。
"""

from __future__ import annotations

import pytest

from omnicrawler.core.jsonpath import (
    JsonPathSyntaxError,
    compile_path,
    describe_syntax,
    json_path,
    validate,
)

SAMPLE = {
    "data": {
        "items": [
            {"title": "文章一", "price": "12.5"},
            {"title": "文章二", "price": "30"},
            {"title": "文章三", "price": "9.9"},
        ]
    },
    "count": 3,
}


# ── compile_path 合法 ───────────────────────────────────────────


def test_compile_valid_paths() -> None:
    assert compile_path("$") == ()
    assert compile_path("") == ()
    assert compile_path("$.data") == ("data",)
    assert compile_path("data.items[*]") == ("data", "items", "*")
    assert compile_path("$.a.b[0]") == ("a", "b", "0")
    assert compile_path("$[0]") == ("0",)
    assert compile_path("links.next.href") == ("links", "next", "href")


# ── compile_path 非法语法（明确报错，区别于引擎静默失败）─────────


def test_compile_rejects_recursive_search() -> None:
    with pytest.raises(JsonPathSyntaxError, match="递归搜索"):
        compile_path("$..author")
    with pytest.raises(JsonPathSyntaxError, match="递归搜索"):
        compile_path("$.a..b")


def test_compile_rejects_filter_expression() -> None:
    """过滤条件仍未实现（与 `..` 同列）。"""
    with pytest.raises(JsonPathSyntaxError, match="过滤条件"):
        compile_path("$.items[?(@.price<100)]")


def test_compile_accepts_slices_and_quoted_keys() -> None:
    """★ 2026-12-11：切片与引号键已实现，不再报错。

    此前这里断言 `compile_path("$.list[0:10]")` 与 `$.a['key']` 都必须抛
    `JsonPathSyntaxError`。实现落地后它们成为合法语法，故改为正向断言 ——
    同时保留「阶跃缺失会静默切错」的边界（见下面 `[abc]` 那条）。
    """
    assert compile_path("$.list[0:10]") == ("list", "0:10")
    assert compile_path("$.list[:2]") == ("list", ":2")
    assert compile_path("$.list[::2]") == ("list", "::2")
    assert compile_path("$.a['key']") == ("a", "key")
    assert compile_path("$['a.b']") == ("a.b",)
    assert compile_path('$.a["k k"]') == ("a", "k k")


def test_compile_rejects_unclosed_and_unexpected_brackets() -> None:
    with pytest.raises(JsonPathSyntaxError, match="未闭合"):
        compile_path("$.a[0")
    with pytest.raises(JsonPathSyntaxError, match="无法识别"):
        compile_path("$.a[abc]")
    with pytest.raises(JsonPathSyntaxError, match="意外的 ']'"):
        compile_path("$.a]")


def test_compile_rejects_trailing_dot() -> None:
    with pytest.raises(JsonPathSyntaxError, match="'.' 结尾"):
        compile_path("$.a.")


# ── json_path 求值 ──────────────────────────────────────────────


def test_json_path_navigation() -> None:
    assert json_path(SAMPLE, "$.data.items[0].title") == ["文章一"]
    assert json_path(SAMPLE, "$.data.items[*].title") == ["文章一", "文章二", "文章三"]
    assert json_path(SAMPLE, "$.count") == [3]
    assert json_path(SAMPLE, "$") == [SAMPLE]
    assert json_path(SAMPLE, "") == [SAMPLE]


def test_json_path_numeric_key_on_dict() -> None:
    # 数字串 token：list 按索引，dict 按数字键（与提取引擎一致）
    assert json_path({"0": "zero", "1": "one"}, "0") == ["zero"]


def test_json_path_no_match_returns_empty() -> None:
    assert json_path(SAMPLE, "$.missing") == []
    assert json_path(SAMPLE, "$.data.items[9]") == []


# ── 与提取引擎等价性（防双实现漂移）────────────────────────────


def test_equivalence_with_extract_engine() -> None:
    from omnicrawler.extraction.extractors import json_path as engine_json_path

    paths = ["$", "$.data", "$.count", "data.items[*].title", "$.data.items[0]", "$.missing"]
    for path in paths:
        assert json_path(SAMPLE, path) == engine_json_path(SAMPLE, path), f"路径不一致: {path}"


# ── validate 在线验证 ───────────────────────────────────────────


def test_validate_syntax_only() -> None:
    result = validate("$.data.items[*].title")
    assert result.ok is True
    assert result.matches is None
    assert result.sample_values == []


def test_validate_syntax_error() -> None:
    result = validate("$..author")
    assert result.ok is False
    assert "递归搜索" in result.error


def test_validate_with_json_string_sample() -> None:
    import json as _json

    result = validate("$.data.items[*].title", _json.dumps(SAMPLE, ensure_ascii=False))
    assert result.ok is True
    assert result.matches == 3
    assert result.sample_values == ["文章一", "文章二", "文章三"]


def test_validate_with_invalid_sample() -> None:
    result = validate("$.data", "{not valid json")
    assert result.ok is False
    assert "JSON 样本无法解析" in result.error


def test_validate_max_samples_truncation() -> None:
    result = validate("$.data.items[*]", SAMPLE, max_samples=2)
    assert result.ok is True
    assert result.matches == 3
    assert len(result.sample_values) == 2


def test_describe_syntax_is_nonempty() -> None:
    assert "支持语法" in describe_syntax()

# ── 与引擎求值一致性（2026-12-11 补）──────────────────────────
#
# `core/jsonpath.py` 是「在线验证」用的求值器，`extraction/extractors.py` 是
# 真正的提取引擎。两者若不一致，用户会看到「验证通过、提取为空」。
# 2026-12-11 发现切片正是这种情形：引擎支持、校验器静默返回空。
# 现在两边共用 `split_path()`，下面两条用例把结果一致性钉死。


def test_evaluation_matches_extraction_engine() -> None:
    "★ 同一份样本、同一批路径，两个求值器必须给出逐字相同的结果。"
    from omnicrawler.extraction.extractors import json_path as engine_path

    payload = {
        "data": {"items": [{"t": 1}, {"t": 2}]},
        "rows": [0, 1, 2, 3, 4],
        "a.b": {"x": 9},
    }
    paths = (
        "$.data.items[*].t",
        "$.data.items[0].t",
        "$.rows",
        "$.rows[1:3]",
        "$.rows[-2:]",
        "$.rows[::2]",
        "$.rows[:]",
        "$['a.b'].x",
        "$['a.b']",
        "$.missing",
    )
    for path in paths:
        assert json_path(payload, path) == engine_path(payload, path), path


def test_slice_and_quoted_key_have_no_silent_divergence() -> None:
    "★ 点名的两条：切片与引号键 —— 修复前校验器返回空、引擎返回数据。"
    from omnicrawler.extraction.extractors import json_path as engine_path

    payload = {"rows": [1, 2, 3], "a.b": 7}
    slice_path = "$.rows[1:]"
    quoted_path = "$['a.b']"
    assert json_path(payload, slice_path) == [2, 3]
    assert engine_path(payload, slice_path) == [2, 3]
    assert json_path(payload, quoted_path) == [7]
    assert engine_path(payload, quoted_path) == [7]
# ── 维护者审查（2026-12-12）：分词边界 ──────────────────────────────
#
# 这批用例守的是「同一个 split_path 既给引擎、也给校验器」之后最容易退化的边界：
# 解析器一旦改窄，引号键里的 `..`/`]`/`[` 会重新变成语法错误；
# 解析器一旦改宽，`$.a]` 又会回到「原地打转」。


def test_stray_closing_bracket_raises_instead_of_looping() -> None:
    """★ `$.a]` 必须在三处**立刻**报错（此前 split_path 会在 `]` 上死循环）。"""
    import omnicrawler.core.json_path_syntax as syntax

    for path in ("$.a]", "$.rows[0]]", "$.a[0]b]", "$.a[["):
        with pytest.raises(ValueError) as engine_exc:
            json_path({"a": 1, "rows": [1]}, path)
        with pytest.raises(JsonPathSyntaxError) as compile_exc:
            compile_path(path)
        with pytest.raises(ValueError):
            syntax.split_path(path)
        assert "方括号" in str(engine_exc.value), path
        assert str(compile_exc.value) == str(engine_exc.value)
    assert validate("$.a]").ok is False


def test_quoted_key_may_contain_syntax_like_characters() -> None:
    """★ 引号键是**字面量**：里面的 `..`、`]`、`[`、`[?(` 都不是语法。"""
    payload = {"a..b": 1, "a]b": 2, "a[b": 3, "a[?(x": 4, "a.b": 5}
    for key, expected in (("a..b", 1), ("a]b", 2), ("a[b", 3), ("a[?(x", 4), ("a.b", 5)):
        path = f"$['{key}']"
        assert json_path(payload, path) == [expected], path
        assert compile_path(path) == (key,), path


def test_slice_step_zero_is_a_syntax_error_everywhere() -> None:
    """★ `[::0]` 之前是裸 ValueError，绕过了 validate()；现在统一成语法错误。"""
    with pytest.raises(JsonPathSyntaxError, match="步长"):
        compile_path("$.rows[::0]")
    with pytest.raises(ValueError, match="步长"):
        json_path({"rows": [1, 2]}, "$.rows[::0]")
    result = validate("$.rows[::0]")
    assert result.ok is False
    assert "步长" in result.error


def test_surrounding_whitespace_is_rejected() -> None:
    """★ 路径按原样求值，首尾空白会让 `.a` 变成 ` a `，必须报错而不是猜。"""
    for path in (" $.a", "$.a ", " $.a "):
        with pytest.raises(JsonPathSyntaxError, match="空白"):
            compile_path(path)
    # 键名本身含空白 ⇒ 引号键是唯一写法。
    assert json_path({" a ": 7}, "$[' a ']") == [7]


def test_dollar_prefixed_key_is_a_normal_key() -> None:
    """★ 只剥一个前导 `$`：`$.$date` 取的是键 `$date`，不是语法错误。"""
    assert json_path({"$date": 6}, "$.$date") == [6]
    assert compile_path("$.$date") == ("$date",)


def test_leading_zero_index_hits_the_literal_dict_key() -> None:
    """★ 索引 payload 保留原串：dict 按原文命中键 `00`，不折成 `0`。"""
    payload = {"00": "zz", "0": "zero"}
    assert json_path(payload, "$.00") == ["zz"]
    assert json_path(payload, "$.0") == ["zero"]


def test_non_ascii_digits_are_not_array_indexes() -> None:
    """★ 全角数字不是索引；方括号里只认 ASCII 数字，其余一律语法错误。"""
    with pytest.raises(JsonPathSyntaxError, match="方括号"):
        compile_path("$.a[１]")
    with pytest.raises(JsonPathSyntaxError, match="方括号"):
        compile_path("$.a[0１]")

