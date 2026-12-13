from __future__ import annotations

import hashlib
import html
import re
from collections.abc import Iterable, Iterator
from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from html.parser import HTMLParser
from threading import Lock
from typing import Any

from ..core.utils import canonicalize_url

BeautifulSoup: Any
Tag: Any
try:
    from bs4 import BeautifulSoup as _BeautifulSoup
    from bs4.element import Tag as _Tag
    BeautifulSoup = _BeautifulSoup
    Tag = _Tag
except ImportError:  # Base install keeps a small but useful selector fallback.
    BeautifulSoup = None
    Tag = ()


@dataclass(eq=False)
class MiniNode:
    tag: str
    attrs: dict[str, str] = field(default_factory=dict)
    parent: MiniNode | None = None
    children: list[MiniNode] = field(default_factory=list)
    contents: list[str | MiniNode] = field(default_factory=list)

    def iter_descendants(self) -> Iterable[MiniNode]:
        for child in self.children:
            yield child
            yield from child.iter_descendants()

    def get_text(self, separator: str = " ", strip: bool = True) -> str:
        values = (
            item if isinstance(item, str) else item.get_text(separator, strip)
            for item in self.contents
        )
        if strip:
            values = (value.strip() for value in values)
        text = separator.join(item for item in values if item)
        return re.sub(r"\s+", " ", text).strip() if strip else text


class _MiniParser(HTMLParser):
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = MiniNode("document")
        self.current = self.root

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = MiniNode(tag.lower(), {k.lower(): v or "" for k, v in attrs}, self.current)
        self.current.children.append(node)
        self.current.contents.append(node)
        if tag.lower() not in self.VOID:
            self.current = node

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if self.current.tag == tag.lower() and tag.lower() not in self.VOID:
            self.current = self.current.parent or self.root

    def handle_endtag(self, tag: str) -> None:
        node = self.current
        while node is not self.root:
            if node.tag == tag.lower():
                self.current = node.parent or self.root
                return
            node = node.parent or self.root

    def handle_data(self, data: str) -> None:
        self.current.contents.append(data)


def _match_simple(node: MiniNode, token: str) -> bool:
    attr_match = re.search(r"\[([\w:-]+)(?:\s*=\s*['\"]?([^'\"\]]+)['\"]?)?\]", token)
    if attr_match:
        key, expected = attr_match.group(1).lower(), attr_match.group(2)
        if key not in node.attrs or (expected is not None and node.attrs.get(key) != expected):
            return False
        token = token[:attr_match.start()] + token[attr_match.end():]
    id_match = re.search(r"#([\w-]+)", token)
    if id_match and node.attrs.get("id") != id_match.group(1):
        return False
    classes = re.findall(r"\.([\w-]+)", token)
    node_classes = set(node.attrs.get("class", "").split())
    if any(item not in node_classes for item in classes):
        return False
    tag = re.match(r"^[A-Za-z][\w-]*|^\*", token)
    return not tag or tag.group(0) == "*" or node.tag == tag.group(0).lower()


def _mini_select(context: MiniNode, selector: str) -> list[MiniNode]:
    results: list[MiniNode] = []
    for group in selector.split(","):
        tokens = [part for part in re.split(r"\s+|\s*>\s*", group.strip()) if part]
        current = [context]
        for token in tokens:
            following: list[MiniNode] = []
            for parent in current:
                following.extend(node for node in parent.iter_descendants() if _match_simple(node, token))
            current = following
        for item in current:
            if item not in results:
                results.append(item)
    # CSS selector groups describe a set, returned in DOM order like bs4.
    selected = set(results)
    return [node for node in context.iter_descendants() if node in selected]


def parse_html(text: str) -> Any:
    """解析 HTML，返回一棵**归调用方独占**的树（可以随意改）。

    ★ 需要"同一份 HTML 在提取与链接发现两处共用"时请用 :func:`parse_html_shared` ——
      本函数每次都新建树，这是**默认安全**的语义（调用方可能 `decompose()` 节点）。
    """
    if BeautifulSoup is not None:
        return BeautifulSoup(text, "html.parser")
    parser = _MiniParser()
    parser.feed(text)
    return parser.root


