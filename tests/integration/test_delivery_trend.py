from __future__ import annotations

import json
from pathlib import Path

import pytest

from omnicrawler.cli import main
from omnicrawler.core.models import CrawlRequest, ExtractedRecord
from omnicrawler.quality.delivery_privacy import DeliveryPrivacy
from omnicrawler.services.delivery_trend import preview_delivery_trend
from omnicrawler.services.delivery_views import load_view
from omnicrawler.state import StateStore


def test_trend_comparison_exposes_observed_drop_without_guessing_cause(tmp_path: Path, capsys, monkeypatch) -> None:
    config = tmp_path / "task.yaml"
    config.write_text(json.dumps({
        "project": {"name": "trend", "root": ".", "workspace": "work"},
        "source": {"kind": "static_html", "seeds": ["https://example.test/"]},
    }), encoding="utf-8")
    database = tmp_path / "work" / "state.sqlite3"
    request = CrawlRequest("https://example.test/")
    with StateStore(database) as state:
        run = state.start_run("trend", str(config))
        inputs = [
            *({"date": "2030-01-12", "entity": k} for k in ["a", "b", "c", "d", "e", "a"]),
            *({"date": "2030-02-12", "entity": k} for k in ["a", "b", "c"]),
            {"date": None, "entity": "unknown date"},
            {"date": "2030-02-12", "entity": False},
            {"date": "2030-03-01", "entity": "outside exclusive end"},
        ]
        state.save_records(run, request, [ExtractedRecord(request.url, "supplier", row) for row in inputs])
        state.finish_run(run, "succeeded", {})
    named = tmp_path / "view.json"
    view_dir = tmp_path / "views"
    named.write_text(json.dumps({"version": 1, "name": "Suppliers", "fields": ["date", "entity"]}), encoding="utf-8")
    main(["delivery", "view-save", str(named), "--view-dir", str(view_dir)])
    capsys.readouterr()
    definition = tmp_path / "trend.json"
    body = {"version": 1, "date_path": ["date"], "entity_path": ["entity"],
            "previous": ["2030-01-01", "2030-02-01"], "current": ["2030-02-01", "2030-03-01"]}
    definition.write_text(json.dumps(body), encoding="utf-8")
    args = ["delivery", "trend-preview", "-c", str(config), "--run-id", run, "--view", "Suppliers",
            "--view-dir", str(view_dir), "--definition", str(definition)]
    database_before = database.read_bytes()
    main(args)
    report = json.loads(capsys.readouterr().out)
    assert report["observed_change_pct"] == -40
    assert report["windows"]["previous"]["observed_distinct_entities"] == 5
    assert report["windows"]["previous"]["contributing_rows"] == 6
    assert report["windows"]["current"]["unknown_entity_rows"] == report["unknown_date_rows"] == 1
    assert report["previous_entities_not_observed_in_current"] == {"count": 2, "sample": ["d", "e"]}
    assert report["cause"] == "not_determined" and not report["applied"] and report["network_requests"] == 0
    main(args)
    assert json.loads(capsys.readouterr().out) == report and database.read_bytes() == database_before
    definition.write_text(json.dumps({**body, "current": ["2030-01-15", "2030-03-01"]}), encoding="utf-8")
    with pytest.raises(ValueError, match="不重叠"):
        preview_delivery_trend(database, run, load_view(view_dir, "Suppliers"), definition, privacy=DeliveryPrivacy())
    assert database.read_bytes() == database_before

    from omnicrawler.services import delivery_bundle

    definition.write_text(json.dumps(body), encoding="utf-8")
    monkeypatch.setattr(delivery_bundle, "_MAX_PREVIEW_SCAN_ROWS", 3)
    prefix = preview_delivery_trend(database, run, load_view(view_dir, "Suppliers"), definition,
                                    privacy=DeliveryPrivacy())
    assert prefix["scan_truncated"] is True
    assert prefix["observed_change_pct"] is None and prefix["previous_entities_not_observed_in_current"]["count"] is None
    assert database.read_bytes() == database_before


