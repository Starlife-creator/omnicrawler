"""Offline, synthetic samples for source fidelity and the scope of quality claims."""
import csv
import hashlib
import json
from pathlib import Path

import pytest
import yaml
from openpyxl import load_workbook

from omnicrawler.core.config import AppConfig, load_config
from omnicrawler.core.models import CrawlRequest, ExtractedRecord, FetchResult
from omnicrawler.extraction import html_tools
from omnicrawler.extraction.extractors import HTMLProcessor
from omnicrawler.quality.data_intelligence import enrich_records
from omnicrawler.quality.normalizers import NormalizePolicy, normalize_records
from omnicrawler.quality.notification_rules import threshold_reason
from omnicrawler.quality.quality_report import build_quality_report
from omnicrawler.quality.semantic_changes import record_identity
from omnicrawler.review.run_compare import compare_runs
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.sources.sources import GenericSource
from omnicrawler.state import StateStore

FIXTURES = Path(__file__).parents[1] / "fixtures" / "source_quality"
ORIGIN = "https://catalog.example.invalid/index.html"


def _config(root, **raw):
    return AppConfig(root / "task.yaml", root, {"project": {"name": "quality"}, **raw}, root / "work")


@pytest.mark.parametrize("fallback", [False, True])
def test_discovery_and_extraction_resolve_same_case_sensitive_base(tmp_path, monkeypatch, fallback):
    if fallback:
        monkeypatch.setattr(html_tools, "BeautifulSoup", None)
    monkeypatch.setattr(html_tools, "_SHARED_DOCUMENT", None)
    body = (FIXTURES / "list.html").read_bytes()
    config = _config(tmp_path, source={"kind": "crawl", "seeds": [ORIGIN]},
                     extract={"mode": "html", "item_selector": "a", "fields": {"link": {"attr": "href"}}})
    response = FetchResult(CrawlRequest(ORIGIN), ORIGIN, 200, {"content-type": "text/html"}, body, 0)
    urls = [child.url for child in GenericSource(config).discover(response)]
    expected = ["https://catalog.example.invalid/Catalog/" + path for path in ("Item?sku=A", "Item?sku=a", "item?sku=A")]
    assert urls == expected
    rows = HTMLProcessor(config).process(response).records
    assert [record.data["link"] for record in rows] == [*expected, expected[0]]
    assert all(record.evidence["link"]["source_url"] == ORIGIN for record in rows)
    document = html_tools.parse_html(body.decode())
    paragraph, = html_tools.select_nodes(document, "p")
    assert html_tools.node_text(paragraph) == "Pay 20 EUR &lt;source&gt;"
    markup = html_tools.node_markup(paragraph)
    assert "Pay <b>20</b> EUR &amp;lt;source&amp;gt;" in markup


def test_quoted_http_link_labels_do_not_split_or_create_relations(tmp_path):
    fields = r'</p2?sort=a,b>; title="Issue list, page two; rel=last; \"x\""; rel="next alternate", </p9>; rel="last"'
    result = FetchResult(CrawlRequest(ORIGIN), ORIGIN, 200, {"content-type": "application/json", "link": fields}, b"[]", 0)
    for rel, expected in (("next", "/p2?sort=a,b"), ("alternate", "/p2?sort=a,b"), ("last", "/p9")):
        cfg = _config(tmp_path, source={"kind": "rest", "pagination": {"type": "link-header", "rel": rel}})
        found = GenericSource(cfg).discover(result)
        assert [child.url for child in found] == ["https://catalog.example.invalid" + expected]


@pytest.mark.parametrize("preserve", [True, False])
def test_explicit_null_and_missing_through_sqlite_and_jsonl(tmp_path, preserve):
    source = tmp_path / "observations.json"
    source.write_bytes((FIXTURES / "observations.json").read_bytes())
    cfg = {"project": {"name": "observation", "workspace": "work"}, "source": {"kind": "file", "local_files": [source.name]},
           "extract": {"mode": "json", "item_path": "$.data[*]", "fields": {
               "id": "id", "value": {"path": "value", "preserve_null": preserve}}},
           "export": {"formats": ["jsonl"]}}
    path = tmp_path / "task.yaml"
    path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    outcome = ApplicationService(path).run()
    assert (outcome["status"], outcome["records"], outcome["errors"]) == ("succeeded", 3, 0)
    with StateStore(tmp_path / "work" / "state.sqlite3") as state:
        db = [json.loads(row["data_json"]) for row in state.rows("SELECT data_json FROM records")]
    file_rows = [json.loads(line)["data"] for line in Path(outcome["export"]["files"]["jsonl"]).read_text(encoding="utf-8").splitlines()]
    for rows in (db, file_rows):
        assert {row["id"]: row for row in rows} == {"zero": {"id": "zero", "value": 0}, "missing": {"id": "missing"},
                                                     "null": {"id": "null", **({"value": None} if preserve else {})}}
    cfg["extract"]["fields"]["value"]["preserve_null"] = "yes"
    path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    with pytest.raises(ValueError, match="preserve_null"):
        load_config(path)