#: 单槽「共享解析」缓存：`(digest, document)`。
#:
#: ★ 为什么是**单槽**而不是 LRU：一条页面在流水线里只会在「提取 → 链接发现」这
#:   一小段里被重复解析，跨页复用既没有收益（下一条页面内容不同），还会把整棵 DOM
#:   留在内存里。单槽意味着峰值内存 = 多一棵树，而收益是**省掉一次完整解析**。
#:
#: ★ 共享树是**只读**的。任何会改树的消费者（`change_detector` 的 `decompose()`、
#:   抓取重写等）必须继续用 :func:`parse_html` —— 那是"独占"语义。
_SHARED_DOCUMENT: tuple[bytes, Any] | None = None


# Bound retention, not parsing or network admission. This matches the default
# HTTP response byte budget; larger decoded inputs can join a build in progress.
_MAX_RETAINED_HTML_BYTES = 50_000_000


@dataclass(slots=True)
class _DocumentSlot:
    """One read-only projection per response; never retain the input string."""

    lock: Lock = field(default_factory=Lock)
    entry: tuple[bytes, Any, Future[Any]] | None = None
    closed: bool = False

    def clear(self, *, close: bool = False, expected: Future[Any] | None = None) -> None:
        with self.lock:
            if expected is None or (self.entry is not None and self.entry[2] is expected):
                self.entry = None
            if close:
                self.closed = True

    def read(self, text: str, digest: bytes, *, retain: bool) -> Any:
        parser = BeautifulSoup if BeautifulSoup is not None else _MiniParser
        build = False
        # A copied context shares only this response's authorization and decoding
        # lifetime. Different content or parser semantics must not evict its tree.
        with self.lock:
            entry = self.entry
            pending: Future[Any] | None
            if self.closed or (entry is not None and (entry[0] != digest or entry[1] is not parser)):
                pending = None
            elif entry is not None:
                pending = entry[2]
            else:
                pending = Future()
                self.entry = (digest, parser, pending)
                build = True

        # No parsing, subscriber waits or completion callbacks under the lock.
        if pending is None:
            return parse_html(text)
        if not build:
            return pending.result()
        try:
            document = parse_html(text)
        except BaseException as exc:
            self.clear(expected=pending)
            pending.set_exception(exc)
            raise
        pending.set_result(document)
        if not retain:
            self.clear(expected=pending)
        return document


_ACTIVE_DOCUMENT: ContextVar[_DocumentSlot | None] = ContextVar("active_html_document", default=None)


@contextmanager
def shared_document_scope() -> Iterator[None]:
    """Keep one read-only tree during one response's processing; never cross tasks."""
    slot = _DocumentSlot()
    token = _ACTIVE_DOCUMENT.set(slot)
    try:
        yield
    finally:
        slot.clear(close=True)
        _ACTIVE_DOCUMENT.reset(token)


def parse_html_shared(text: str) -> Any:
    """解析 HTML 并**在同一份内容上复用**上一次的结果（只读契约）。

    ★ 2026-11-27 实测（`books.toscrape` / `scrapethissite`）：一条页面在流水线里被
      解析 **2–3 次**（提取一次、链接发现一次，`auto-analyze` 里还要再来一次），
      而 HTML 解析占单页 CPU 的 **43%–60%**。同一份字节、同一棵只读树，解析多次
      是纯粹的重复劳动。

    ★ 流水线的一次响应内，同一解码正文和解析器的只读消费者共建一棵树。
      只保留摘要和解析结果，不持有正文副本；其他任务和改树的消费者不参与共建。

    ★ 消费者**不得修改**返回的树。要改就调 :func:`parse_html`。
    """
    global _SHARED_DOCUMENT
    slot = _ACTIVE_DOCUMENT.get()
    if slot is not None:
        encoded = text.encode("utf-8", errors="surrogatepass")
        retain = len(encoded) <= _MAX_RETAINED_HTML_BYTES
        digest = hashlib.sha256(encoded).digest()
        del encoded
        return slot.read(text, digest, retain=retain)
    # Historical single-entry path for callers outside a response scope.
    digest = hashlib.sha1(text.encode("utf-8", errors="replace"), usedforsecurity=False).digest()[:16]
    cached = _SHARED_DOCUMENT
    if cached is not None and cached[0] == digest:
        return cached[1]
    document = parse_html(text)
    _SHARED_DOCUMENT = (digest, document)
    return document