def _trend(tmp_path, rows, privacy, *, nested=False, last_evidence=None):
    import hashlib

    from omnicrawler.services.delivery_bundle import preview_bundle
    from omnicrawler.services.delivery_views import DeliveryView

    database = tmp_path / "work" / "state.sqlite3"
    request = CrawlRequest("https://example.test/")
    records = []
    for day, entity in rows:
        data = {"date": day, "note": "fixture", "entity": entity}
        if nested:
            data["branch"] = {"entity": data.pop("entity")}
        records.append(ExtractedRecord(request.url, "supplier", data))
    if last_evidence:
        records[-1].evidence.update(last_evidence)
    with StateStore(database) as state:
        run = state.start_run("trend", "task.yaml")
        state.save_records(run, request, records)
        state.finish_run(run, "succeeded", {})
    path = ["branch", "entity"] if nested else ["entity"]
    view = (DeliveryView("Trend", ("date", "note"), field_paths=(tuple(path),))
            if nested else DeliveryView("Trend", ("date", "note", "entity")))
    definition = tmp_path / "windows.json"
    definition.write_text(json.dumps({
        "version": 1, "date_path": ["date"], "entity_path": path,
        "previous": ["2030-01-01", "2030-02-01"], "current": ["2030-02-01", "2030-03-01"],
    }), encoding="utf-8")
    before = database.read_bytes()
    projected = preview_bundle(database, run, view, privacy=privacy)["rows"]
    expected = b"".join((json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
                        for item in projected)
    report = preview_delivery_trend(database, run, view, definition, privacy=privacy)
    assert database.read_bytes() == before
    assert report["evidence_sha256"] == hashlib.sha256(expected).hexdigest()
    assert report["rows_scanned"] == len(rows) and report["scan_truncated"] is False
    assert report["cause"] == "not_determined" and not report["applied"] and report["network_requests"] == 0
    return report


@pytest.mark.parametrize(("action", "nested"), [
    ("mask", False), ("mask", True), ("alias", False), ("label", False), ("remove", False), ("remove", True),
])
def test_transformed_entity_is_not_a_trend_identity(tmp_path, action, nested):
    key = "branch" if nested else "entity"
    policy = DeliveryPrivacy(enabled=True, rules={(key,): action}, alias_key=b"fixture")
    rows = [("2030-01-01", "AB12CD"), ("2030-01-31", "AB34CD"), ("2030-02-01", "AB56CD")]
    report = _trend(tmp_path, rows, policy, nested=nested)
    assert not any(s in json.dumps(report) for s in ("AB12CD", "AB34CD", "AB56CD", "AB**CD", "alias:"))
    for name, count in (("previous", 2), ("current", 1)):
        window = report["windows"][name]
        assert window["observed_distinct_entities"] == 0
        assert window["unknown_entity_rows"] == window["contributing_rows"] == count
    assert report["observed_change_pct"] is None
    assert report["previous_entities_not_observed_in_current"] == {"count": None, "sample": []}


@pytest.mark.parametrize("affected", ["previous", "current"])
def test_mixed_trend_retains_known_entities_but_not_aggregate_or_samples(tmp_path, affected):
    p, c = "2030-01-01", "2030-02-01"
    rows = [(p if affected == "previous" else c, "ab11@example.invalid"), (p, "visible"),
            (p, "visible"), (p, "other"), (c, "visible")]
    report = _trend(tmp_path, rows, DeliveryPrivacy(enabled=True, action="mask"))
    assert "example.invalid" not in json.dumps(report)
    for name, known in (("previous", 2), ("current", 1)):
        window = report["windows"][name]
        assert window["unknown_entity_rows"] == int(affected == name)
        assert window["observed_distinct_entities"] == known
    assert report["observed_change_pct"] is None
    assert report["previous_entities_not_observed_in_current"] == {"count": None, "sample": []}


@pytest.mark.parametrize("transformed", [False, True])
def test_trend_literal_stars_depend_on_this_path_in_this_window(tmp_path, transformed):
    # On the same rendered bytes only the actual transformation loses identity.
    rules = {("note",): "mask"}
    if transformed:
        rules[("entity",)] = "mask"
    policy = DeliveryPrivacy(enabled=True, action="mask", rules=rules)
    rows = [("2030-01-01", "AB**CD"), ("2030-02-01", "AB**CD"), ("2030-03-01", "ab11@example.invalid")]
    report = _trend(tmp_path, rows, policy)
    for window in report["windows"].values():
        assert window["observed_distinct_entities"] == int(not transformed)
        assert window["contributing_rows"] == 1 and window["unknown_entity_rows"] == int(transformed)
    assert report["observed_change_pct"] == (None if transformed else 0.0)
    assert report["previous_entities_not_observed_in_current"] == {"count": None if transformed else 0, "sample": []}


@pytest.mark.parametrize("retained", [False, True])
@pytest.mark.parametrize("nested", [False, True])
def test_removed_retained_alias_cannot_imply_an_absent_entity(tmp_path, nested, retained):
    p, c = "2030-01-01", "2030-02-01"
    rows = [(p, "old"), (p, "same"), (c, "same"), (c, "old")]
    alias = "old" if retained else "previous-value"
    source = "branch" if nested else "entity"
    evidence = {"_field_alias_conflicts_2": [{"field": "canonical", "values": {
        "canonical": "not-published", source: {"entity": alias} if nested else alias,
    }}]}
    policy = DeliveryPrivacy(enabled=True, rules={("canonical",): "remove"})
    report = _trend(tmp_path, rows, policy, nested=nested, last_evidence=evidence)
    assert report["windows"]["previous"]["observed_distinct_entities"] == 2
    assert report["windows"]["current"]["observed_distinct_entities"] == 2 - int(retained)
    assert report["windows"]["current"]["unknown_entity_rows"] == int(retained)
    assert report["observed_change_pct"] == (None if retained else 0.0)
    assert report["previous_entities_not_observed_in_current"] == {"count": None if retained else 0, "sample": []}
    assert not any(s in json.dumps(report) for s in ('"old"', "not-published", "previous-value"))


def test_removed_subtree_marks_only_existing_selected_paths():
    from collections import Counter

    from omnicrawler.services.delivery_bundle import _projected_row

    data = {"branch": {"note": "fixture"}, "alternate": {"entity": "fixture"}, "other": {"entity": "same"}}
    evidence = {"_field_alias_conflicts": [{"field": "canonical", "values": {
        "canonical": "not-published", "alternate": data["alternate"],
    }}]}
    paths = (("branch", "entity"), ("branch", "note"), ("alternate", "entity"), ("alternate", "note"),
             ("other", "entity"))
    policy = DeliveryPrivacy(enabled=True, rules={("branch",): "remove", ("canonical",): "remove"})
    normal, tracked = Counter[str](), Counter[str]()
    comparable: set[tuple[str, ...]] = set()
    expected = _projected_row(data, evidence, paths, policy, normal)
    checked = _projected_row(data, evidence, paths, policy, tracked, comparable=comparable)
    assert checked == expected and normal == tracked
    assert checked[0] == {"other": {"entity": "same"}}
    assert comparable == {("branch", "entity"), ("alternate", "note"), ("other", "entity")}
