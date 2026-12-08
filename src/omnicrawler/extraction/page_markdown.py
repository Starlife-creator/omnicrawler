"""Select readable page content for an explicit delivery, using the host Markdown reducer."""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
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


@dataclass(slots=True)
class _Prose:
    chars: int = 0
    links: int = 0
    paragraphs: int = 0
    prose_chars: int = 0
    headings: int = 0
    linked_headings: int = 0
    peer_regions: int = 0
    looks_like_list: bool = False


def _text_units(text: str) -> int:
    # Count letters/digits, not padding or punctuation. CJK prose uses fewer
    # characters than space-delimited scripts for comparable paragraphs.
    return sum(2 if "\u3400" <= c <= "\u9fff" else 1 for c in text if c.isalnum())


def _legacy_prose_region(body: Any) -> Any | None:
    """Only narrow the fallback when one headline and one coherent prose region agree."""
    from bs4 import NavigableString

    heads = body.find_all("h1", limit=2) or body.find_all("h2", limit=2)
    if len(heads) != 1:
        return None
    heading = heads[0]
    wrappers = []
    for parent in heading.parents:
        if parent is body:
            break
        if parent.name == "div":
            wrappers.append(parent)
    if not wrappers:
        return None
    watched = {id(parent) for parent in wrappers} | {id(body), id(heading)}
    estimates: dict[int, _Prose] = {}
    live: dict[int, _Prose] = {}
    # One bottom-up pass under the existing DOM cap. Never get_text() on each
    # candidate subtree, which degenerates on deeply nested legacy wrappers.
    for tag in reversed([body, *body.find_all(True)]):
        score = _Prose()
        card_children = 0
        for child in tag.children:
            if type(child) is NavigableString:  # ignore comments and other non-visible string subclasses
                score.chars += _text_units(str(child))
                continue
            part = live.pop(id(child), None)
            if part is None:
                continue
            score.chars += part.chars
            score.links += part.links
            score.paragraphs += part.paragraphs
            score.prose_chars += part.prose_chars
            score.headings += part.headings
            score.linked_headings += part.linked_headings
            score.peer_regions += part.peer_regions
            score.looks_like_list |= part.looks_like_list
            if part.headings and part.links and 1 <= part.paragraphs <= 2:
                card_children += 1
        if tag.name == "a":
            score.links = score.chars
        elif tag.name in {"h1", "h2", "h3"} and score.chars:
            if score.links * 2 >= score.chars:
                score.linked_headings += 1
            else:
                score.headings += 1
        elif tag.name == "p" and score.chars >= 70 and score.links * 5 <= score.chars:
            score.paragraphs += 1
            score.prose_chars += score.chars
        elif tag.name in {"ul", "ol", "table"}:
            # Linked cards, table cells and lists are poor evidence of continuous prose.
            score.paragraphs = score.prose_chars = score.peer_regions = 0
        score.looks_like_list |= card_children >= 3 or score.linked_headings >= 2
        if (tag.name in {"div", "section"} and score.headings and score.paragraphs >= 3
                and score.links * 6 <= score.chars):
            # A chain of nested wrappers is one region; disjoint peers remain distinct.
            score.peer_regions = max(1, score.peer_regions)
        live[id(tag)] = score
        if id(tag) in watched:
            estimates[id(tag)] = score

    total = estimates[id(body)]
    if (not estimates[id(heading)].headings or total.peer_regions != 1
            or total.looks_like_list or total.paragraphs < 3 or total.prose_chars < 240):
        return None
    for wrapper in wrappers:  # tightest enclosing DIV first, not first match in page order
        region = estimates[id(wrapper)]
        if (region.paragraphs == total.paragraphs and region.links * 8 <= region.chars
                and region.prose_chars * 2 >= region.chars
                and region.prose_chars * 2 >= total.chars):
            return wrapper
    return None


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
        if not mains and not marked:
            legacy = _legacy_prose_region(body)
            if legacy is not None:
                return legacy, "legacy-prose"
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
        if not header.find_parent("article") and not (reason in {"main", "legacy-prose"} and header.find(["h1", "h2"])):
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
