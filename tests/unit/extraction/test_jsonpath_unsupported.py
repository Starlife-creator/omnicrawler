"""JSONPath 引擎：不支持的语法必须**显式拒绝**，不许静默降级（2026-11-28）。

## 缺陷

`json_path()` 的分词正则会跳过 `..`，于是 `$..author` 被当成 `$.author` ——
只命中**顶层** author，而不是递归命中所有层。

```python
sample = {"data": {"author": {"name": "nested"}}, "author": {"name": "top"}}
json_path(sample, "$..author")   # -> [{"name": "top"}]        只命中顶层
json_path(sample, "$.author")    # -> [{"name": "top"}]        完全一样
```

## 为什么这比返回空更糟

返回空时用户会怀疑「路径写错了」，去查文档。返回**非空但内容缺失**时，
用户看到有结果就继续跑完了 —— 数据少了几层，直到导出后才发现，而那时已经重跑过。

## 更糟的是内部不一致

`core/jsonpath.py` 的 `compile_path()` 一直明确拒绝 `..` 与 `[?(...)]`，
因此「校验器说不支持、引擎却给出结果」这件事本身就在骗人。
"""

from __future__ import annotations

import pytest

from omnicrawler.extraction.extractors import json_path

_SAMPLE = {
    "data": {"author": {"name": "nested"}, "items": [{"title": "A"}]},
    "author": {"name": "top"},
}


def test_recursive_descent_is_rejected() -> None:
    """★ 核心判据：`$..author` 必须报错，不能静默只命中顶层。"""
    with pytest.raises(ValueError, match="递归搜索"):
        json_path(_SAMPLE, "$..author")


def test_filter_expression_is_rejected() -> None:
    """`[?(...)]` 引擎不支持 —— 此前静默返回空列表。"""
    with pytest.raises(ValueError, match="过滤条件"):
        json_path(_SAMPLE, "$.data.items[?(@.title)]")


def test_error_message_contains_a_working_alternative() -> None:
    """★ 报错要给**能用的**替代写法，不能只说「不支持」。"""
    with pytest.raises(ValueError) as excinfo:
        json_path(_SAMPLE, "$..author")
    message = str(excinfo.value)
    assert "逐层导航" in message
    assert "$." in message, "提示里应给出可照抄的路径示例"


def test_error_names_the_offending_path() -> None:
    """报文里要带上用户写的那条路径 —— 否则不知道是哪条规则出错。"""
    with pytest.raises(ValueError) as excinfo:
        json_path(_SAMPLE, "$..author")
    assert "$..author" in str(excinfo.value)


def test_supported_paths_still_work() -> None:
    """★ 加了拒绝逻辑不许误伤正常路径。"""
    assert json_path(_SAMPLE, "$.author") == [{"name": "top"}]
    assert json_path(_SAMPLE, "$.data.author.name") == ["nested"]
    assert json_path(_SAMPLE, "$.data.items[*].title") == ["A"]
    assert json_path(_SAMPLE, "$.data.items[0].title") == ["A"]


def test_root_paths_still_work() -> None:
    for root in ("", "$", "."):
        assert json_path(_SAMPLE, root) == [_SAMPLE]


def test_bare_keys_still_work() -> None:
    """裸 key（无 `$`）是既有用法（`sources` 的 `links.next.href`）。"""
    assert json_path(_SAMPLE, "author") == [{"name": "top"}]
    assert json_path(_SAMPLE, "data.author.name") == ["nested"]


def test_missing_key_still_returns_empty() -> None:
    """★ 关键区别：**缺失字段**仍返回空（那是正常语义），

    只有**不支持的语法**才报错。两者不能混为一谈 ——
    把「缺失」也改成报错会让所有可选字段路径失效。
    """
    assert json_path(_SAMPLE, "$.no_such_key") == []
    assert json_path(_SAMPLE, "$.data.no_such_key.deeper") == []


