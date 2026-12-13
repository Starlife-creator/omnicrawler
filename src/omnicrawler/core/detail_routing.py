"""Opt-in HTTP-first routing for *already discovered* terminal page links.

This is an operator declaration, not an inference from scheduling hints or a
claim of HTTP/browser equivalence. Nothing here authorizes or fetches a URL.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from .models import FetchResult

_SEGMENT = re.compile(r"[a-zA-Z0-9_~-][a-zA-Z0-9._~-]*")


def detail_paths(source: Mapping[str, Any]) -> frozenset[str]:
    paths = source.get("http_first_detail_paths", [])
    if not isinstance(paths, list) or len(paths) > 32:
        raise ValueError("source.http_first_detail_paths 必须是最多 32 条路径的数组")
    for path in paths:
        if (not isinstance(path, str) or not 2 <= len(path) <= 256 or not path.startswith("/")
                or not all(_SEGMENT.fullmatch(part) for part in path[1:].split("/"))):
            raise ValueError("source.http_first_detail_paths 需要字面目录路径，如 /catalog/item；不含尾斜杠或通配符")
    return frozenset(paths)


def _uses_required_selector(rule: Mapping[str, Any]) -> bool:
    """A shadowed selector is not evidence of the row contract."""
    selector = rule.get("selector")
    if (rule.get("required") is not True or "default" in rule or rule.get("xpath")
            or not isinstance(selector, str) or not selector.strip()):
        return False
    # HTMLProcessor executes XPath first, then a selectors list (even an empty
    # one), before falling back to selector. Accept only literal repetitions.
    choices = rule.get("selectors")
    if isinstance(choices, list):
        return bool(choices) and all(choice in (selector, {"selector": selector}) for choice in choices)
    return True


def terminal_detail_paths(raw: Mapping[str, Any], page: FetchResult) -> frozenset[str]:
    """Use the resolved task as data; importing the loader here would create a cycle."""
    source, crawl = raw.get("source", {}), raw.get("crawl", {})
    if source.get("kind") != "crawl" or not source.get("http_first_detail_paths"):
        return frozenset()
    request = page.request
    if (not request.render or request.kind != "page" or request.method != "GET"
            or request.body or request.headers or page.status != 200 or request.url != page.final_url
            or request.depth + 1 != crawl.get("max_depth") or crawl.get("allow_write_patterns")):
        return frozenset()
    # A renderer selected explicitly (including per-seed render) must stay selected.
    if (page.meta.get("escalated_from") not in ("http", "httpx_async")
            or page.meta.get("escalation_reason_code") != "javascript_shell"
            or any(page.meta[k] != request.meta.get(k) for k in ("escalated_from", "escalation_reason_code"))):
        return frozenset()
    http, browser, auth = (raw.get(key, {}) for key in ("http", "browser", "auth"))
    if (http.get("auto_browser_fallback", True) is not True or http.get("headers") or http.get("proxy")
            or auth.get("provider") or auth.get("options") or raw.get("session", {}).get("persist_cookies")
            or browser.get("capture_api_responses", True) is not False or raw.get("updates", {}).get("enabled")
            or any(browser.get(k) for k in ("actions", "collection", "readiness", "persist_profile",
                                            "launch_args", "api_capture_origins"))
            or any(source.get(k) for k in ("login", "auth_check", "headers", "payload", "pagination",
                                           "seed_template_overrides"))
            or any(request.meta.get(k) for k in ("account", "proxy", "session"))
            or any(not isinstance(seed, str) or "@" in seed for seed in source.get("seeds", []))):
        return frozenset()
    extract, plugins = raw.get("extract", {}), raw.get("plugins", {})
    fields = extract.get("fields")
    item = extract.get("item_selector")
    if (extract.get("mode") != "html" or not isinstance(item, str) or not item.strip()
            # Even {} switches HTMLProcessor from DOM rows to an embedded payload.
            or isinstance(extract.get("embedded_json"), dict)
            or any(extract.get(k) for k in ("parser", "extractor", "embedded_json", "plugin_batch"))
            or raw.get("transformers") or plugins.get("enabled_market_plugins") or plugins.get("hook_options")
            or not isinstance(fields, dict)):
        return frozenset()
    # A page-level or browser-response field cannot establish a row contract.
    rules = [rule for rule in fields.values() if isinstance(rule, dict)]
    if any(rule.get("source") or "jsonld_path" in rule for rule in rules):
        return frozenset()
    if not any(_uses_required_selector(rule) for rule in rules):
        return frozenset()
    return detail_paths(source)


def matches_detail(paths: frozenset[str], parent: str, url: str, href: str) -> bool:
    """Require one literal leaf, same origin, and no lossy normalization."""
    if (any(c in href for c in "?#%\\") or any(s in {".", ".."} for s in href.split("/"))
            or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in href)):
        return False
    origin, target = urlsplit(parent), urlsplit(url)
    directory, _, leaf = target.path.rpartition("/")
    return bool(
        directory in paths and _SEGMENT.fullmatch(leaf)
        and origin.scheme in {"http", "https"} and not origin.username and "@" not in target.netloc
        and (origin.scheme, origin.netloc.lower()) == (target.scheme, target.netloc.lower())
    )
