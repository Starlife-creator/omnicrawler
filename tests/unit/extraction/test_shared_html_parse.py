"""页面解析只做一次（2026-11-27）。

## 为什么

一条页面在流水线里被 **HTML 解析 2–3 次**：

1. `HTMLProcessor.process` 解析一次（提取字段）；
2. `GenericSource.discover` 又解析一次（找链接）；
3. `auto-analyze` 的 `verify_config` 再解析一次（试跑验证）。

而 HTML 解析占单页 CPU 的 **43%–60%**（实测：204 KB 页面 53–59 ms/次）。
同一份字节、同一棵只读树，解析三次是纯粹的重复劳动。

## 判据纪律

★ 共享缓存必须**不影响正确性**，所以三条一起钉住：

* 命中条件按**内容摘要**，不按对象身份（流水线拿 FetchResult、用户侧拿 str）；
* `parse_html` 保持"独占"语义（调用方可能 `decompose()` 节点 —— `change_detector` 就是）；
* 只读消费者才用 `parse_html_shared`；改树的消费者继续用 `parse_html`。
"""

from __future__ import annotations

import time
from pathlib import Path

from omnicrawler.extraction import html_tools

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "real_sites"


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8", errors="replace")


def test_same_content_returns_the_same_tree() -> None:
    html_tools.clear_shared_document()
    first = html_tools.parse_html_shared("<html><body><p>x</p></body></html>")
    second = html_tools.parse_html_shared("<html><body><p>x</p></body></html>")
    assert first is second, "同一份内容却重新解析了"


def test_different_content_forces_a_reparse() -> None:
    """★ 判据是内容摘要：内容变了必须重解析，否则会返回上一页的树。"""
    html_tools.clear_shared_document()
    first = html_tools.parse_html_shared("<html><body><p>one</p></body></html>")
    second = html_tools.parse_html_shared("<html><body><p>two</p></body></html>")
    assert first is not second
    assert "two" in second.get_text()


def test_parse_html_always_returns_a_fresh_tree() -> None:
    """★ `parse_html` 必须保持**独占**语义 —— 调用方会 decompose 节点。

    这条是安全性守卫：把 `parse_html` 也改成缓存，`change_detector` 的
    `node.decompose()` 会污染下一次解析（症状极隐蔽：第二次提取少一块内容）。
    """
    html = "<html><body><p>x</p></body></html>"
    first = html_tools.parse_html(html)
    second = html_tools.parse_html(html)
    assert first is not second, "parse_html 返回了共享树，调用方改它会互相污染"
    # 改第一棵树的节点，第二棵不受影响
    for node in first.find_all("p"):
        node.decompose()
    assert second.find("p") is not None


def test_shared_tree_survives_a_discovery_pass() -> None:
    """真实链路：提取 → 链接发现，两次拿到的是**同一棵**树且都正确。"""
    import tempfile

    from omnicrawler.core.config import AppConfig
    from omnicrawler.core.models import CrawlRequest, FetchResult
    from omnicrawler.extraction.extractors import HTMLProcessor
    from omnicrawler.sources.sources import GenericSource

    html = _fixture("books_main.html")
    raw = {
        "project": {"name": "t"},
        "source": {"kind": "crawl", "seeds": ["https://books.toscrape.com/"]},
        "extract": {
            "mode": "html",
            "item_selector": "article.product_pod",
            "fields": {"标题": {"selector": "h3 a", "attr": "title"}},
        },
    }
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        config = AppConfig(root / "c.yaml", root, raw, root / "work")
        result = FetchResult(
            CrawlRequest("https://books.toscrape.com/"),
            "https://books.toscrape.com/",
            200,
            {"content-type": "text/html; charset=utf-8"},
            html.encode("utf-8"),
            0.01,
        )
        html_tools.clear_shared_document()
        records = HTMLProcessor(config).process(result).records
        links = GenericSource(config).discover(result)
    assert len(records) >= 20, len(records)
    assert links, "共享解析后链接发现拿不到链接了"


def test_reuse_is_much_cheaper_than_parsing_again() -> None:
    """量级护栏：命中缓存应是"算一次摘要"，重解析则要几十毫秒。

    ★ 阈值取 10 倍余量，只守"确实没在重解析"。
    """
    html = _fixture("scrapethissite_simple.html")
    html_tools.clear_shared_document()
    html_tools.parse_html_shared(html)
    started = time.perf_counter()
    html_tools.parse_html_shared(html)
    hit_ms = (time.perf_counter() - started) * 1000
    started = time.perf_counter()
    html_tools.parse_html(html)
    fresh_ms = (time.perf_counter() - started) * 1000
    assert hit_ms * 10 < fresh_ms, (
        f"命中 {hit_ms:.3f} ms vs 重新解析 {fresh_ms:.1f} ms —— 看起来没跳过解析"
    )


def test_response_scopes_do_not_share_identical_documents_across_tasks():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    html = "<table><tr><td>same-text-but-separate-task</td></tr></table>"
    barrier = Barrier(2)

    def task():
        with html_tools.shared_document_scope():
            doc = html_tools.parse_html_shared(html)
            barrier.wait(timeout=6)
            assert html_tools.parse_html_shared(html) is doc
            return doc

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = tuple(pool.map(lambda _: task(), range(2)))
    assert a is not b
    with html_tools.shared_document_scope():
        assert html_tools.parse_html_shared(html) is not a


