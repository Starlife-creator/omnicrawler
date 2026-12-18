"""Offline cases for columnar JSON and OAI-PMH template inputs."""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlsplit

import pytest

from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.extraction.extractors import JSONProcessor
from omnicrawler.extraction.oai_pmh import OaiPmhProcessor
from omnicrawler.sources.site_adapters import OaiPmhSource


class Config:
    def __init__(self, **sections):
        self.sections = sections
        self.source_kind = sections.get("source", {}).get("kind", "site_oai_pmh")

    def section(self, name):
        return self.sections.get(name, {})


def fetched(body, *, request=None):
    request = request or CrawlRequest("https://example.invalid/api")
    return FetchResult(request, request.url, 200, {}, body, 0)


def response_xml(payload):
    return f'<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/">{payload}</OAI-PMH>'.encode()


def test_parallel_json_fields_preserve_order_and_reject_mismatched_columns():
    config = Config(extract={"item_path": "$.recent", "json_columnar": True,
                             "fields": {"accession": {"path": "id"}, "file": {"path": "doc"}}})
    processor = JSONProcessor(config)

    def process(columns):
        return processor.process(fetched(json.dumps({"recent": columns}).encode())).records

    records = process({"id": ["00007", "00008"], "doc": ["report.htm", "update.htm"]})
    assert [item.data for item in records] == [
        {"accession": "00007", "file": "report.htm"}, {"accession": "00008", "file": "update.htm"},
    ]
    assert process({"id": [], "doc": []}) == []
    with pytest.raises(ValueError, match="数组长度"):
        process({"id": ["00007", "00008"], "doc": ["report.htm"]})
    with pytest.raises(ValueError, match="每列"):
        process({"id": ["00007"], "doc": "report.htm"})


def test_oai_reads_namespaced_records_and_follows_opaque_token():
    config = Config(source={
        "kind": "site_oai_pmh", "seeds": ["https://example.invalid/oai2"],
        "params": {"verb": "ListRecords", "metadataPrefix": "arXiv", "from": "2026-01-01"},
    })
    source = OaiPmhSource(config)
    seed, = source.seed()
    assert parse_qs(urlsplit(seed.url).query)["metadataPrefix"] == ["arXiv"]
    body = response_xml(
        '<ListRecords><record><header><identifier>oai:arXiv.org:00007</identifier></header>'
        '<metadata><arXiv xmlns="http://arxiv.org/OAI/arXiv/"><title>A &amp; B</title>'
        '<authors><author><keyname>Smith</keyname><forenames>Ada</forenames></author></authors>'
        '<categories>cs.DL cs.IR</categories></arXiv></metadata></record>'
        '<record><header status="deleted"><identifier>oai:arXiv.org:00008</identifier></header></record>'
        '<resumptionToken>page+2&amp;next</resumptionToken></ListRecords>'
    )
    result = fetched(body, request=seed)
    first, deleted = OaiPmhProcessor(config).process(result).records
    assert first.data["title"] == "A & B"
    assert first.data["authors"] == [{"keyname": "Smith", "forenames": "Ada"}]
    assert first.data["categories"] == ["cs.DL", "cs.IR"]
    assert deleted.data["status"] == "deleted"
    next_page, = source.discover(result)
    assert next_page.depth == 1
    assert parse_qs(urlsplit(next_page.url).query) == {
        "verb": ["ListRecords"], "resumptionToken": ["page+2&next"],
    }
    with pytest.raises(ValueError, match="repeated"):
        source.discover(fetched(body, request=next_page))


def test_oai_empty_response_finishes_and_protocol_errors_are_visible():
    config = Config()
    source, processor = OaiPmhSource(config), OaiPmhProcessor(config)
    no_records = fetched(response_xml('<error code="noRecordsMatch">Empty</error>'))
    final_page = fetched(response_xml('<ListRecords><resumptionToken /></ListRecords>'))
    for result in (no_records, final_page):
        assert source.discover(result) == []
        assert processor.process(result).records == []
    assert processor.process(no_records).confirmed_empty is True
    assert processor.process(final_page).confirmed_empty is False
    transport_failure = fetched(no_records.body)
    transport_failure.status = 503
    assert processor.process(transport_failure).confirmed_empty is False
    with pytest.raises(ValueError, match="noRecordsMatch"):
        processor.process(fetched(response_xml('<error code="noRecordsMatch">Empty</error><ListRecords />')))
    with pytest.raises(ValueError, match="badArgument"):
        processor.process(fetched(response_xml('<error code="badArgument">Invalid</error>')))
    with pytest.raises(ValueError, match="命名空间"):
        processor.process(fetched(b"<OAI-PMH><ListRecords /></OAI-PMH>"))
