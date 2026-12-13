"""An explicit terminal detail contract is not a global render override."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from omnicrawler.core.config import AppConfig, load_config, validate_config
from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.pipeline._run import _comparison_scope
from omnicrawler.sources.sources import GenericSource

ROOT = "https://catalog.test/index"
LINK = '<a href="/item/001">First</a>'


def _config(tmp_path: Path) -> AppConfig:
    task = {
        "project": {"name": "detail", "workspace": "work"},
        "source": {"kind": "crawl", "seeds": [ROOT], "http_first_detail_paths": ["/item"]},
        "crawl": {"max_depth": 1},
        "browser": {"capture_api_responses": False},
        "extract": {"mode": "html", "item_selector": "article",
                    "fields": {"id": {"selector": ".id", "required": True}}},
    }
    path = tmp_path / "task.yaml"
    path.write_text(json.dumps(task), encoding="utf-8")
    return load_config(path)


def _parent(html: str = LINK) -> FetchResult:
    upgrade = {"escalated_from": "http", "escalation_reason_code": "javascript_shell"}
    request = CrawlRequest(ROOT, render=True, meta={"root_url": ROOT, **upgrade})
    return FetchResult(request, ROOT, 200, {"content-type": "text/html"}, html.encode(), 0.01, upgrade)


def test_choice_changes_only_the_eligible_transport(tmp_path):
    config = _config(tmp_path)
    assert not validate_config(config, strict=True)[0]
    original_scope = _comparison_scope(config)
    (detail,) = GenericSource(config).discover(_parent())
    assert not detail.render
    del config.raw["source"]["http_first_detail_paths"]
    assert _comparison_scope(config) != original_scope
    (inherited,) = GenericSource(config).discover(_parent())
    assert inherited.render
    assert detail.fingerprint == inherited.fingerprint
    assert detail.priority == inherited.priority
    assert detail.meta == inherited.meta
    assert detail.parent_url == ROOT and detail.depth == 1


@pytest.mark.parametrize("bad", [
    None, True, "/item", [4], ["item"], ["/"], ["/item/"], ["//other.test/item"],
    ["/a/../item"], ["/./item"], ["/a//item"], ["/i%2Fitem"], ["/item*"], ["/x?q"], ["/x#frag"],
    ["/" + "x" * 256], ["/item"] * 33,
])
def test_invalid_detail_path_declarations_are_rejected(tmp_path, bad):
    config = _config(tmp_path)
    config.raw["source"]["http_first_detail_paths"] = bad
    errors, _ = validate_config(config, strict=True)
    assert any("http_first_detail_paths" in error for error in errors)


@pytest.mark.parametrize(("section", "overrides"), [
    ("source", {"kind": "browser"}), ("source", {"kind": "focused"}),
    ("source", {"login": {"form": "login"}}), ("source", {"auth_check": {"selector": "main"}}),
    ("source", {"pagination": {"type": "link-header"}}),
    ("source", {"seed_template_overrides": {ROOT: "other"}}),
    ("source", {"seeds": [{"url": ROOT, "render": True}]}),
    ("browser", {"actions": [{"action": "scroll"}]}), ("browser", {"capture_api_responses": True}),
    ("browser", {"readiness": {"selector": ".ready"}}), ("browser", {"persist_profile": True}),
    ("auth", {"provider": "test"}), ("session", {"persist_cookies": True}),
    ("http", {"auto_browser_fallback": False}), ("http", {"headers": {"X-Account": "test"}}),
    ("crawl", {"max_depth": 2}), ("crawl", {"allow_write_patterns": ["/"]}),
    ("extract", {"mode": "auto"}), ("extract", {"parser": "custom"}),
    ("extract", {"fields": {}}), ("extract", {"fields": {"id": {"selector": ".id"}}}),
    ("extract", {"fields": {"id": {"required": True, "selector": ".id", "default": "unknown"}}}),
    ("extract", {"fields": {"id": {"required": True, "selector": ".id", "source": "browser_response"}}}),
    ("source", {"seeds": ["https://person@catalog.test/index"]}),
    ("browser", {"api_capture_origins": ["https://assets.test"]}),
    ("plugins", {"enabled_market_plugins": ["custom"]}), ("updates", {"enabled": True}),
])
def test_ineligible_tasks_keep_the_browser(tmp_path, section, overrides):
    config = _config(tmp_path)
    config.raw[section].update(overrides)
    (detail,) = GenericSource(config).discover(_parent())
    assert detail.render


@pytest.mark.parametrize("reason", ["no-proof", "explicit", "other", "post", "headers", "redirect", "error"])
def test_only_an_automatic_shell_parent_is_eligible(tmp_path, reason):
    config = _config(tmp_path)
    page = _parent()
    if reason == "no-proof":
        page.meta.clear()
    elif reason == "explicit":
        page.request.meta = {"root_url": ROOT}
    elif reason == "other":
        page.meta["escalation_reason_code"] = "other"
        page.request.meta["escalation_reason_code"] = "other"
    elif reason == "post":
        page.request.method = "POST"
    elif reason == "headers":
        page.request.headers = {"X-Account": "test"}
    elif reason == "redirect":
        page.final_url = "https://redirect.test/index"
    else:
        page.status = 403
    (detail,) = GenericSource(config).discover(page)
    assert detail.render


@pytest.mark.parametrize("href", [
    "/item", "/items/1", "/ITEM/1", "/item/1/", "/item/one/1", "/item/1?q=2",
    "/item/1?utm_source=source", "/item/1#fragment", "/item/%2f", "/other/../item/1",
    "http://catalog.test/item/1", "https://other.test/item/1", "https://catalog.test:444/item/1",
])
def test_lookalikes_are_not_details(tmp_path, href):
    page = _parent(f'<a href="{href}">First</a>')
    (detail,) = GenericSource(_config(tmp_path)).discover(page)
    assert detail.render


@pytest.mark.parametrize("extra", [
    '<a download href="/item/001">File</a>', '<a href="/item/001?utm_source=s">Attributed</a>',
    '<a onclick="return false" href="/item/001">Action</a>', '<link rel="next" href="/item/001">',
])
def test_ambiguous_aliases_do_not_change_routes(tmp_path, extra):
    (child,) = GenericSource(_config(tmp_path)).discover(_parent(LINK + extra))
    assert child.render


def test_same_url_marked_as_pagination_wins_even_without_priority(tmp_path):
    config = _config(tmp_path)
    page = _parent(LINK + '<a rel="Next" href="/item/001">Next</a><a href="/item/002">Second</a>')
    first, second = GenericSource(config).discover(page)
    assert first.render and not second.render
    assert "_priority_next" not in first.meta


def test_priority_control_and_assets_are_independent(tmp_path):
    config = _config(tmp_path)
    config.raw["crawl"].update(strategy="priority", priority_pagination={"after": 2, "selector": "a.more"},
                               priority_detail_paths=["/item"])
    config.raw["download"].update(enabled=True)
    page = _parent(LINK + '<a class="more" href="/item/002">Continue</a>'
                   '<a href="/item/003.pdf">Document</a><iframe src="/item/004"></iframe>')
    detail, turn, pdf, frame = GenericSource(config).discover(page)
    assert not detail.render and turn.render and turn.meta["_priority_next"]
    assert pdf.kind == "asset" and pdf.render and frame.render
    del config.raw["source"]["http_first_detail_paths"]
    assert all(child.render for child in GenericSource(config).discover(page))


@pytest.mark.parametrize("alias", [
    "/item/001", "https://catalog.test/item/001", "/item/001#fragment", "/item/001?utm_source=ref",
])
def test_frame_alias_blocks_only_its_own_detail_route(tmp_path, alias):
    config = _config(tmp_path)
    page = _parent(f'<iframe src="{alias}"></iframe>' + LINK + '<a href="/item/002">Second</a>')
    ambiguous, plain = GenericSource(config).discover(page)
    assert ambiguous.render and not plain.render
    del config.raw["source"]["http_first_detail_paths"]
    original, peer = GenericSource(config).discover(page)
    assert original.render and peer.render
    assert ambiguous.fingerprint == original.fingerprint and plain.fingerprint == peer.fingerprint
    assert ambiguous.meta == original.meta and ambiguous.parent_url == original.parent_url


def test_distinct_frame_query_does_not_veto_a_plain_detail(tmp_path):
    config = _config(tmp_path)
    page = _parent(LINK + '<iframe src="/item/001?view=other"></iframe>')
    plain, frame = GenericSource(config).discover(page)
    assert not plain.render and frame.render and plain.fingerprint != frame.fingerprint


@pytest.mark.parametrize("options,expected", [
    ({"selectors": []}, []),
    ({"selectors": [".alternate"]}, [{"id": "alt"}]),
    ({"selectors": [{"selector": ".missing", "default": "fallback"}]}, [{"id": "fallback"}]),
    ({"xpath": ".//span[@class='alternate']"}, [{"id": "alt"}]),
])
def test_shadowed_required_css_is_not_a_detail_contract(tmp_path, options, expected):
    from omnicrawler.extraction.extractors import HTMLProcessor

    if "xpath" in options:
        pytest.importorskip("lxml.html")
    config = _config(tmp_path)
    config.raw["extract"]["fields"]["id"].update(options)
    assert not validate_config(config, strict=True)[0]
    child, = GenericSource(config).discover(_parent())
    body = b'<article><span class="id">001</span><span class="alternate">alt</span></article>'
    response = FetchResult(child, child.url, 200, {"content-type": "text/html"}, body, 0.01)
    rows = HTMLProcessor(config).process(response).records
    assert [r.data for r in rows] == expected
    assert child.render


@pytest.mark.parametrize("overrides", [{"embedded_json": {}}, {"item_selector": "  "}])
def test_inactive_html_row_selector_does_not_authorize_http(tmp_path, overrides):
    config = _config(tmp_path)
    config.raw["extract"].update(overrides)
    assert not validate_config(config, strict=True)[0]
    child, = GenericSource(config).discover(_parent())
    assert child.render


@pytest.mark.parametrize("fields", [
    {"a": {"selector": ".id", "selectors": [".id"], "required": True}},
    {"a": {"selector": ".id", "selectors": [{"selector": ".id"}], "required": True}},
    {"a": {"selector": ".id", "selectors": [".alternate"], "required": True},
     "b": {"selector": ".title", "required": True}},
])
def test_an_effective_plain_required_selector_still_qualifies(tmp_path, fields):
    config = _config(tmp_path)
    config.raw["extract"]["fields"] = fields
    child, = GenericSource(config).discover(_parent())
    assert not child.render
