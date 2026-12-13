"""The field probe cannot grant access or imply cross-representation equivalence."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from omnicrawler.core.config import load_config, validate_config
from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.extraction.extractors import HTMLProcessor
from omnicrawler.fetching.browser_fetcher import BrowserFetcher
from omnicrawler.pipeline._run import _comparison_scope
from omnicrawler.sources.sources import GenericSource


@pytest.fixture
def config(tmp_path):
    raw = {
        "project": {"name": "rows", "workspace": "work"},
        "source": {"kind": "static_html", "seeds": ["https://example.invalid/list"]},
        "http": {"render_missing_fields": ["price"]},
        "browser": {"capture_api_responses": False},
        "extract": {"mode": "html", "item_selector": "article",
                    "fields": {"sku": {"selector": "b", "required": True},
                               "price": {"selector": "i", "required": True}},
                    "processor_options": {"collection_contract": {"empty_selector": "p.empty"}}},
        "updates": {"identity_fields": ["sku"]},
    }
    path = tmp_path / "task.yaml"
    path.write_text(json.dumps(raw), encoding="utf-8")
    return load_config(path)


def test_field_contract_opt_in_does_not_mutate_legacy_plans(config):
    assert not validate_config(config, strict=True)[0]
    digest = _comparison_scope(config)
    config.raw["http"].pop("render_missing_fields")
    original = _comparison_scope(config)
    assert original != digest
    assert not validate_config(config, strict=True)[0]
    assert "render_missing_fields" not in config.section("http")
    assert _comparison_scope(config) == original


@pytest.mark.parametrize(("section", "key", "value"), [
    ("http", "render_missing_fields", True), ("http", "render_missing_fields", []),
    ("http", "render_missing_fields", ["price", "price"]), ("http", "render_missing_fields", ["absent"]),
    ("http", "render_missing_fields", ["sku"]), ("http", "render_missing_fields", [None]),
    ("http", "robots_fail_closed", False), ("http", "respect_robots", False),
    ("browser", "engine", "selenium"), ("browser", "capture_api_responses", True),
    ("browser", "actions", [{"action": "wait", "ms": 2}]), ("session", "persist_cookies", True),
    ("source", "kind", "rest"), ("source", "headers", {"X-Test": "yes"}),
    ("updates", "identity_fields", []), ("updates", "identity_fields", ["price"]),
    ("extract", "processor_options", {}),
])
def test_unsupported_contract_cannot_enable_a_second_request(config, section, key, value):
    config.raw[section][key] = value
    errors = validate_config(config, strict=True)[0]
    assert any("render_missing_fields" in message for message in errors)


@pytest.mark.parametrize("change", ["optional", "shadowed", "default", "unstable_key", "vague_condition"])
def test_row_evidence_is_positive_and_unambiguous(config, change):
    fields = config.raw["extract"]["fields"]
    if change == "optional":
        fields["price"]["required"] = False
    elif change == "shadowed":
        fields["price"]["selectors"] = []
    elif change == "default":
        fields["price"]["default"] = 0
    elif change == "unstable_key":
        fields["sku"]["required"] = False
    elif change == "vague_condition":
        fields["price"] = {"selector": "i", "required_if": {"field": "price"}}
    assert any("render_missing_fields" in e for e in validate_config(config, strict=True)[0])


@pytest.mark.parametrize("variant", [
    "accepted", "post", "payload", "user_headers", "account", "session", "proxy", "asset", "render",
    "headers", "denied", "denied_long", "rate_limit", "partial", "redirect", "size", "hooks", "override",
    "trial", "no_charset", "one_missing", "zero", "empty", "all_fields", "missing_identity", "duplicate",
])
def test_no_write_probe_requires_an_anonymous_complete_original(config, variant):
    from omnicrawler.core.errors import ExtractionError
    from omnicrawler.pipeline._field_render import probe

    url = config.section("source")["seeds"][0]
    request = CrawlRequest(url)
    headers = {"content-type": "text/html; charset=utf-8"}
    body = b"<article><b>one</b></article><script>void 0</script>"
    registry = SimpleNamespace(processors={"html": HTMLProcessor}, fetchers={"browser": BrowserFetcher}, hooks=[])
    stage = SimpleNamespace(config=config, registry=registry, source=GenericSource(config))
    if variant == "post":
        request.method = "POST"
    elif variant == "payload":
        request.body = b"test"
    elif variant == "user_headers":
        request.headers["X-Test"] = "yes"
    elif variant in {"account", "session", "proxy"}:
        request.meta[variant] = "configured"
    elif variant == "asset":
        request.kind = "asset"
    elif variant == "render":
        request.render = True
    elif variant == "headers":
        headers["Set-Cookie"] = "test=true"
    elif variant == "denied_long":
        body += b"denied: access denied" + b" " * 600
    elif variant == "redirect":
        url += "/new"
    elif variant == "size":
        body += b" " * 200_001
    elif variant == "hooks":
        registry.hooks.append(object())
    elif variant == "override":
        registry.processors["html"] = object()
    elif variant == "trial":
        config.trial = True
    elif variant == "no_charset":
        headers["content-type"] = "text/html"
    elif variant == "zero":
        body = body.replace(b"</article>", b"<i>0</i></article>")
    elif variant == "empty":
        body = b'<p class="empty">No rows</p>'
    elif variant == "all_fields":
        body = body.replace(b"</article>", b"<i>123</i></article>")
    elif variant == "one_missing":
        body += b"<article><b>two</b><i>100</i></article>"
    elif variant == "missing_identity":
        body += b"<article><i>100</i></article>"
    elif variant == "duplicate":
        body += body
    status = {"denied": 403, "rate_limit": 429, "partial": 206}.get(variant, 200)
    result = FetchResult(request, url, status, headers, body, 0.1)
    if variant in {"duplicate", "missing_identity"}:
        with pytest.raises(ExtractionError, match="身份"):
            probe(stage, result)
    elif variant in {"accepted", "one_missing"}:
        assert len(probe(stage, result)) == (2 if variant == "one_missing" else 1)
    else:
        assert probe(stage, result) is None


def test_one_request_even_if_the_page_attempts_another_navigation():
    from omnicrawler.fetching.browser_trial import FieldRenderRequest

    visits, refused = [], []
    url = "https://example.invalid/list"
    resources = SimpleNamespace(fulfill=lambda route, target, **kw: visits.append((target, kw)))
    request = FieldRenderRequest(url=url, resources=resources, expected_document="a" * 64)
    for method, target, kind in [("GET", url + "/other", "document"), ("POST", url, "document"),
                                 ("GET", url, "image"), ("GET", url, "document"), ("GET", url, "document")]:
        req = SimpleNamespace(method=method, url=target, is_navigation_request=lambda: True, resource_type=kind)
        request.guard(SimpleNamespace(request=req, abort=refused.append))
    assert visits == [(url, {"expected_document": "a" * 64})] and len(refused) == 4
