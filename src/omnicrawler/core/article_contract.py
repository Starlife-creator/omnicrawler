"""Shared configuration contract for the opt-in full-page article extractor."""
from __future__ import annotations

from collections.abc import Mapping


def article_selector_conflict(extract: Mapping[str, object]) -> str | None:
    """The component takes a whole HTML document, never selector-based records."""
    keys = [f"extract.{key}" for key in ("fields", "item_selector") if extract.get(key)]
    if not keys:
        return None
    return (f"component-article 只提取整页正文，不能与 {', '.join(keys)} 同用；"
            "如需按选择器提取，请移除 extract.extractor；如需正文，请移除上述选择规则")
