"""Narrow precheck for data blocks mistaken for JavaScript on static lists."""
from __future__ import annotations

import re
from typing import Any

from ..core.collection_contract import collection_reference
from ..core.config import AppConfig
from ..core.models import FetchResult

# This is a deliberately small positive grammar, not a general HTML classifier.
# Inspect *every* opening delimiter, not just the prefix that triggered routing.
# No class of executable scripts, handlers, frames, styles or refresh is accepted.
_INERT_TAG = re.compile(
    r"""!doctype html|meta charset=(?:"utf-8"|'utf-8')|/script|"""
    r"""script type=(?:"application/ld\+json"|'application/ld\+json')|"""
    r"""/?(?:html|head|title|body|main|section|div|span|p|ul|ol|li|h[1-6])"""
    r"""(?: (?:id|class|lang|role)=(?:"[\w -]+"|'[\w -]+'))*""",
    re.ASCII | re.IGNORECASE,
)
_SIMPLE = re.compile(r"(?:[a-zA-Z][a-zA-Z0-9]*)?(?:[.#][a-zA-Z_][\w-]*)?", re.ASCII)


def _positive_empty(result: FetchResult, extract: dict[str, Any]) -> bool:
    from ..extraction.html_tools import node_text, parse_html, select_nodes

    try:
        marker = collection_reference(extract)
        item = extract.get("item_selector")
        if not marker or not _SIMPLE.fullmatch(marker) or not item or not _SIMPLE.fullmatch(item):
            return False
        text = result.body.decode("utf-8")
        parts = text.split("<")
        if len(parts) > 512 or "\x00" in text:
            return False
        for part in parts[1:]:
            tag, closed, _ = part.partition(">")
            if not closed or not _INERT_TAG.fullmatch(tag):
                return False
        document = parse_html(text)
        markers = select_nodes(document, marker)
        if len(markers) != 1 or select_nodes(document, item):
            return False
        node = markers[0]
        tag_name = getattr(node, "name", None) or getattr(node, "tag", None)
        return (tag_name in {"div", "p", "span", "li", "section", "main"}
                and not select_nodes(node, "script") and bool(node_text(node).strip()))
    except (ValueError, TypeError):
        return False


def confirmed_inert_empty(config: AppConfig, result: FetchResult, source: Any, registry: Any) -> bool:
    """Only an anonymous built-in HTTP GET may use this side-effect-free hint."""
    from ..extraction.extractors import HTMLProcessor
    from ..fetching.browser_fetcher import BrowserFetcher
    from ..sources.sources import GenericSource

    request = result.request
    if (result.status != 200 or result.final_url != request.url or request.kind != "page"
            or result.content_type != "text/html" or result.charset not in {"utf-8", "utf8"}
            or not 0 < len(result.body) <= 32_768 or "@" in request.url
            or any(k.lower() in {"refresh", "content-range", "set-cookie", "location"} for k in result.headers)
            or any(request.meta.get(k) for k in ("session", "account", "proxy"))):
        return False
    extract, browser = config.section("extract"), config.section("browser")
    if (type(source) is not GenericSource or registry.processors.get("html") is not HTMLProcessor
            or registry.fetchers.get("browser") is not BrowserFetcher or registry.hooks
            or extract.get("mode") != "html" or extract.get("embedded_json") is not None
            or extract.get("plugin_batch") or config.raw.get("transformers")
            or browser.get("capture_api_responses", True) is not False
            or any(browser.get(k) for k in ("actions", "readiness", "collection", "persist_profile",
                                            "launch_args", "api_capture_origins"))
            or any(config.section("source").get(k) for k in ("login", "auth_check", "pagination",
                                                              "headers", "seed_template_overrides"))
            or any(config.section("http").get(k) for k in ("headers", "proxy"))
            or any(config.section("auth").get(k) for k in ("provider", "options"))
            or any(config.section("plugins").get(k) for k in ("enabled_market_plugins", "hook_options"))
            or config.section("session").get("persist_cookies") or config.section("updates").get("enabled")
            or config.section("download").get("enabled")):
        return False
    return _positive_empty(result, extract)
