from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace

import pytest

from omnicrawler.core.collection_contract import collection_reference, validate_root_literal_scope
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


_ROOT_CHECK = {"object_array": True, "root_literal": {"key": "type", "value": "FeatureCollection"}}


@pytest.mark.parametrize("payload", [
    '{"type":"ErrorEnvelope","features":[]}',
    '{"type":"ErrorEnvelope","features":[{"name":"ordinary wrong message"}]}',
    '{"features":[]}',
    '{"type":true,"features":[]}',
    '{"type":"featurecollection","features":[]}',
    '{"type":"ErrorEnvelope","type":"FeatureCollection","features":[]}',
    '{"info":{"type":"FeatureCollection"},"features":[]}',
    '[{"type":"FeatureCollection","features":[]}]',
])
def test_exact_root_contract_refuses_wrong_or_ambiguous_parent(payload):
    with pytest.raises(ValueError, match="顶层字面标记"):
        run("json", payload, item_path="$.features[*]", processor_options={"collection_contract": _ROOT_CHECK})


def test_root_contract_retains_default_and_legitimate_empty_or_rows():
    args = {"item_path": "$.features[*]", "processor_options": {"collection_contract": _ROOT_CHECK}}
    empty = run("json", '{"info":{"type":"unrelated nested value"},"type":"FeatureCollection","features":[]}', **args)
    assert empty.confirmed_empty and empty.records == []
    result = run("json", '{"type":"FeatureCollection","features":[{"name":"value"}]}', **args)
    assert not result.confirmed_empty and [row.data for row in result.records] == [{"name": "value"}]
    legacy = run("json", '{"type":"unrecognized but not configured","features":[]}', item_path="$.features[*]",
                 processor_options={"collection_contract": {"object_array": True}})
    assert legacy.confirmed_empty


@pytest.mark.parametrize("bad", [None, {"key": "type"}, {"key": "type", "value": True},
                                  {"key": "", "value": "X"}, {"key": "X" * 129, "value": "Y"}])
def test_root_contract_rejects_invalid_literal_configuration(bad):
    declaration = {"object_array": True, "root_literal": bad}
    extract = {"mode": "json", "item_path": "$.features[*]", "processor_options": {"collection_contract": declaration}}
    with pytest.raises(ValueError, match="root_literal"):
        collection_reference(extract)


@pytest.mark.parametrize(("section", "key", "bad"), [
    ("source", "kind", "rest"),
    ("source", "local_files", ["a.json", "b.json"]),
    ("source", "seed_template_overrides", {"x": {}}),
    ("outputs", "plugin_exporters", ["other"]),
    ("plugins", "paths", ["plugins/"]),
    ("download", "enabled", True),
])
def test_root_literal_local_source_scope(section, key, bad):
    config = {"source": {"kind": "file", "local_files": ["a.json"]},
              "extract": {"mode": "json", "item_path": "$.features[*]",
                          "processor_options": {"collection_contract": deepcopy(_ROOT_CHECK)}}}
    validate_root_literal_scope(config)
    config.setdefault(section, {})[key] = bad
    with pytest.raises(ValueError, match="root_literal"):
        validate_root_literal_scope(config)
