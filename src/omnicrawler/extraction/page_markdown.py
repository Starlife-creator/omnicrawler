"""Select readable page content for an explicit delivery, using the host Markdown reducer."""
from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any
from urllib.parse import quote, urljoin, urlsplit

from .html_tools import BeautifulSoup, parse_html
from .intelligent_scraper.pattern_detector import _class_is_chrome
from .markdown_reducer import _SKIP_TAGS, _ReducerParser

_MAX_DOM_NODES = 30_000
_MAX_PAGE_CHARS = 100_000
_EXTRA_NOISE = {"head", "title", "aside", "dialog", "map", "math", "datalist"}
_CHROME_ROLE = {"banner", "navigation", "contentinfo", "complementary", "search", "dialog"}
_NOISE_CLASSES = {"ad-slot", "advertisement", "cookie-banner", "cookie-consent"}
_HIDDEN_STYLE = re.compile(r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\s*(?:!important\s*)?(?:;|$)", re.I)
# Some Markdown viewers enable raw HTML; block bidi overrides and control bytes in reader-facing text.
_CONTROLS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u202a-\u202e\u2066-\u2069]")


class PageMarkdownError(ValueError):
    """A safe, actionable reason for an optional page delivery (never raw input/paths)."""

    retryable = False


def _safe_href(href: str, base: str) -> str:
    if not href or len(href) > 4096 or any(char.isspace() or ord(char) < 32 for char in href):
        return ""
    if "\\" in href or _CONTROLS.search(href):
        return ""
    try:
        url = urlsplit(urljoin(base, href))
        if (url.scheme not in {"https", "http"} or not url.hostname or url.username is not None
                or url.password is not None or url.query or url.fragment):
            return ""
        # Accessing port also validates the authority, including out-of-range values.
        _ = url.port
    except (ValueError, UnicodeError):
        return ""
    # Only page-author links become links; percent-encode Markdown delimiters.
    return quote(url.geturl(), safe=":/%+&=@-._~")


def _select(document: Any) -> tuple[Any, str]:
    # Prefer unique scopes: a timeline/landing page with several articles is not just its first card.
    body = document.body or document
    mains = body.select("main, [role~=main]", limit=2)
    main = mains[0] if len(mains) == 1 and mains[0].get_text(strip=True) else None
    region = main if main is not None else body
    articles = region.find_all("article", limit=2)
    if len(articles) == 1 and articles[0].get_text(strip=True):
        return articles[0], "article"
    if main is not None:
        return main, "main"
    if not articles:
        marked = region.select('[itemprop~="articleBody"], #main-content, .article-content', limit=2)
        if len(marked) == 1 and marked[0].get_text(strip=True):
            return marked[0], "content-marker"
    return body, "body-fallback"


def render_page(
    html: str, *, base_url: str, sanitize: Callable[[str], str],
) -> tuple[str, str]:
    """Return (safe Markdown, selection reason). No scripts, downloads or outbound resources."""
    if BeautifulSoup is None:
        raise PageMarkdownError("正文 Markdown 需要安装现有的 OmniCrawler html 扩展（beautifulsoup4）")
    from bs4 import NavigableString

    # Bound construction as well as the converted document: a small byte string can contain many tags.
    if html.count("<") > 2 * _MAX_DOM_NODES:
        raise PageMarkdownError("HTML 标记过多，超过正文 Markdown 限额")
    document = parse_html(html)  # exclusive tree: cleanup must not mutate the Pipeline DOM cache
    nodes = document.find_all(True, limit=_MAX_DOM_NODES + 1)
    if len(nodes) > _MAX_DOM_NODES:
        raise PageMarkdownError("HTML 节点数超过正文 Markdown 限额")
    for node in nodes:
        if not node.name:  # a previously pruned parent already removed this node
            continue
        attrs = node.attrs
        role = set(str(attrs.get("role", "")).casefold().split())
        classes = attrs.get("class", [])
        # Root classes frequently encode a site-wide UI preference, not a UI node.
        # Never let a keyword in an html/body class discard the whole document.
        class_noise = node.name not in {"html", "body"} and any(
            c.casefold() in _NOISE_CLASSES or _class_is_chrome(c) for c in classes
        )
        if (node.name in _SKIP_TAGS or node.name in _EXTRA_NOISE or role & _CHROME_ROLE
                or "hidden" in attrs or "inert" in attrs or str(attrs.get("aria-hidden", "")).casefold() == "true"
                or _HIDDEN_STYLE.search(str(attrs.get("style", "")))
                or class_noise):
            node.decompose()
    selected, reason = _select(document)
    for header in selected.find_all("header"):
        # A headline in an article's header is part of the document, not a site masthead.
        if not header.find_parent("article") and not (reason == "main" and header.find(["h1", "h2"])):
            header.decompose()
    for image in selected.find_all("img"):
        image.replace_with(NavigableString(str(image.get("alt", ""))))  # never embed tracking pixels
    for anchor in selected.find_all("a"):
        href = _safe_href(str(anchor.get("href", "")), base_url)
        if not href or sanitize(href) != href:
            anchor.unwrap()
        else:
            anchor.attrs = {"href": href}
    for node in selected.find_all(string=True):
        if type(node) is not NavigableString:  # comments, doctypes and processing instructions are not prose
            node.extract()
        else:
            node.replace_with(NavigableString(_CONTROLS.sub("", sanitize(str(node)))))
    if not selected.get_text(strip=True):
        return "", reason
    joined = selected.get_text()
    if sanitize(joined) != joined:
        # A value may span inline nodes and escape the first pass. Never silently expose it.
        raise PageMarkdownError("正文跨标签仍含需脱敏的文本，请选择字段交付")

    parser = _ReducerParser(delivery=True)
    parser.feed(str(selected))
    parser.close()
    result = parser.text()
    if len(result) > _MAX_PAGE_CHARS:
        raise PageMarkdownError("单页 Markdown 超过输出限额；没有截断交付")
    return result, reason
