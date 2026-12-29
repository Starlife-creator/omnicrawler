"""Unknown selected items with required fields stay as review records."""
from __future__ import annotations

from typing import Any

from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.extraction.extractors import HTMLProcessor


class _FakeConfig:
    def __init__(self, extract: dict[str, Any]) -> None:
        self._extract = extract

    def section(self, name: str) -> dict[str, Any]:
        return self._extract if name == "extract" else {}


def _result(html: str) -> FetchResult:
    request = CrawlRequest("https://example.org/")
    return FetchResult(request, "https://example.org/", 200, {"content-type": "text/html"}, html.encode("utf-8"), 0.1)


HTML = '<html><body><div class="card"><b class="new">Known</b></div><div class="card"><i class="other">Unknown</i></div></body></html>'


def test_missing_required_selected_item_is_retained_for_review() -> None:
    config = _FakeConfig({"mode": "html", "item_selector": ".card", "fields": {"title": {"selector": ".new", "required": True}}})
    result = HTMLProcessor(config).process(_result(HTML))
    assert len(result.records) == 2
    assert result.records[0].data == {"title": "Known"}
    assert result.records[1].data == {}
    assert "title" in result.records[1].evidence


def test_optional_missing_selected_item_keeps_old_skip_behavior() -> None:
    config = _FakeConfig({"mode": "html", "item_selector": ".card", "fields": {"title": {"selector": ".new"}}})
    result = HTMLProcessor(config).process(_result(HTML))
    assert len(result.records) == 1
    assert result.records[0].data == {"title": "Known"}