def test_engine_and_validator_agree_on_unsupported_syntax() -> None:
    """★ 这是缺陷的根源：两边必须给出**一致**的判定。

    此前 `compile_path()` 拒绝、`json_path()` 静默给结果 —— 用户被夹在中间。
    """
    from omnicrawler.core.jsonpath import JsonPathSyntaxError, compile_path

    for path in ("$..author", "$.data.items[?(@.x>1)]"):
        with pytest.raises(JsonPathSyntaxError):
            compile_path(path)
        with pytest.raises(ValueError):
            json_path(_SAMPLE, path)

# ── 引号键与数组切片：现已实现，2026-12-11 ───────────────────────────
#
# 演进分两步：① 先让「静默返回空」变成「显式拒绝」，把问题暴露出来；
# ② 再补实现。现在两条都真正可用 —— 下面的用例钉住**实现后的语义**，
# 包括它们与既有 `[n]` / `[*]` 的边界（这是最容易改回退的地方）。


def test_quoted_key_reads_literal_keyname() -> None:
    """引号键取的是**字面量键名**，与点号导航的语义不同。"""
    payload = {"a.b": 1, "a": {"b": 2}}
    assert json_path(payload, "$['a.b']") == [1]
    assert json_path(payload, "$.a.b") == [2]


def test_quoted_key_supports_single_and_double_quotes() -> None:
    """单引号与双引号两种写法等价。"""
    assert json_path(_SAMPLE, "$['data'].author.name") == ["nested"]
    assert json_path(_SAMPLE, '$.data["items"][0].title') == ["A"]


def test_quoted_key_allows_characters_point_syntax_cannot_express() -> None:
    """★ 引号键的真正价值：含点、方括号、空格的键。"""
    payload = {"a.b": 1, "c[0]": 2, "k k": 3}
    assert json_path(payload, "$['a.b']") == [1]
    assert json_path(payload, "$['c[0]']") == [2]
    assert json_path(payload, "$['k k']") == [3]


def test_quoted_key_unescapes_backslash_quote() -> None:
    """引号内的转义只认三种：单引号、双引号、反斜杠。"""
    payload = {"it's": 1}
    assert json_path(payload, "$['it\\'s']") == [1]


def test_array_slice_uses_python_semantics() -> None:
    """切片按 Python 语义：`[1:3]` 取下标 1、2；`[::2]` 取偶数位；负下标可用。"""
    rows = {"rows": [1, 2, 3, 4, 5]}
    assert json_path(rows, "$.rows[1:3]") == [2, 3]
    assert json_path(rows, "$.rows[:2]") == [1, 2]
    assert json_path(rows, "$.rows[3:]") == [4, 5]
    assert json_path(rows, "$.rows[::2]") == [1, 3, 5]
    assert json_path(rows, "$.rows[-2:]") == [4, 5]
    assert json_path(rows, "$.rows[:]") == [1, 2, 3, 4, 5]


def test_slice_does_not_change_index_or_star_semantics() -> None:
    """★ 边界：`[n]` 仍是单元素、`[*]` 仍是展开 —— 切片不许把它们改掉。"""
    rows = {"rows": [1, 2, 3]}
    assert json_path(rows, "$.rows[1]") == [2]
    assert json_path(rows, "$.rows[*]") == [1, 2, 3]
    assert json_path(rows, "$.rows[9]") == []


def test_slice_on_non_list_yields_nothing() -> None:
    """★ 边界：对非列表用切片不抛异常，返回空（与 `[*]` 的既有行为一致）。"""
    assert json_path({"v": "abc"}, "$.v[0:2]") == []
    assert json_path({"v": {"a": 1}}, "$.v[0:2]") == []


def test_colon_outside_brackets_is_not_a_slice() -> None:
    """★ 反向判据：冒号只在方括号内才是切片。

    裸 key 里含冒号是既有用法（`a:b`），URL 式字符串也在同类值里出现；
    一刀切按 `:` 判会把这些正常路径误伤成语法错误。
    """
    assert json_path({"a:b": 1}, "a:b") == [1]
    assert json_path({"links": {"next:href": "u"}}, "links.next:href") == ["u"]