def test_response_scope_interleaving_and_parser_identity(monkeypatch):
    snippet = "<div><h3>Title</h3></div>"
    with html_tools.shared_document_scope():
        original = html_tools.parse_html_shared(snippet)
        other = html_tools.parse_html_shared("<p>other</p>")
        assert other is not original
        assert html_tools.parse_html_shared(snippet) is original
        with monkeypatch.context() as override:
            override.setattr(html_tools, "BeautifulSoup", None)
            assert isinstance(html_tools.parse_html_shared(snippet), html_tools.MiniNode)
        assert html_tools.parse_html_shared(snippet) is original
        # The independent mutating path must never receive the shared projection.
        assert html_tools.parse_html(snippet) is not original


def test_response_scope_clear_and_late_context_do_not_retain_old_tree(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from contextvars import copy_context
    from threading import Event

    snippet = "<div>one</div>"
    started, release = Event(), Event()
    original = html_tools.parse_html

    def paused(text):
        if not started.is_set():
            started.set()
            assert release.wait(5)
        return original(text)

    monkeypatch.setattr(html_tools, "parse_html", paused)
    with html_tools.shared_document_scope(), ThreadPoolExecutor(max_workers=1) as pool:
        context = copy_context()
        work = pool.submit(context.run, html_tools.parse_html_shared, snippet)
        try:
            assert started.wait(5)
            html_tools.clear_shared_document()
            new = html_tools.parse_html_shared(snippet)
        finally:
            release.set()
        assert work.result(timeout=5) is not new
        assert html_tools.parse_html_shared(snippet) is new
    late = context.run(html_tools.parse_html_shared, snippet)
    assert late is not new
    assert context.run(html_tools.parse_html_shared, snippet) is not late


def test_response_scope_failed_parse_can_be_retried(monkeypatch):
    import pytest

    def broken(text):
        raise ValueError("incomplete document")

    with html_tools.shared_document_scope():
        with monkeypatch.context() as override:
            override.setattr(html_tools, "parse_html", broken)
            with pytest.raises(ValueError, match="incomplete"):
                html_tools.parse_html_shared("<p>x</p>")
        fresh = html_tools.parse_html_shared("<p>x</p>")
        assert html_tools.parse_html_shared("<p>x</p>") is fresh


def test_response_scope_cancelled_subscriber_leaves_shared_work_for_peers(monkeypatch):
    import asyncio
    import gc
    import weakref
    from threading import Event

    started, release = Event(), Event()
    original = html_tools.parse_html
    calls = []

    def paused(text):
        calls.append(None)
        started.set()
        assert release.wait(5)
        return original(text)

    async def observe():
        with html_tools.shared_document_scope():
            def subscribe():
                return asyncio.create_task(asyncio.to_thread(html_tools.parse_html_shared, "<p>same</p>"))

            first = subscribe()
            try:
                assert await asyncio.to_thread(started.wait, 5)
                survivors = [subscribe() for _ in range(3)]
                await asyncio.sleep(0)
                first.cancel()
            finally:
                release.set()
            results = await asyncio.gather(first, *survivors, return_exceptions=True)
            assert isinstance(results[0], asyncio.CancelledError)
            assert all(item is results[1] for item in results[1:])
            assert html_tools.node_text(results[1]) == "same"
            return weakref.ref(results[1])

    monkeypatch.setattr(html_tools, "parse_html", paused)
    released = asyncio.run(observe())
    gc.collect()
    assert released() is None
    assert len(calls) == 1


def test_response_scope_oversized_tree_and_text_are_not_retained(monkeypatch):
    import gc
    import weakref

    class Sample(str):
        pass

    monkeypatch.setattr(html_tools, "_MAX_RETAINED_HTML_BYTES", 16)
    with html_tools.shared_document_scope():
        small = Sample("<p>small</p>")
        text_ref = weakref.ref(small)
        cached = html_tools.parse_html_shared(small)
        del small
        gc.collect()
        assert text_ref() is None
        assert html_tools.parse_html_shared("<p>small</p>") is cached
        cached_ref = weakref.ref(cached)
        del cached
        html_tools.clear_shared_document()
        gc.collect()
        assert cached_ref() is None
        # 11 characters but 19 UTF-8 bytes. Retention is not based on len(str).
        big = Sample("<p>中文样本</p>")
        document = html_tools.parse_html_shared(big)
        assert html_tools.parse_html_shared(big) is not document
        tree_ref = weakref.ref(document)
        del document
        gc.collect()
        assert tree_ref() is None


def test_response_scope_builder_failure_unblocks_waiter_and_allows_retry(monkeypatch):
    from concurrent.futures import Future, ThreadPoolExecutor
    from contextvars import copy_context
    from threading import Event

    import pytest

    started, waiting = Event(), Event()

    class ObservableFlight(Future):
        def result(self, timeout=None):
            waiting.set()
            return super().result(timeout=5)

    def broken(text):
        started.set()
        assert waiting.wait(5)
        raise ValueError("test parse failed")

    with html_tools.shared_document_scope(), ThreadPoolExecutor(max_workers=2) as pool:
        with monkeypatch.context() as replace:
            replace.setattr(html_tools, "Future", ObservableFlight)
            replace.setattr(html_tools, "parse_html", broken)
            owner = pool.submit(copy_context().run, html_tools.parse_html_shared, "<p>x</p>")
            assert started.wait(5)
            reader = pool.submit(copy_context().run, html_tools.parse_html_shared, "<p>x</p>")
            for submitted in (owner, reader):
                with pytest.raises(ValueError, match="test parse failed"):
                    submitted.result(timeout=7)
        document = html_tools.parse_html_shared("<p>x</p>")
        assert html_tools.node_text(document) == "x"