def clear_shared_document() -> None:
    """丢掉共享解析缓存（长跑进程/测试之间清理用）。"""
    global _SHARED_DOCUMENT
    slot = _ACTIVE_DOCUMENT.get()
    if slot is None:
        _SHARED_DOCUMENT = None
    else:
        slot.clear()


#: 编译后的 CSS 选择器缓存。
#:
#: **为什么需要**（2026-11-25 实测）：`Tag.select("h2 a")` 每次调用都会把选择器
#: 字符串重新解析一遍（soupsieve 的 `compile` 阶段），而提取循环里同一个选择器
#: 会对**每一条记录**重复调用 —— 2000 条记录 × 3 个字段就是 6000 次重复解析。
#:
#: 微基准（2000 条记录，每规则各 select 一次）：
#:
#:     select(str)   x1000   13.7 ms   (14 µs/次)
#:     预编译 select x1000    7.0 ms   ( 7 µs/次)   -> 1.94x
#:
#: 整页端到端（2000 条记录 × 3 字段）：216 ms -> 165 ms（**1.31x**）。
#:
#: 缓存以**选择器字符串**为键，跨页面复用；无效选择器缓存成 ``False``，
#: 避免每次都重新编译再失败。上限 512 条 —— 用户不太可能写出更多唯一选择器，
#: 而无限缓存在长跑进程（serve/worker）里是泄漏。
_SELECTOR_CACHE: dict[str, Any] = {}
_SELECTOR_CACHE_LIMIT = 512
_SELECTOR_CACHE_MISS = object()


def _compiled_selector(selector: str) -> Any:
    """返回 soupsieve 编译结果；不可编译时返回 ``False``（并缓存，不重复尝试）。"""
    cached = _SELECTOR_CACHE.get(selector, _SELECTOR_CACHE_MISS)
    if cached is not _SELECTOR_CACHE_MISS:
        return cached
    try:
        import soupsieve

        compiled: Any = soupsieve.compile(selector)
    except Exception:  # noqa: BLE001 - 非法选择器由调用方按页面降级处理
        compiled = False
    if len(_SELECTOR_CACHE) >= _SELECTOR_CACHE_LIMIT:
        _SELECTOR_CACHE.clear()
    _SELECTOR_CACHE[selector] = compiled
    return compiled


def selector_is_valid(selector: str) -> bool:
    """CSS 选择器语法是否合法（复用引擎自己的解析器，不另写一套）。

    为什么需要这个：`config.py` 要在**配置校验阶段**回答「这个 selector 能编译吗」，
    自己写正则猜语法会造出「校验说行、运行说不行」的第二套判据。

    实现只做一件事：走 `_compiled_selector` 的同一条路径，把「不可编译」
    翻译成布尔。缓存由 `_compiled_selector` 负责，重复调用不重复编译。

    不用 lxml/cssselect 的异常类型做判据：那会把「没装某个后端」误报成
    「选择器非法」。`soupsieve` 是解析 DOM 的既有依赖，它的编译失败就是语法失败。
    """
    if not selector or not selector.strip():
        return False
    return _compiled_selector(selector) is not False


def select_nodes(context: Any, selector: str) -> list[Any]:
    """按 CSS 选择器取节点。编译失败时退回原路径，让调用方看到真实异常。"""
    if not selector:
        return [context]
    if BeautifulSoup is not None and hasattr(context, "select"):
        compiled = _compiled_selector(selector)
        if compiled is not False:
            return list(compiled.select(context))
        # 编译失败：退回原路径，让它按既有降级语义抛给调用方。
        return list(context.select(selector))
    return _mini_select(context, selector)


def node_text(node: Any) -> str:
    if hasattr(node, "get_text"):
        return str(node.get_text(" ", strip=True))
    return str(node)


def node_attr(node: Any, name: str) -> str | None:
    if isinstance(node, MiniNode):
        return node.attrs.get(name.lower())
    if hasattr(node, "get"):
        value = node.get(name)
        if isinstance(value, list):
            return " ".join(map(str, value))
        return None if value is None else str(value)
    return None


