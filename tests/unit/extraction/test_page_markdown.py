"""Bounded source selection, Markdown formatting, and safe reader-facing links."""
from __future__ import annotations

import pytest

from omnicrawler.extraction.page_markdown import render_page
from omnicrawler.quality.delivery_privacy import DeliveryPrivacy


def _render(html, *, base="https://example.invalid/articles/story"):
    return render_page(html, base_url=base, sanitize=DeliveryPrivacy(enabled=True).sanitize)


def test_multiple_articles_keep_whole_main_and_semantic_header():
    markdown, choice = _render("""<body><header>Global UI</header><main>
        <header><h1>Roundup</h1></header><article><p>Alpha</p></article>
        <article><p>Beta</p></article></main><aside>More UI</aside></body>""")
    assert choice == "main"
    assert all(item in markdown for item in ("# Roundup", "Alpha", "Beta"))
    assert "Global UI" not in markdown and "More UI" not in markdown


def test_named_content_fallback_offline_links_and_non_executable_text():
    markdown, choice = _render("""<body><p>Unselected</p><div id="main-content">
       <h1>Report</h1><p><a href="../docs/FAQ(test)">FAQ</a></p>
       <p><a href="file:///private/fixture">local</a> <a href="javascript:void(0)">expression</a>
       <a href="https://a:b@example.invalid/data">credentialed</a> <a href="/download?k=1">query</a></p>
       <p>literal ![look](https://example.invalid/p.png) &lt;img src=x&gt;</p>
       <div style="display:none !important">Hidden</div><img alt="Diagram" src="https://example.invalid/track">
       <ol><li>a</li><li>b</li><li>c</li><li>d</li></ol>
       <!-- notebook comment --></div></body>""")
    assert choice == "content-marker"
    assert "[FAQ](https://example.invalid/docs/FAQ%28test%29)" in markdown
    assert "local" in markdown and "expression" in markdown
    assert "\\!\\[look\\]" in markdown and "&lt;img src=x&gt;" in markdown
    assert "Diagram" in markdown and "3. c" in markdown and "4. d" in markdown
    for dropped in ("Unselected", "file://", "void(0)", "a:b@", "?k=", "/track", "Hidden", "notebook comment"):
        assert dropped not in markdown


def test_only_noise_is_not_reported_as_page():
    assert _render("<html><body><nav>N</nav><div hidden>Secret</div></body></html>") == ("", "body-fallback")


def test_offline_heuristics_refuse_unbounded_dom_and_cross_node_privacy(monkeypatch):
    with pytest.raises(ValueError, match="跨标签"):
        _render("<p>reader@<span>example.invalid</span> end.</p>")
    monkeypatch.setattr("omnicrawler.extraction.page_markdown._MAX_DOM_NODES", 5)
    with pytest.raises(ValueError, match="限额"):
        _render("<p>paragraph</p>" * 10)


def test_missing_html_extra_has_actionable_error(monkeypatch):
    monkeypatch.setattr("omnicrawler.extraction.page_markdown.BeautifulSoup", None)
    with pytest.raises(ValueError, match="html 扩展"):
        _render("<h1>Read</h1>")


@pytest.mark.parametrize("root_class", [
    "vector-feature-language-in-main-menu-disabled",
    "site-navigation-preferences",
])
def test_sitewide_chrome_class_does_not_remove_document(root_class):
    markdown, choice = _render(f"""<!doctype html><html class="{root_class}">
        <body class="layout-with-menu"><nav>Global menu noise</nav><main>
        <article><h1>Offline encyclopedia fixture</h1><p>Real introduction.</p>
        <h2>History</h2><p>History text.</p>
        <h2>Methods</h2><p>Methods text.</p>
        <div class="cookie-banner">Cookie banner noise</div>
        <div aria-hidden="true">Hidden noise</div>
        </article></main><footer>Footer noise</footer></body></html>""")
    assert choice == "article"
    assert all(s in markdown for s in ("# Offline encyclopedia fixture", "## History", "## Methods"))
    assert "noise" not in markdown


def test_explicitly_hidden_document_is_not_revealed_by_root_guard():
    assert _render('<html class="site-menu" hidden><body><p>Hidden page</p></body></html>')[0] == ""
