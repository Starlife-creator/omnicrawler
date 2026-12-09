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


def _long_paragraph(label):
    return f"<p>{label}. " + (
        "The team compared the observations from each district and documented the differences "
        "between the records before preparing the handover for independent review."
    ) + "</p>"


def test_plain_legacy_article_keeps_sections_but_not_neighbor_promotions():
    paragraphs = "".join(_long_paragraph(word) for word in ("Introduction", "Findings", "Conclusion"))
    markdown, reason = _render(f"""<body class="site-navigation-preferences">
       <div><a href="/a">Unrelated directory</a></div><div class="v9">
       <header><h1>Field report</h1></header><section><h2>Study notes</h2>{paragraphs}</section>
       <a href="/details">Permalink</a><a href="/private?session=1">Private link</a>
       <p>Contact reader@example.invalid</p><div hidden>Invisible text</div></div>
       <div>Unrelated subscription offer</div></body>""")
    assert reason == "legacy-prose"
    for expected in ("# Field report", "## Study notes", "Introduction", "Findings", "Conclusion",
                     "[Permalink](https://example.invalid/details)", "Private link"):
        assert expected in markdown
    for absent in ("Unrelated", "session=1", "reader@example.invalid", "Invisible"):
        assert absent not in markdown


def test_ambiguous_legacy_peers_fall_back_without_dropping_sections():
    p = _long_paragraph("Observation") * 3
    _, reason = _render(f"<body><div><h1>Alpha</h1>{p}</div><div><h1>Beta</h1>{p}</div></body>")
    assert reason == "body-fallback"
    markdown, reason = _render(f"""<body><p>Before both</p><div>
       <div><h1>Alpha</h1>{p}</div><div><h2>Beta</h2>{p}</div></div><p>After both</p></body>""")
    assert reason == "body-fallback"
    assert all(v in markdown for v in ("Before both", "# Alpha", "## Beta", "After both"))


@pytest.mark.parametrize("content", [
    "<p>First.</p><p>Second.</p><p>Third.</p>",
    "".join(f"<div><h2><a href='/n{i}'>Card {i}</a></h2>{_long_paragraph('Teaser')}</div>" for i in range(4)),
    "<ul>" + ("<li>" + _long_paragraph("Item") + "</li>") * 4 + "</ul>",
    _long_paragraph("Linked words").replace("<p>", "<p><a href='/n'>").replace("</p>", "</a></p>") * 4,
])
def test_short_link_heavy_and_listing_legacy_pages_stay_whole(content):
    md, reason = _render(f"<body><div><h1>Roundup</h1>{content}</div><p>Keep surrounding context</p></body>")
    assert reason == "body-fallback" and "Keep surrounding context" in md


def test_structural_markers_take_precedence_over_legacy_and_privacy_remains_fail_closed():
    p = _long_paragraph("Evidence") * 3
    md, reason = _render(f"<body><main><p>Keep preamble</p><div><h1>Headline</h1>{p}</div></main></body>")
    assert reason == "main" and "Keep preamble" in md
    with pytest.raises(ValueError, match="跨标签"):
        _render(f"<div><h1>Report</h1>{p}<p>reader@<span>example.invalid</span></p></div>")


def test_deep_nested_wrappers_are_one_region_and_hidden_prose_does_not_qualify():
    p = _long_paragraph("Full paragraph") * 3
    md, reason = _render("<body>" + "<div>" * 180 + f"<h1>Report</h1>{p}" + "</div>" * 180 + "</body>")
    assert reason == "legacy-prose" and "Full paragraph" in md
    md, reason = _render(f"<body><div><h1>Report</h1><div hidden>{p}</div></div><p>Outside</p></body>")
    assert reason == "body-fallback" and "Outside" in md and "Full paragraph" not in md


def test_table_cell_line_breaks_separate_values_but_inline_fragments_still_join():
    markdown, choice = _render('''<article><h1>Survey</h1><table>
       <tr><th>Values</th><th>Location</th><th>ID</th></tr>
       <tr><td>10<br><br> 20</td><td><p>Unit 12</p><div> Block B </div>West</td><td>AB<span>00</span><strong>7</strong></td></tr>
       <tr><td><p>3</p><p>4</p></td><td></td><td>X</td></tr>
       </table></article>''')
    assert choice == "article"
    assert "| 10 20 | Unit 12 Block B West | AB007 |" in markdown
    assert "| 3 4 |  | X |" in markdown