def test_normal_paths_survive_the_new_guards() -> None:
    """★ 加了拒绝逻辑不许误伤正常路径（与 `..` 那次同样的反向断言）。"""
    assert json_path(_SAMPLE, "$.data.author.name") == ["nested"]
    assert json_path(_SAMPLE, "$.data.items[*].title") == ["A"]
    assert json_path(_SAMPLE, "$.data.items[0].title") == ["A"]
    assert json_path({"rows": [1, 2, 3]}, "$.rows[*]") == [1, 2, 3]


def test_missing_key_still_returns_empty_not_error() -> None:
    """★ 关键区别：真实缺失的字段仍返回空，只有不支持的语法才报错。

    这条是引号键/切片修复的边界 —— 把它们判错，不能顺手把『字段缺失』也判错，
    否则所有可选字段路径都会被当成配置错误。
    """
    assert json_path(_SAMPLE, "$.no_such_key") == []
    assert json_path({"rows": [1, 2, 3]}, "$.rows[99]") == []


def test_engine_and_validator_agree_on_quoted_key_and_slice() -> None:
    """★ 两边必须**都接受**（不是都拒绝）：引号键与切片已实现。

    实现前 `compile_path` 拒绝、`json_path` 静默返回空 —— 用户被夹在中间。
    现在两条判据共用 `json_path_syntax.split_path()`，一致性由构造保证；
    这条用例守住「将来谁再把其中一边改窄」的情形。
    """
    from omnicrawler.core.jsonpath import compile_path

    payload = {"data": {"items": [{"title": "A"}, {"title": "B"}]}, "rows": [1, 2, 3]}
    for path in ("$['data']", "$.rows[1:3]"):
        assert compile_path(path)  # 不抛异常
        assert json_path(payload, path)  # 且有结果

    # 返回值形态也要一致：引号键产出字面量键名，切片产出 a:b[;c]。
    assert compile_path("$['data']") == ("data",)
    assert compile_path("$.rows[1:3]") == ("rows", "1:3")

def test_dot_digit_token_is_an_array_index() -> None:
    """★ 关键边界：点号后的纯数字按**数组索引**解释，不是数字键。

    这条历史语义被模板契约依赖（`title: {path: title.0}` 取列表首元素）。
    2026-12-11 实现引号键时一度改成「一律当键名」，导致 `title.0` 取不到值 ——
    由 `tests/unit/template/test_builtin_json_field_contract.py` 抓到。
    想取**字面量数字键**要用引号键：`$['0']`。
    """
    payload = {"title": ["A Title"], "n": {"0": "digit-key"}}
    assert json_path(payload, "title.0") == ["A Title"]
    assert json_path(payload, "$.title[0]") == ["A Title"]
    assert json_path(payload, "$.title['0']") == []

# ── 维护者审查（2026-12-12）────────────────────────────────────────


def test_stray_closing_bracket_raises_instead_of_looping() -> None:
    """★ `$.a]` 之前让 split_path 原地打转（引擎与配置校验都走这条路）。"""
    for path in ("$.a]", "$.rows[0]]", "$.a[0]b]"):
        with pytest.raises(ValueError, match=r"\]"):
            json_path({"a": 1, "rows": [1]}, path)


def test_quoted_key_may_contain_syntax_like_characters() -> None:
    """★ 引号键里的 `..` / `]` / `[` / `[?(` 都是字面量。"""
    payload = {"a..b": 1, "a]b": 2, "a[b": 3, "a[?(x": 4}
    for key, expected in payload.items():
        assert json_path(payload, f"$['{key}']") == [expected], key


def test_slice_step_zero_is_rejected() -> None:
    """★ 步长为 0 没有意义，必须报错而不是返回空。"""
    with pytest.raises(ValueError, match="步长"):
        json_path({"rows": [1, 2, 3]}, "$.rows[::0]")
    assert json_path({"rows": [1, 2, 3]}, "$.rows[::2]") == [1, 3]


def test_negative_single_index_is_rejected_with_a_fix_hint() -> None:
    """★ `[-1]` 不支持，但报错必须给出可用的替代写法。"""
    with pytest.raises(ValueError, match="切片") as excinfo:
        json_path({"rows": [1, 2, 3]}, "$.rows[-1]")
    assert "[-1:]" in str(excinfo.value)
    assert json_path({"rows": [1, 2, 3]}, "$.rows[-1:]") == [3]

