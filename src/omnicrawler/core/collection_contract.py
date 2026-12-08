"""Opt-in shape check for built-in list extraction, not a record/output schema."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .jsonpath import compile_path


def collection_reference(extract: Mapping[str, Any]) -> str | None:
    """Return an unambiguous JSON parent path or affirmative HTML empty selector."""
    options = extract.get("processor_options")
    if not isinstance(options, Mapping) or "collection_contract" not in options:
        return None
    declaration = options["collection_contract"]
    prefix = "extract.processor_options.collection_contract"
    if not isinstance(declaration, Mapping):
        raise ValueError(f"{prefix} 必须是映射")
    mode = extract.get("mode")
    if extract.get("parser") or extract.get("extractor") or extract.get("embedded_json"):
        raise ValueError(f"{prefix} 仅适用于内置 HTML 或 JSON 行提取")
    if mode == "json":
        if set(declaration) != {"object_array"} or declaration["object_array"] is not True or extract.get("json_columnar"):
            raise ValueError(f"{prefix} JSON 模式须声明 object_array: true，不能组合列式数组")
        item_path = extract.get("item_path", "")
        if not isinstance(item_path, str) or not item_path.endswith("[*]") or len(item_path) > 512:
            raise ValueError(f"{prefix} 需要指向数组元素的 item_path（如 $.products[*]）")
        parent = item_path[:-3] or "$"
        if "*" in compile_path(parent):
            raise ValueError(f"{prefix} 数组父路径必须唯一，不能含通配符")
        return parent
    if mode == "html":
        from ..extraction.html_tools import selector_is_valid
        marker, item = declaration.get("empty_selector"), extract.get("item_selector")
        if (set(declaration) != {"empty_selector"} or not isinstance(marker, str) or len(marker) > 512
                or not isinstance(item, str) or not selector_is_valid(item) or not selector_is_valid(marker)):
            raise ValueError(f"{prefix} HTML 模式需要有效的 empty_selector 与 item_selector")
        return marker
    raise ValueError(f"{prefix} 仅适用于显式的 html 或 json 模式")
