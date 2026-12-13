"""Compare two local HTML samples through auto-analyze; supply local page probe responses."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from omnicrawler.cli import main
from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.extraction.extractors import HTMLProcessor
from omnicrawler.fetching import page_probe

_URL = "https://example.org/catalog"
_PRICE = '<span class="price">{i}.00</span>'
_EXTRAS = '<div class="author">Author {i}</div><span class="date">2001-12-0{i}</span>'
_SIGNAL = '<div id="static-pagination"></div>'


def _cards(columns: str) -> str:
    rows = "".join(
        f'<article class="product" id="item-{i}"><h2>Product {i}</h2>{columns.format(i=i)}</article>'
        for i in range(1, 5)
    )
    return f"<html><body><main>{rows}</main>{_SIGNAL}</body></html>"


def _result(html: str, url: str = _URL) -> FetchResult:
    return FetchResult(
        CrawlRequest(_URL), url, 200, {"content-type": "text/html; charset=utf-8"}, html.encode(), 0,
    )


def _analyze(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, static: str, rendered: str, *,
    url: str = _URL, goal: str = "标题和价格", expected_calls: int = 1,
    force: bool = False, error: str = "", source: FetchResult | None = None,
) -> Path:
    original, output = tmp_path / "sample.html", tmp_path / "generated.yaml"
    original.write_text(static, encoding="utf-8")
    calls: list[tuple[str, bool]] = []

    def _response(target: str, *, force_browser: bool = False, **kwargs: object) -> tuple[FetchResult, bool, str]:
        calls.append((target, force_browser))
        if not force_browser and source is not None:
            return source, False, ""
        return _result(rendered, url), not error, error

    monkeypatch.setattr(page_probe, "fetch_analysis_page", _response)
    args = ["auto-analyze", _URL if source else str(original), "--url", _URL, "-o", str(output)]
    if goal:
        args += ["--request", f"从 {_URL} 抓取{goal}，导出 CSV"]
    if force:
        args.append("--always-browser")
    try:
        main(args)
    finally:
        assert calls == ([(_URL, False)] if source else []) + [(_URL, True)] * expected_calls
        assert original.read_text(encoding="utf-8") == static
    return output


@pytest.mark.parametrize("prefer_render", [False, True])
@pytest.mark.parametrize("use_url", [False, True])
def test_requested_fields_win_and_replay_on_each_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], prefer_render: bool, use_url: bool,
) -> None:
    complete, other = _cards(_PRICE), _cards(_EXTRAS)
    pair = (other, complete) if prefer_render else (complete, other)
    path = _analyze(tmp_path, monkeypatch, *pair, source=_result(pair[0]) if use_url else None)
    raw = path.read_text(encoding="utf-8")
    config = load_config(path)
    assert config.section("source")["kind"] == ("browser" if prefer_render else "crawl")
    assert config.section("source")["seeds"] == [_URL]
    assert "需求字段" in raw.splitlines()[0]
    assert "静态 HTML 里没有业务数据" not in raw
    assert "field_substitutions" not in raw
    assert all(rule["required"] for rule in config.section("extract")["fields"].values())
    assert [record.data for record in HTMLProcessor(config).process(_result(complete)).records] == [
        {"标题": f"Product {i}", "价格": f"{i}.00"} for i in range(1, 5)
    ]
    err = capsys.readouterr().err
    assert "需求字段" in err and "Product 1" not in err and "Author 1" not in err
    assert "静态首屏只有部分数据" not in err and "运行期已改用浏览器抓取" not in err


@pytest.mark.parametrize("change", [
    "id_missing", "id_changed", "id_duplicate", "title_changed", "narrower", "placeholder", "constant",
    "empty", "second_match", "different_page", "login", "consent", "force", "all_missing",
    "nested", "bad_source", "duplicate_title", "one_stub", "alias", "moved_id", "hidden",
    "ancestor", "inner", "complex", "template", "styles", "external_css", "details", "inline",
])
def test_no_rescue_without_comparable_complete_sample(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    html = _cards(_PRICE)
    edits = {
        "id_missing": (' id="item-2"', ""),
        "id_changed": ("item-3", "other-3"),
        "id_duplicate": ("item-3", "item-4"),
        "title_changed": ("Product 3", "Other 3"),
        "narrower": (
            '<article class="product" id="item-2"><h2>Product 2</h2><span class="price">2.00</span></article>', "",
        ),
        "placeholder": ("3.00", "{{price}}"),
        "empty": ("3.00", "  "),
        "second_match": ("3.00", '3.00</span><span class="price">4.00'),
        "nested": ('<span class="price">3.00</span>', '<aside><span class="price">3.00</span></aside>'),
        "hidden": ('<span class="price">3.00', '<span class="price" hidden>3.00'),
        "one_stub": ("3.00", "TBD"),
        "ancestor": ("<main>", "<main hidden>"),
        "inner": ("3.00", "<em hidden>3.00</em>"),
        "complex": ("3.00", "<em>3.00</em>"),
        "template": ("<main>", "<template><main>"),
        "styles": ("<body>", "<head><style>.price { display:none }</style></head><body>"),
        "external_css": ("<body>", '<head><link rel="stylesheet" href="/test.css"></head><body>'),
        "details": ("<main>", "<details><main>"),
        "inline": ("<main>", '<main style="opacity:0">'),
        "login": ("</body>", '<form><input type="password"></form></body>'),
        "consent": ("</body>", '<div class="cookie-banner"></div></body>'),
    }
    if change in edits:
        html = html.replace(*edits[change])
    if change == "constant":
        html = _cards('<span class="price">TBD</span>')
    if change == "all_missing":
        html = _cards('<div class="author">Author {i}</div>')
    static = _cards(_EXTRAS)
    if change == "duplicate_title":
        static, html = (page.replace("Product 2", "Product 1") for page in (static, html))
    if change == "moved_id":
        html = html.replace("item-2", "item-X").replace("item-3", "item-2").replace("item-X", "item-3")
    source = _result(static)
    source.status = 304
    with pytest.raises(SystemExit) as exc:
        _analyze(tmp_path, monkeypatch, static, html,
                 source=source if change == "bad_source" else None,
                 goal="标题和单价" if change == "alias" else "标题和价格",
                 url=_URL + "/else" if change == "different_page" else _URL, force=change == "force")
    assert exc.value.code == 3
    assert not (tmp_path / "generated.yaml").exists()


@pytest.mark.parametrize(("goal", "rendered", "winner"), [
    ("", _EXTRAS, "browser"),
    ("标题和价格", _PRICE + _EXTRAS, "browser"),
    ("标题和价格", _PRICE, "crawl"),
])
def test_unrequested_and_already_covered_cases_keep_original_ranking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, goal: str, rendered: str, winner: str,
) -> None:
    path = _analyze(tmp_path, monkeypatch, _cards(_PRICE), _cards(rendered), goal=goal)
    text = path.read_text(encoding="utf-8")
    assert yaml.safe_load(text)["source"]["kind"] == winner
    assert "需求字段" not in text.splitlines()[0]


def test_no_added_probe_for_strong_static_even_if_requested_field_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(SystemExit) as exc:
        _analyze(tmp_path, monkeypatch, _cards(_EXTRAS).replace(_SIGNAL, ""), _cards(_PRICE), expected_calls=0)
    assert exc.value.code == 3


def test_original_probe_error_not_hidden(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(SystemExit) as exc:
        _analyze(tmp_path, monkeypatch, _cards(_PRICE), _cards(_EXTRAS), error="probe failed")
    assert exc.value.code == 1
    assert not (tmp_path / "generated.yaml").exists()
