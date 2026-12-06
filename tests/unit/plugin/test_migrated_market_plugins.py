from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from omnicrawler.core.models import CrawlRequest, ExtractedRecord, FetchResult
from omnicrawler.plugins.plugin_runtime import transform_record
from omnicrawler.plugins.plugins import SIGNATURE_POLICY_DEVELOPER, Registry, load_local_plugins

MARKET_ROOT = Path(__file__).resolve().parents[3].parent / "OmniCrawler-market"


@pytest.fixture
def market_plugin_registry(tmp_path: Path, plugin_id: str):
    catalog_path = MARKET_ROOT / "catalog.json"
    if not catalog_path.is_file():
        pytest.skip("需要同级 OmniCrawler-market 仓库")
    catalog = json.loads(catalog_path.read_bytes())
    active = next(entry for entry in catalog["plugins"] if entry["id"] == plugin_id)
    plugin_file = MARKET_ROOT / active["plugin_file"]
    destination = tmp_path / "plugins" / plugin_id
    destination.mkdir(parents=True)
    shutil.copyfile(plugin_file, destination / "plugin.py")
    shutil.copyfile(plugin_file.with_name("plugin.yaml"), destination / "plugin.yaml")
    registry = Registry()
    try:
        load_local_plugins(
            registry, ["plugins/"], tmp_path, signature_policy=SIGNATURE_POLICY_DEVELOPER,
            fail_open=False,
        )
        assert plugin_id not in registry.sources
        yield registry
    finally:
        registry.close()


@pytest.mark.parametrize(
    ("plugin_id", "input_data", "expected"),
    [
        ("date-normalizer", {"date": "2026-12-06"}, {"date_iso": "2026-12-06T00:00:00+08:00"}),
        ("html-to-text", {"html": "<p>Hello &amp; goodbye</p>"}, {"text": "Hello & goodbye"}),
        ("url-canonicalizer", {"url": "https://EXAMPLE.COM/?utm_source=a&q=b#top"}, {
            "_url_key": "https://example.com/?q=b",
        }),
    ],
)
def test_market_transformer_uses_host_operation(
    market_plugin_registry: Registry, plugin_id: str,
    input_data: dict[str, Any], expected: dict[str, Any],
) -> None:
    source = "https://example.com/"
    record = ExtractedRecord(source, "fixture", input_data, {"line": 1})
    transformer = market_plugin_registry.transformers[plugin_id](None, {})
    transformed = transform_record(transformer, record)
    assert {key: transformed.data[key] for key in expected} == expected
    assert transformed.source_url == source
    assert transformed.evidence == {"line": 1}


@pytest.mark.parametrize(
    ("plugin_id", "body", "options", "record_index", "expected"),
    [
        ("csv-to-records", b"name,count\nada,2\n", {}, 0, {"name": "ada", "count": "2"}),
        ("html-to-text", b"<p>Example</p><script>ignored</script>", {}, 0, {"text": "Example"}),
        ("robots-preflight", b"User-agent: *\nDisallow: /hidden\nCrawl-delay: 0.5\n", {
            "urls": ["https://example.com/hidden", "https://other.example/hidden"],
        }, 0, {"allowed": False, "reason": "disallow", "crawl_delay": 0.5}),
        ("text-dedupe", b'[{"text":"same text for the fixture"},{"text":"same text for the fixture"}]', {
            "min_chars": 5,
        }, 1, {"_dup_of": 0}),
    ],
)
def test_market_processor_uses_host_operation(
    market_plugin_registry: Registry, plugin_id: str, body: bytes, options: dict[str, Any],
    record_index: int, expected: dict[str, Any],
) -> None:
    source = "https://example.com/robots.txt"
    fetch = FetchResult(CrawlRequest(source), source, 200, {}, body, 0.01)
    processor = market_plugin_registry.processors[plugin_id](None, options)
    output = processor.process(fetch)
    record = output.records[record_index]
    assert record.source_url == source
    assert {key: record.data[key] for key in expected} == expected
    assert output.requests == []
    if plugin_id == "robots-preflight":
        assert output.records[1].data["allowed"] is None
