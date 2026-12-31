from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import pytest

from omnicrawler.core.config import AppConfig
from omnicrawler.core.models import CrawlRequest, ExtractedRecord, FetchResult
from omnicrawler.quality.comparison_evidence import ComparisonSample, compare_snapshots
from omnicrawler.quality.llm_candidate_generator import LLMCandidateGenerator
from omnicrawler.quality.shadow_repair import approve_repair, candidate_rule, shadow_config


def _sample(identity: str, html: str, expected: str) -> ComparisonSample:
    response = FetchResult(CrawlRequest("https://example.test/"), "https://example.test/", 200,
                           {"content-type": "text/html; charset=utf-8"}, html.encode(), 0)
    return ComparisonSample(identity, response, ({"title": expected},))


@pytest.fixture
def evidence(tmp_path: Path):
    config = AppConfig(tmp_path / "config.yaml", tmp_path, {
        "extract": {"item_selector": ".card", "fields": {
            "title": {"selector": ".old", "attr": "href"},
        }},
    }, tmp_path)
    candidate = candidate_rule("title", "css", ".old", ".new", ("one",))
    current = _sample("current", '<div class="card"><a class="new" href="/one">noise</a></div>',
                      "https://example.test/one")
    history = _sample("history", '<div class="card"><a class="old new" href="/two">noise</a></div>',
                      "https://example.test/two")
    return config, candidate, current, history


def test_measures_production_attribute_and_item_semantics(evidence):
    config, candidate, current, history = evidence
    comparison = compare_snapshots(config, candidate, [current], [history])
    assert comparison.old_records == 0
    assert comparison.new_records == 1
    assert (comparison.old_quality, comparison.new_quality) == (0, 1)
    assert comparison.improves_safely
    assert comparison.evidence_sha256
    approve_repair(config.raw, shadow_config(config.raw, candidate), candidate, comparison, "reviewer")


def test_current_success_cannot_hide_historical_regression(evidence):
    config, candidate, current, _history = evidence
    history = _sample("history", '<div class="card"><a class="old" href="/two">noise</a></div>',
                      "https://example.test/two")
    comparison = compare_snapshots(config, candidate, [current], [history])
    assert comparison.new_quality == 1
    assert not comparison.historical_compatible
    assert not comparison.improves_safely


def test_extra_records_are_false_matches(evidence):
    config, candidate, current, history = evidence
    current.response.body += b'<div class="card"><a class="new" href="/advert">ad</a></div>'
    comparison = compare_snapshots(config, candidate, [current], [history])
    assert comparison.new_records == 2
    assert comparison.false_matches == 1
    assert not comparison.improves_safely


def test_missing_history_and_duplicate_sample_ids_fail_closed(evidence):
    config, candidate, current, history = evidence
    assert not compare_snapshots(config, candidate, [current], []).improves_safely
    assert not compare_snapshots(config, candidate, [], [history]).improves_safely
    assert not compare_snapshots(config, candidate, [current], [current]).improves_safely


def test_evidence_cannot_be_reused_after_config_changes(evidence):
    config, candidate, current, history = evidence
    comparison = compare_snapshots(config, candidate, [current], [history])
    changed = deepcopy(config.raw)
    changed["extract"]["fields"]["title"]["attr"] = "text"
    with pytest.raises(ValueError, match="重新比较"):
        approve_repair(changed, shadow_config(changed, candidate), candidate, comparison, "reviewer")


def test_generator_uses_measured_evidence_and_ignores_claimed_scores(evidence):
    config, _candidate, current, history = evidence
    generator = LLMCandidateGenerator(llm_generate=lambda _: '{"rule_type":"css","selector":".new"}')
    results = generator.generate_candidates(
        current.response.body.decode(), [ExtractedRecord("https://example.test/", "item", {})],
        config.section("extract")["fields"], active_config=config,
        current_samples=[current], historical_samples=[history], old_quality=0.9, new_quality=0.1,
    )
    assert results
    assert results[0].comparison.new_quality == 1
    assert results[0].comparison.improves_safely


@pytest.mark.parametrize(("actual", "expected"), [
    (1, True), (False, 0), ({"flags": [1]}, {"flags": [True]}),
])
@pytest.mark.parametrize("section", ["current", "history"])
def test_comparison_does_not_coerce_boolean_and_number(evidence, actual, expected, section):
    config, candidate, current, history = evidence
    config.raw["extract"]["fields"]["side"] = {"selector": ".absent", "default": actual}
    current.expected[0]["side"] = expected if section == "current" else actual
    history.expected[0]["side"] = expected if section == "history" else actual
    result = compare_snapshots(config, candidate, [current], [history])
    assert not result.improves_safely
    assert result.historical_compatible is (section == "current")
    assert result.false_matches == int(section == "current")


@pytest.mark.parametrize("variant", ["absent", "null", "default", "no_attribute"])
def test_no_positive_support_for_absence_null_or_a_correct_default(evidence, variant):
    config, candidate, current, history = evidence
    candidate = replace(candidate, origin="llm")
    config.raw["extract"]["fields"]["side"] = {"selector": ".missing-side", "default": "retained"}
    current.expected[0]["side"] = history.expected[0]["side"] = "retained"
    child = b'<b class="new">no href</b>' if variant == "no_attribute" else b""
    current.response.body = b'<div class="card">' + child + b'</div>'
    if variant == "absent":
        current.expected[0].pop("title")
    elif variant == "null":
        current.expected[0]["title"] = None
    else:
        config.raw["extract"]["fields"]["title"]["default"] = current.expected[0]["title"]
    result = compare_snapshots(config, candidate, [current], [history])
    assert result.supporting_samples == ()
    assert result.false_matches == int(variant == "null")
    assert result.unsupported_records == int(variant != "null")
    assert not result.improves_safely