def test_keys_numbers_bool_text_and_exact_large_int():
    def identity(value):
        return record_identity({"sku": value}, identity_fields=("sku",))
    assert identity({"nested": [42.0]}) == identity({"nested": [42]})
    assert identity(42) == identity(42.0)
    assert identity(0) == identity(-0.0)
    assert len({identity(v) for v in (1, True, "1")}) == 3
    assert identity(2**53 + 1) != identity(float(2**53 + 1))


def test_partial_baseline_marks_first_seen_not_added_but_preserves_positive_evidence(tmp_path):
    def observe(state, records, pending):
        run = state.start_run("catalog", "config.yaml", task_id="catalog")
        state.save_checkpoint(run, "setup", "setup", {"comparison_scope": "same", "semantic_settings": {"identity_fields": ["sku"]}})
        for slug, key, label in records:
            url = ORIGIN + "?page=" + slug
            request = CrawlRequest(url)
            row = ExtractedRecord(url, "item", {"sku": key, "label": label})
            response = FetchResult(request, url, 200, {}, label.encode(), 0)
            state.save_response(run, response, None)
            state.save_record_observation(run, response, [row])
            state.save_records(run, request, [row])
            state.track_semantic_changes(run, [row], identity_fields=("sku",))
        state.finish_run(run, "succeeded", {"frontier": {"pending": pending}})
        return run

    with StateStore(tmp_path / "state.sqlite3") as state:
        first = observe(state, [("1", 42, "a")], 1)
        second = observe(state, [("2", 42.0, "b"), ("3", 7, "new-to-us")], 0)
        report = compare_runs(state, first, second)
    assert (report["added"], report["first_seen"], report["modified"], report["removed"]) == (0, 1, 1, 0)
    changed = {row["change_type"]: row for row in report["changes"]}
    assert changed["modified"]["confirmed"]
    assert changed["modified"]["before_source_urls"] == [ORIGIN + "?page=1"]
    assert changed["modified"]["after_source_urls"] == [ORIGIN + "?page=2"]
    assert changed["modified"]["source_url"] == ORIGIN + "?page=2"
    assert not changed["first_seen"]["confirmed"]
    assert report["notification_summary"]["requires_review"]
    assert "collection_incomplete" in report["addition_baseline_reasons"]


@pytest.mark.parametrize("before,after,policy,reason", [
    (10.1, 10.2, {"minimum_absolute_change": 0.1}, ""),
    (10.2, 10.3, {"minimum_absolute_change": 0.1}, ""),
    ("10.10", "10.1999", {"minimum_absolute_change": 0.1}, "below_absolute_threshold"),
    (10, 10.1, {"minimum_relative_change": 0.01}, ""),
    ("10", "10.0999", {"minimum_relative_change": 0.01}, "below_relative_threshold"),
    (0, 1, {"minimum_relative_change": 0.01}, "relative_baseline_zero"),
    (True, 1, {"minimum_absolute_change": 0.1}, "numeric_value_unavailable"),
])
def test_exact_decimal_thresholds(before, after, policy, reason):
    assert threshold_reason({"p": before}, {"p": after}, {"p": policy}) == reason


def test_two_singleton_batches_never_mean_global_dedup(tmp_path):
    cfg = _config(tmp_path)
    with StateStore(tmp_path / "state.sqlite3") as state:
        run = state.start_run("quality", "config.yaml")
        for page in ("first", "second"):
            url = ORIGIN + "?page=" + page
            row = ExtractedRecord(url, "item", {"title": "same actual row"})
            batch = enrich_records([row], cfg)
            assert (batch["dedup_compared"], batch["dedup_pair_checks"]) == (1, 0)
            state.save_records(run, CrawlRequest(url), [row])
        result = build_quality_report(cfg, state, run)
    assert result["dedup_scope"] == "page_batch"
    assert (result["dedup_compared"], result["dedup_pair_checks"], result["near_duplicates"]) == (2, 0, 0)
    assert result["dedup_notice"] and "跨页" in result["dedup_scope_notice"]


