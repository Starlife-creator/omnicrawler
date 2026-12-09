from __future__ import annotations

from types import SimpleNamespace

import pytest

from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.plugins.plugin_subprocess_adapter import SubprocessProcessorAdapter
from omnicrawler.state import StateStore


def process(response, operation="extractor.process"):
    req = CrawlRequest("https://fixture.invalid/item")
    host = SimpleNamespace(call=lambda _op, _payload: response)
    return SubprocessProcessorAdapter(host, operation=operation).process(FetchResult(req, req.url, 200, {}, b"", 0.1))


def test_adapter_distinguishes_legacy_empty_from_side_effects_or_page_requests():
    assert process({"records": []}).extraction_diagnostic == {"reason": "unspecified_empty"}
    assert process({"requests": []}, "parser.process").extraction_diagnostic == {"reason": "unspecified_empty"}
    assert process({"records": []}, "processor.process").extraction_diagnostic == {"reason": "unspecified_empty"}
    assert process({"requests": [{"url": "https://fixture.invalid/2"}]}, "processor.process").extraction_diagnostic is None
    assert process({"artifact_path": "report.json"}, "processor.process").extraction_diagnostic is None
    assert process({"requests": [{"url": "https://fixture.invalid/2"}]}).extraction_diagnostic is None
    assert process({"artifact_path": "report.json"}).extraction_diagnostic is None
    assert not process({"records": [], "confirmed_empty": True}).confirmed_empty


@pytest.mark.parametrize("response", [
    {"records": [None]}, {"requests": ["oops"]}, {"unexpected": 1},
    {"records": [], "extraction_diagnostic": {"reason": "private-string"}},
    {"records": [], "extraction_diagnostic": {"reason": "no_candidate_blocks", "text": "secret"}},
    {"records": [], "extraction_diagnostic": {"reason": "no_candidate_blocks", "accepted_blocks": 1}},
    {"records": [], "extraction_diagnostic": {"reason": "no_candidate_blocks", "candidate_blocks": True}},
    {"records": [{}], "extraction_diagnostic": {"reason": "no_candidate_blocks"}},
])
def test_bad_response_fails_instead_of_becoming_zero_or_leaking_text(response):
    with pytest.raises((TypeError, ValueError)) as exc:
        process(response)
    assert "secret" not in str(exc.value) and "private-string" not in str(exc.value)


def test_native_confirmed_empty_is_persisted_distinct_from_unknown(tmp_path):
    with StateStore(tmp_path / "state.sqlite3") as state:
        run = state.start_run("receipt", "fixture")
        with state.observed_step(run, "extract", "native") as summary:
            summary.update(records=0, collection_state="confirmed_empty")
        assert state.checkpoint(run, "extract", "step:native")["payload"]["collection_state"] == "confirmed_empty"
        with state.observed_step(run, "extract", "plugin") as summary:
            summary.update(records=0, collection_state="no_match", extraction_diagnostic={"reason": "below_density_threshold"})
        assert state.checkpoint(run, "extract", "step:plugin")["payload"]["extraction_diagnostic"] == {"reason": "below_density_threshold"}
        assert "extraction_no_match" not in state.stats(run)  # only materialized page observations count