def test_explicit_multi_value_selector_counts_one_verified_row(evidence):
    config, candidate, current, history = evidence
    candidate = replace(candidate, origin="llm")
    config.raw["extract"]["fields"]["title"]["all"] = True
    current.response.body = current.response.body.replace(b'</div>', b'<a class="new" href="/other">noise</a></div>')
    current.expected[0]["title"] = ["https://example.test/one", "https://example.test/other"]
    history.expected[0]["title"] = ["https://example.test/two"]
    result = compare_snapshots(config, candidate, [current], [history])
    assert result.supporting_samples == ("current:0",)
    assert result.improves_safely


def test_zero_on_distinct_rows_is_not_a_duplicate_or_an_absent_value(evidence):
    config, candidate, current, history = evidence
    candidate = replace(candidate, origin="llm")
    fields = config.raw["extract"]["fields"]
    fields["id"] = {"selector": "a", "attr": "href"}
    fields["title"] = {"selector": ".old", "value_map": {"noise": 0}}
    current.response.body += b'<div class="card"><a class="new" href="/other">noise</a></div>'
    current = replace(current, expected=({"id": "https://example.test/one", "title": 0},
                                         {"id": "https://example.test/other", "title": 0}))
    history = replace(history, expected=({"id": "https://example.test/two", "title": 0},))
    result = compare_snapshots(config, candidate, [current], [history])
    assert result.supporting_samples == ("current:0", "current:1")
    assert result.improves_safely


def test_declared_identity_clashes_even_when_other_values_differ(evidence):
    config, candidate, current, history = evidence
    candidate = replace(candidate, origin="llm")
    config.raw["updates"] = {"identity_fields": ["id"]}
    config.raw["extract"]["fields"]["id"] = {"selector": "a"}
    current.response.body += b'<div class="card"><a class="new" href="/other">noise</a></div>'
    current = replace(current, expected=({"id": "noise", "title": "https://example.test/one"},
                                         {"id": "noise", "title": "https://example.test/other"}))
    history.expected[0]["id"] = "noise"
    result = compare_snapshots(config, candidate, [current], [history])
    assert result.new_quality == 1 and result.unsupported_records == 2
    assert result.supporting_samples == () and not result.improves_safely


def test_unrelated_fallback_does_not_prove_the_repaired_selector(evidence):
    config, candidate, current, history = evidence
    candidate = replace(candidate, origin="llm")
    config.raw["extract"]["fields"]["title"]["selectors"] = [".new", ".fallback"]
    current.response.body = current.response.body.replace(b'class="new"', b'class="fallback"')
    result = compare_snapshots(config, candidate, [current], [history])
    assert result.new_quality == 1 and not result.supporting_samples
    assert result.unsupported_records == 1


def test_xpath_with_one_source_is_eligible(evidence):
    config, _, current, history = evidence
    candidate = replace(candidate_rule("title", "xpath", ".//b", ".//a", ("one",)), origin="llm")
    config.raw["extract"]["fields"]["title"] = {"xpath": ".//b", "attr": "href"}
    history.response.body = history.response.body.replace(b"</div>", b'<b href="/two">same</b></div>')
    result = compare_snapshots(config, candidate, [current], [history])
    assert result.supporting_samples == ("current:0",) and result.improves_safely


def test_four_cell_matrix_old_new_rule_against_old_new_page(evidence):
    from omnicrawler.extraction.extractors import HTMLProcessor

    config, candidate, current, history = evidence
    shadow = replace(config, raw=shadow_config(config.raw, candidate))
    old_engine, new_engine = HTMLProcessor(config), HTMLProcessor(shadow)

    def titles(engine, sample):
        return [record.data.get("title") for record in engine.process(sample.response).records]

    assert titles(old_engine, history) == ["https://example.test/two"]
    assert titles(new_engine, history) == ["https://example.test/two"]
    assert titles(old_engine, current) == []
    assert titles(new_engine, current) == ["https://example.test/one"]
    comparison = compare_snapshots(config, candidate, [current], [history])
    assert (comparison.old_quality, comparison.new_quality) == (0, 1)
    assert comparison.historical_compatible and comparison.improves_safely


def test_reordered_rows_are_false_matches_even_with_new_rule(evidence):
    config, candidate, _current, _history = evidence

    def sample(identity, html, values):
        response = FetchResult(CrawlRequest("https://example.test/"), "https://example.test/", 200,
                               {"content-type": "text/html; charset=utf-8"}, html.encode(), 0)
        return ComparisonSample(identity, response, tuple({"title": value} for value in values))

    current = sample("reordered",
                     '<div class="card"><a class="new" href="/b">b</a></div>'
                     '<div class="card"><a class="new" href="/a">a</a></div>',
                     ("https://example.test/a", "https://example.test/b"))
    history = sample("ordered-history",
                     '<div class="card"><a class="old new" href="/a">a</a></div>'
                     '<div class="card"><a class="old new" href="/b">b</a></div>',
                     ("https://example.test/a", "https://example.test/b"))
    result = compare_snapshots(config, candidate, [current], [history])
    assert result.new_quality == 0 and result.false_matches == 2
    assert not result.improves_safely
