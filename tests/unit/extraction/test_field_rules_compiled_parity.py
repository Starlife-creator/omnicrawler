"""预编译的字段规则必须与源则表**逐项一致**。

## 为什么

`field_inference` 的三个匹配循环（自身信号 / 祖先兜底 / 文本兜底）
原来每次都在循环体里 `re.search(pattern, ...)` + `allowed_tags.split("|")`。

现在预编译成 `_FIELD_RULES_COMPILED`（从 `_FIELD_RULES` **派生**，不是另写一份）。

## 守卫要守什么

★ 预编译表与源则表**一旦不一致**，字段推断会静默给出不同结果（没有任何报错）。
两份表在一个模块里、一上一下，很容易只改一份。

## 另一条：改动不得改变判定结果

性能优化必须是**等价**的。这里用一批真实形态的（标签, 类名）
组合对拍：新实现的每个答案都必须等于按源则表**逐条重算**的答案。
"""

from __future__ import annotations

import itertools
import re

from omnicrawler.extraction.intelligent_scraper.field_inference import (
    _FIELD_RULES,
    _FIELD_RULES_COMPILED,
)


def _by_source_table(tag: str, classes: str) -> str | None:
    """按「源则表 + 现场 split/re.search」逐条重算（即改动前的实现）。"""
    own = f"{tag} {classes}".lower()
    for pattern, allowed_tags, field_name in _FIELD_RULES:
        if allowed_tags and tag.lower() not in allowed_tags.split("|"):
            continue
        if re.search(pattern, own, re.IGNORECASE):
            return field_name
    return None


def test_compiled_table_has_same_length_and_order() -> None:
    """★ 两张表必须逐项对应（长度 + 字段名 + 标签集合）。"""
    assert len(_FIELD_RULES_COMPILED) == len(_FIELD_RULES), (
        f"预编译表 {len(_FIELD_RULES_COMPILED)} 项，源则表 {len(_FIELD_RULES)} 项"
    )
    for (pattern, allowed_tags, field_name), (compiled, compiled_tags, compiled_name) in zip(
        _FIELD_RULES, _FIELD_RULES_COMPILED, strict=True
    ):
        assert compiled_name == field_name
        assert compiled.pattern == pattern, f"{field_name}: 正则不一致"
        assert compiled.flags & re.IGNORECASE, f"{field_name}: 丢了 IGNORECASE"
        expected_tags = frozenset(allowed_tags.split("|")) if allowed_tags else frozenset()
        assert compiled_tags == expected_tags, f"{field_name}: 标签集合不一致"


def test_every_queries_the_same_as_before() -> None:
    """★ 核心：预编译版与逐条重算版对**每个组合**给出同一答案。

    性能优化必须是等价的。不等价的“优化”就是改变行为。
    """
    tags = [
        "p", "div", "span", "a", "strong", "b", "time", "i", "img",
        "h1", "h3", "li", "small", "article", "unknown",
    ]
    classes = [
        "price_color", "author", "date", "rating", "product_title",
        "desc", "img", "area", "capital", "content", "x", "",
    ]
    mismatches = []
    for tag, cls in itertools.product(tags, classes):
        own = f"{tag} {cls}".lower()
        lowered = tag.lower()
        new_answer = None
        for pattern, allowed_tags, field_name in _FIELD_RULES_COMPILED:
            if allowed_tags and lowered not in allowed_tags:
                continue
            if pattern.search(own):
                new_answer = field_name
                break
        old_answer = _by_source_table(tag, cls)
        if new_answer != old_answer:
            mismatches.append((tag, cls, old_answer, new_answer))
    assert not mismatches, f"两版答案不一致：{mismatches[:5]}"


def test_both_tables_are_non_empty() -> None:
    """空表会让上面的对拍恒真。"""
    assert _FIELD_RULES
    assert _FIELD_RULES_COMPILED
