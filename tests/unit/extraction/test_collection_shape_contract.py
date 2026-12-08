from __future__ import annotations

from types import SimpleNamespace

import pytest

from omnicrawler.core.collection_contract import collection_reference
from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.extraction.extractors import HTMLProcessor, JSONProcessor


def run(mode, body, **options):
    response = FetchResult(request=CrawlRequest("https://example.invalid/"), status=200,
                           final_url="https://example.invalid/", headers={"content-type": "text/html"},
                           body=body.encode(), elapsed_seconds=0)
    extract = {"mode": mode, **options}
    config = SimpleNamespace(section=lambda section: extract if section == "extract" else {})
    return (HTMLProcessor if mode == "html" else JSONProcessor)(config).process(response)


@pytest.mark.parametrize("bad", [
    {"mode": "auto", "item_path": "$[*]", "processor_options": {"collection_contract": {"object_array": True}}},
    {"mode": "json", "item_path": "$.items", "processor_options": {"collection_contract": {"object_array": True}}},
    {"mode": "json", "item_path": "$[*].nested[*]", "processor_options": {"collection_contract": {"object_array": True}}},
    {"mode": "json", "item_path": "$[*]", "processor_options": {"collection_contract": {"object_array": 1}}},
    {"mode": "html", "item_selector": "p", "processor_options": {"collection_contract": {"empty_selector": "["}}},
    {"mode": "html", "processor_options": {"collection_contract": {"empty_selector": ".empty"}}},
])
def test_invalid_shapes_do_not_enable_a_partial_contract(bad):
    with pytest.raises(ValueError, match="collection_contract"):
        collection_reference(bad)


def test_default_shape_and_verified_empty_have_different_evidence():
    assert not run("json", "{}", item_path="$.items[*]").confirmed_empty
    assert not run("html", "<p>unrecognized</p>", item_selector="article").confirmed_empty
    assert run("json", "[]", item_path="$[*]", processor_options={"collection_contract": {"object_array": True}}).confirmed_empty
    checked = run("html", '<p class="empty">No entries</p><title>A document</title>', item_selector="article",
                  fields={"title": {"selector": "title", "scope": "document"}},
                  processor_options={"collection_contract": {"empty_selector": ".empty"}})
    assert checked.confirmed_empty and checked.records == []
