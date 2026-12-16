"""Opt-in shape check for built-in list extraction, not a record/output schema."""
from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from .errors import CollectionContractMismatchError
from .jsonpath import compile_path


def collection_root_literal(extract: Mapping[str, Any]) -> tuple[str, str] | None:
    """Optional exact text discriminator on a root JSON key, not a path or predicate."""
    options = extract.get("processor_options")
    declaration = options.get("collection_contract") if isinstance(options, Mapping) else None
    if not isinstance(declaration, Mapping) or "root_literal" not in declaration:
        return None
    literal = declaration["root_literal"]
    if (not isinstance(literal, Mapping) or set(literal) != {"key", "value"}
            or not isinstance(literal["key"], str) or not 1 <= len(literal["key"]) <= 128
            or not isinstance(literal["value"], str) or not 1 <= len(literal["value"]) <= 256):
        raise ValueError("extract.processor_options.collection_contract.root_literal 需要有界的 key 与 value 字符串")
    return literal["key"], literal["value"]


def checked_collection_root(body: str, literal: tuple[str, str]) -> Any:
    """Parse a known collection wrapper, refusing duplicate discriminator keys."""
    key, expected = literal
    marker_count = 0

    def read_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        nonlocal marker_count
        # For an object root the decoder invokes this hook last on the root.
        marker_count = sum(name == key for name, _ in pairs)
        return dict(pairs)

    try:
        root = json.loads(body, object_pairs_hook=read_object)
    except ValueError:
        raise CollectionContractMismatchError("声明的 JSON 集合正文不是合法 JSON") from None
    if not isinstance(root, dict) or marker_count != 1 or root.get(key) != expected:
        # Source-controlled content is not part of the error message.
        raise CollectionContractMismatchError("JSON 集合的顶层字面标记缺失、重复或不符")
    return root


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
        if (set(declaration) - {"object_array", "root_literal"}
                or declaration.get("object_array") is not True or extract.get("json_columnar")):
            raise ValueError(f"{prefix} JSON 模式须声明 object_array: true，不能组合列式数组")
        collection_root_literal(extract)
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


def validate_root_literal_scope(raw: Mapping[str, Any]) -> None:
    """The single-source contract cannot publish an incomplete multi-source batch."""
    extract = raw.get("extract", {})
    if collection_root_literal(extract) is None:
        return
    source, outputs, plugins = (raw.get(k, {}) for k in ("source", "outputs", "plugins"))
    files = source.get("local_files")
    records = raw.get("storage", {}).get("records", {})
    if (source.get("kind") != "file" or not isinstance(files, list) or len(files) != 1
            or source.get("seed_template_overrides") or extract.get("plugin_batch")
            or outputs.get("exporter", "default") != "default" or outputs.get("plugin_exporters")
            or plugins.get("paths") or plugins.get("workspace_paths") or plugins.get("enabled_market_plugins")
            or plugins.get("hook_options") or raw.get("transformers")
            or records.get("backends") or raw.get("download", {}).get("enabled")
            or raw.get("processors", {}).get("pdf", {}).get("enabled")):
        raise ValueError("collection_contract.root_literal 仅支持一个明确的本地文件、无扩展和外部记录库的内置交付")


def render_fields(raw: Mapping[str, Any]) -> frozenset[str]:
    """Only explicit anonymous, terminal HTML row contracts can opt in."""
    http = raw.get("http", {})
    if "render_missing_fields" not in http:
        return frozenset()
    prefix = "http.render_missing_fields"
    selected = http["render_missing_fields"]
    if (not isinstance(selected, list) or not 1 <= len(selected) <= 16
            or not all(isinstance(k, str) and k.strip() and len(k) <= 128 for k in selected)
            or len(set(selected)) != len(selected)):
        raise ValueError(f"{prefix} 必须是 1–16 个不重复的明细字段名")
    source, browser, extract = (raw.get(k, {}) for k in ("source", "browser", "extract"))
    if (source.get("kind") not in {"crawl", "static_html"} or source.get("method", "GET") != "GET"
            or any(source.get(k) for k in ("login", "auth_check", "seed_template_overrides", "headers", "pagination"))
            or raw.get("crawl", {}).get("allow_write_patterns") or http.get("engine") != "urllib"
            or http.get("respect_robots") is not True or http.get("robots_fail_closed") is not True
            or any(http.get(k) for k in ("headers", "proxy"))
            or raw.get("session", {}).get("persist_cookies")
            or any(raw.get("auth", {}).get(k) for k in ("provider", "options"))
            or browser.get("capture_api_responses") is not False or browser.get("engine") != "playwright"
            or browser.get("stealth_level", "off") != "off"
            or any(browser.get(k) for k in ("actions", "collection", "readiness", "persist_profile", "launch_args",
                                            "api_capture_origins"))
            or raw.get("transformers") or raw.get("download", {}).get("enabled")
            or any(raw.get("plugins", {}).get(k) for k in ("enabled_market_plugins", "hook_options"))):
        raise ValueError(f"{prefix} 仅适用于匿名、严格 robots 的只读 HTTP GET 和无动作、无接口捕获的 Playwright")
    fields = extract.get("fields")
    identity = raw.get("updates", {}).get("identity_fields")
    if (extract.get("mode") != "html" or extract.get("embedded_json") is not None
            or extract.get("plugin_batch") or not collection_reference(extract)
            or not isinstance(fields, dict) or not isinstance(identity, list) or not identity
            or not all(isinstance(k, str) and k in fields and k not in selected for k in identity)):
        raise ValueError(f"{prefix} 需要内置 HTML 明细、明确空集和独立的 updates.identity_fields")
    for name, rule in fields.items():
        if (not isinstance(rule, dict) or set(rule) - {"selector", "required", "required_if"}
                or not isinstance(rule.get("selector"), str) or not rule["selector"].strip()
                or type(rule.get("required", False)) is not bool
                or name in identity and rule.get("required") is not True):
            raise ValueError(f"{prefix} 仅支持静态必填身份与简单文本选择器")
        if "required_if" in rule:
            cond = rule["required_if"]
            if (not isinstance(cond, dict) or not isinstance(cond.get("field"), str)
                    or cond["field"] in selected or not isinstance(fields.get(cond["field"]), dict)
                    or fields[cond["field"]].get("required") is not True
                    or not (set(cond) == {"field", "equals"} and isinstance(cond["equals"], str)
                            or set(cond) == {"field", "in"} and isinstance(cond["in"], list)
                            and cond["in"] and all(isinstance(v, str) for v in cond["in"]))):
                raise ValueError(f"{prefix} 条件必填须基于静态必填字段及明确的字符串 equals 或 in")
    if any(not fields.get(k, {}).get("required") and "required_if" not in fields.get(k, {}) for k in selected):
        raise ValueError(f"{prefix} 须声明已定义的 required 或 required_if")
    return frozenset(selected)