def node_markup(node: Any) -> str:
    """Serialize either the optional BeautifulSoup tree or the built-in mini tree."""

    if isinstance(node, MiniNode):
        contents = "".join(html.escape(value, quote=False) if isinstance(value, str) else node_markup(value)
                           for value in node.contents)
        if node.tag == "document":
            return contents
        attributes = "".join(
            f' {html.escape(str(key))}="{html.escape(str(value), quote=True)}"'
            for key, value in node.attrs.items()
        )
        if node.tag in _MiniParser.VOID:
            return f"<{node.tag}{attributes}>"
        return f"<{node.tag}{attributes}>{contents}</{node.tag}>"
    return str(node)


def document_base_url(document: Any, fetched_url: str) -> str:
    """Use the first HTML base for resolving URLs, not as a new source or permission."""
    bases = select_nodes(document, "base[href]")
    if not bases:
        return fetched_url
    href = node_attr(bases[0], "href")
    return (canonicalize_url(fetched_url, href) if href else None) or fetched_url


def discover_links(document: Any) -> list[tuple[str, str, str]]:
    found: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str]] = set()
    for selector, attribute, kind in (
        ("a[href]", "href", "link"), ("iframe[src]", "src", "link"),
        ("img[src]", "src", "media"), ("source[src]", "src", "media"),
        ("video[src]", "src", "media"), ("audio[src]", "src", "media"),
    ):
        for node in select_nodes(document, selector):
            value = node_attr(node, attribute)
            if not value:
                continue
            # S2.5.34：伪协议链接（javascript:/mailto:/tel:/void(0)）直接过滤
            if _is_pseudo_protocol(value):
                continue
            # Only the authority is case insensitive, not the path or query.
            key = (kind, value.strip())
            if key in seen:
                continue  # 链接去重
            seen.add(key)
            found.append((value, node_text(node), kind))
    return found


def canonical_link(document: Any) -> str:
    """取页面声明的规范地址（`<link rel="canonical" href="...">`）；没有则空串。

    ## 为什么采集端要读它

    同一个内容在真实站点上通常有**多条入口**：

        /news/123                    ← 原始
        /news/123?utm_source=x       ← 已由归因参数剥离解决
        /news/123/                   ← 尾斜杠变体
        /m/news/123                  ← 移动版
        /amp/news/123                ← AMP 版

    站点自己用 `rel="canonical"` 声明了「哪一条才是正式的」。跟随链接时不读它，
    就会把同一篇正文按入口分别抓一遍 —— 这正是"跑了 50 页、结果一半是重复"的常见成因。

    ## 判据

    * **只认第一个** `link[rel=canonical]`（多个时规范要求取第一个，且多写通常意味配置错）；
    * **只返回声明值**，由调用方做补全与作用域裁决 —— 本函数不做任何改写；
    * 没有声明就返回空串（**不猜**：不拿 `og:url` 顶替，那是社交分享字段，语义不同）。
    """
    for node in select_nodes(document, 'link[rel="canonical"]'):
        value = node_attr(node, "href")
        if value and value.strip():
            return value.strip()
        # 缺 href 的声明是**坏声明**，跳过看下一个；直接 return "" 会把后面
        # 那条有效声明一起丢掉（实测：`<link rel="canonical"><link rel="canonical" href=...>`）。
    # rel 属性也可能写成多值（`rel="canonical alternate"`），大小写不敏感匹配一次。
    for node in select_nodes(document, "link"):
        rel = (node_attr(node, "rel") or "").lower().split()
        if "canonical" in rel:
            value = node_attr(node, "href")
            if value and value.strip():
                return value.strip()
            break
    return ""


def _is_pseudo_protocol(value: str) -> bool:
    """S2.5.34：伪协议/空协议链接识别（javascript:、mailto:、tel:、void(0) 等）。"""
    lowered = value.strip().casefold()
    if lowered.startswith(("javascript:", "mailto:", "tel:", "sms:", "data:", "file:", "about:")):
        return True
    if lowered.startswith(("javascript", "vbscript")) and "(" in lowered:
        return True
    if "void(0)" in lowered or "void (0)" in lowered:
        return True
    return False
