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
