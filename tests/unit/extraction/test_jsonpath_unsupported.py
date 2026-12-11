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

# ── 引号键与数组切片：同样是「静默返回空」，2026-12-11 补 ──────────────
#
# 与 `..` 的区别：`..` 给出的是**假阳性**（非空但内容错），而引号键与切片
# 给出的是**合法的空**（字段确实可能不存在）。正因为它与「字段缺失」长得
# 一模一样，用户更不会怀疑路径写错 —— 所以引擎必须报错，而不是让它和
# 「真的没有这个字段」共用同一个返回值。


def test_quoted_key_is_rejected() -> None:
    """`$['data']` / `$.data["items"]` 引擎不支持，必须报错而不是返回空。"""
    with pytest.raises(ValueError, match="引号键"):
        json_path(_SAMPLE, "$['data'].author")
    with pytest.raises(ValueError, match="引号键"):
        json_path(_SAMPLE, '$.data["items"]')


def test_array_slice_is_rejected() -> None:
    """`[a:b]` 切片引擎不支持 —— 此前整个方括号被丢弃、返回空。"""
    with pytest.raises(ValueError, match="切片"):
        json_path({"rows": [1, 2, 3]}, "$.rows[1:3]")
    with pytest.raises(ValueError, match="切片"):
        json_path({"rows": [1, 2, 3]}, "$.rows[:2]")
    with pytest.raises(ValueError, match="切片"):
        json_path({"rows": [1, 2, 3]}, "$.rows[0:]")
    with pytest.raises(ValueError, match="切片"):
        json_path({"rows": [1, 2, 3]}, "$.rows[::2]")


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
    """★ 两边必须一致：校验器拒绝的，引擎也必须拒绝。

    修复前 `compile_path` 拒绝、`json_path` 静默返回空 —— 用户被夹在中间。
    """
    from omnicrawler.core.jsonpath import JsonPathSyntaxError, compile_path

    for path in ("$['data']", '$.data["items"]', "$.rows[1:3]"):
        with pytest.raises(JsonPathSyntaxError):
            compile_path(path)
        with pytest.raises(ValueError):
            json_path(_SAMPLE, path)