@pytest.mark.parametrize("old_key,new_key", [(42.0, 42), ({"parts": [42.0, -0.0]}, {"parts": [42, 0]})])
def test_preupgrade_observations_match_without_rewriting_or_crossing_scope(tmp_path, old_key, new_key):
    database = tmp_path / "history.sqlite3"
    fields = ("sku",)
    # Independent digest from the old implementation, not the helper under test.
    legacy = "key:" + hashlib.sha256(json.dumps([("sku", old_key)], ensure_ascii=False).encode()).hexdigest()
    current = record_identity({"sku": new_key}, identity_fields=fields)
    assert legacy != current

    def start(state, task, scope):
        run = state.start_run("catalog", "config.yaml", task_id=task)
        state.save_checkpoint(run, "setup", "setup", {"comparison_scope": scope, "semantic_settings": {"identity_fields": list(fields)}})
        return run

    with StateStore(database) as state:
        for task, scope, label in (("target", "v1", "legitimate"), ("foreign", "v1", "wrong task"),
                                   ("target", "v2", "wrong scope")):
            run = start(state, task, scope)
            row = ExtractedRecord(ORIGIN, "product", {"sku": old_key, "label": label})
            state.track_semantic_changes(run, [row], identity_fields=fields)
            state.conn.execute("UPDATE entity_observations SET identity=? WHERE run_id=?", (legacy, run))
            state.finish_run(run, "succeeded", {})
        state.conn.commit()
    with StateStore(database) as state:
        latest = start(state, "target", "v1")
        row = ExtractedRecord(ORIGIN + "?moved", "product", {"sku": new_key, "label": "updated"})
        change, = state.track_semantic_changes(latest, [row], identity_fields=fields)
        assert (change["change_type"], change["before"]["label"], change["identity"]) == ("modified", "legitimate", current)
        assert len(state.rows("SELECT id FROM entity_observations WHERE identity=?", (legacy,))) == 3


def test_untyped_currency_default_reaches_sqlite_and_flat_exports(tmp_path):
    fixture = tmp_path / "prices.html"
    fixture.write_bytes((FIXTURES / fixture.name).read_bytes())
    rule = {"selector": "span"}
    cfg = {"project": {"name": "currency", "workspace": "work"}, "source": {"kind": "file", "local_files": [fixture.name]},
           "extract": {"mode": "html", "item_selector": "article", "fields": {
               "label": {"selector": "h2"}, "untyped": rule, "display": {**rule, "type": "text"}, "amount": rule}},
           "quality": {"normalize": {"types": {"amount": "money"}}},
           "export": {"formats": ["jsonl", "csv", "xlsx"]}}
    task = tmp_path / "task.yaml"
    task.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    result = ApplicationService(task).run()
    assert (result["status"], result["records"], result["errors"]) == ("succeeded", 3, 0)
    files = result["export"]["files"]
    with StateStore(tmp_path / "work" / "state.sqlite3") as state:
        db = [json.loads(row["data_json"]) for row in state.rows("SELECT data_json FROM records")]
    jsonl = [json.loads(line)["data"] for line in Path(files["jsonl"]).read_text(encoding="utf-8").splitlines()]
    with Path(files["csv"]).open(encoding="utf-8-sig", newline="") as file:
        csv_rows = list(csv.DictReader(file))
    book = load_workbook(files["xlsx"], read_only=True, data_only=True)
    try:
        header, *values = book.active.values
        xlsx_rows = [dict(zip(header, row, strict=True)) for row in values]
    finally:
        book.close()
    for rows in (db, jsonl, csv_rows, xlsx_rows):
        by_label = {row["label"]: row for row in rows}
        for label, number, raw in (("Book A", "51.77", "£51.77"), ("Book B", "63", "$63.00"), ("Batch C", "125000", "12.5万元")):
            row = by_label[label]
            assert str(row["untyped"]) == str(row["amount"]) == number
            assert row["untyped_raw"] == row["display"] == raw
            assert "amount_raw" not in row and "currency" not in row


def test_preserve_raw_collision_and_second_normalization_no_sidecar_chain():
    rows = [ExtractedRecord(ORIGIN, "book", {"p": "$63.00", "p_raw": "supplier note", "p_raw_2": "retained"}),
            ExtractedRecord(ORIGIN, "book", {"p": "unpriced", "p_raw": "other note"})]
    normalize_records(rows)
    assert rows[0].data == {"p": "63", "p_raw": "supplier note", "p_raw_2": "retained", "p_raw_3": "$63.00"}
    assert "p_raw_3" not in rows[1].data
    assert rows[0].evidence["_normalization"]["p"]["source_display_field"] == "p_raw_3"
    stable = [dict(row.data) for row in rows]
    normalize_records(rows)
    assert [row.data for row in rows] == stable


def test_two_digit_year_does_not_guess_century_without_declared_date():
    row = ExtractedRecord(ORIGIN, "book", {"date_seen": "31/12/99", "opt_date": "31/12/99", "ambiguous": "08/09/26"})
    normalize_records([row], policy=NormalizePolicy(types={"opt_date": "date"}))
    assert row.data == {"date_seen": "31/12/99", "opt_date": "2099-12-31", "ambiguous": "08/09/26"}
