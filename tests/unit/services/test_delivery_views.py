import json
from pathlib import Path
from zipfile import ZipFile

import pytest

from omnicrawler.services import delivery_bundle
from omnicrawler.services.delivery_bundle import create_bundle, preview_bundle, verify_bundle
from omnicrawler.services.delivery_views import load_view, parse_view, save_view
from omnicrawler.services.result_facets import load_quality_snapshot
from omnicrawler.state.state_store import StateStore


def _definition() -> dict:
    return {"version": 1, "name": "Delivery reports", "fields": ["title", "id", "notes"], "quality": ["review", "unassessed"]}


def test_view_is_portable_and_atomic(tmp_path: Path) -> None:
    definition = _definition()
    directory = tmp_path / "machine-local-workspace"
    view = save_view(directory, definition, field_ids=["id", "title", "notes"])
    (stored,) = directory.iterdir()
    assert json.loads(stored.read_text(encoding="utf-8")) == definition
    assert str(tmp_path) not in stored.read_text(encoding="utf-8")
    assert load_view(directory, "delivery reports") == view

    with pytest.raises(ValueError, match="字段目录"):
        load_view(directory, view.name, field_ids=["title"])
    with pytest.raises(ValueError):
        save_view(directory, {**definition, "output_path": str(tmp_path / "private.zip")})
    assert load_view(directory, view.name) == view

    other = save_view(directory, {**definition, "name": "其他", "fields": ["备注"]})
    updated = save_view(directory, {**definition, "fields": ["id"]})
    assert load_view(directory, view.name) == updated
    assert load_view(directory, other.name) == other


def test_load_rejects_duplicate_view_keys(tmp_path: Path) -> None:
    view = save_view(tmp_path, _definition())
    (stored,) = tmp_path.iterdir()
    raw = stored.read_text(encoding="utf-8").replace("{", '{"version": 0,', 1)
    stored.write_text(raw, encoding="utf-8")
    with pytest.raises(ValueError, match="重复字段"):
        load_view(tmp_path, view.name)


@pytest.mark.parametrize("override", [
    {"version": 2}, {"version": True}, {"version": 1.0},
    {"name": "../test"}, {"name": "C:\\Users\\test"}, {"name": "trailing "},
    {"fields": []}, {"fields": "id"}, {"fields": ["id", "id"]}, {"fields": [None]},
    {"fields": ["E:\\workspace\\secret"]},
    {"quality": "review"}, {"quality": ["review", "review"]}, {"quality": ["wrong"]},
])
def test_view_rejects_invalid_or_machine_specific_definitions(override: dict) -> None:
    with pytest.raises(ValueError):
        parse_view({**_definition(), **override})


@pytest.fixture
def stored_run(tmp_path: Path) -> tuple[Path, str]:
    db = tmp_path / "fixture.sqlite3"
    valid = {"review_required": False, "validation_errors": [], "missing_required": []}
    review = {**valid, "duplicate": True}
    with StateStore(db) as state:
        run_id = state.start_run("fixture", str(tmp_path / "private-config.yaml"))
        other = state.start_run("unrelated", "unrelated.yaml")
        with state.conn:
            state.conn.executemany(
                "INSERT INTO records(record_id,source_url,record_type,created_at,data_json,"
                "evidence_json,run_id,request_fingerprint) VALUES(?,?,?,?,?,?,?,?)",
                [
                    (f"r{id_}", "https://example.invalid/private", "row", "2026-12-06",
                     json.dumps({"id": id_, "hidden": "private", **extra}), json.dumps(evidence), run, f"fp{id_}")
                    for id_, extra, evidence, run in [
                        (0, {"title": "Excluded"}, {"_quality": valid}, run_id),
                        (1, {"title": "Null", "notes": None}, {"_quality": review}, run_id),
                        (2, {"title": "Missing"}, {"private": "excluded evidence"}, run_id),
                        (3, {"title": "Empty", "notes": ""}, {"_quality": review}, run_id),
                        (4, {"title": "Other run"}, {"_quality": review}, other),
                    ]
                ],
            )
        state.finish_run(run_id, "partial_success", {})
    return db, run_id


def test_preview_matches_filtered_bundle_and_facet_classification(
    tmp_path: Path, stored_run: tuple[Path, str],
) -> None:
    db, run_id = stored_run
    draft = parse_view(_definition())
    save_view(tmp_path / "views", _definition())
    loaded = load_view(tmp_path / "views", draft.name)
    preview = preview_bundle(db, run_id, draft, limit=2)
    package = tmp_path / "selected.zip"
    manifest = create_bundle(db, package, run_id, view=loaded)
    with ZipFile(package) as archive:
        delivered = [json.loads(line) for line in archive.read("records.jsonl").splitlines()]
        assert b"private" not in archive.read("records.jsonl")
        assert b"private-config" not in archive.read("datapackage.json")
    assert delivered == [
        {"title": "Null", "id": 1, "notes": None}, {"title": "Missing", "id": 2},
        {"title": "Empty", "id": 3, "notes": ""},
    ]
    assert preview["rows"] == delivered[:2]
    assert tuple(preview["rows"][0]) == ("title", "id", "notes")
    assert preview["truncated"] and preview["truncation_reason"] == "limit"
    tail = preview_bundle(db, run_id, loaded, limit=2, offset=1)
    assert tail["rows"] == delivered[1:]
    assert not tail["truncated"]
    assert preview["run"] == manifest["run"] == {"id": run_id, "status": "partial_success", "coverage": "partial"}
    snapshot = load_quality_snapshot(db, run_id)
    assert snapshot.counts == {"valid": 1, "review": 2, "unassessed": 1}
    assert manifest["resources"][0]["schema"]["fields"][2] == {
        "name": "notes", "observed_types": ["null", "string"], "missing": 1,
    }
    assert verify_bundle(package)["ok"]


def test_nested_delivery_preserves_only_selected_paths(tmp_path: Path, stored_run: tuple[Path, str]) -> None:
    db, run_id = stored_run
    with StateStore(db) as state, state.conn:
        for record_id, payload in (
            ("r1", {"id": "0007", "metrics.amount": "literal",
                    "metrics": {"amount": 0, "fee": None, "internal_note": "private note"}}),
            ("r2", {"id": 7, "metrics": {"internal_note": "private note"}}),
            ("r3", {"id": 8, "metrics": None}),
        ):
            state.conn.execute("UPDATE records SET data_json=? WHERE record_id=?", (json.dumps(payload), record_id))
    definition = {"version": 2, "name": "metrics", "fields": ["id", "metrics.amount"],
                  "field_paths": [["metrics", "amount"], ["metrics", "fee"]]}
    view = save_view(tmp_path / "views", definition, field_ids=["id", "metrics", "metrics.amount"])
    assert load_view(tmp_path / "views", view.name).to_dict() == {**definition, "quality": []}
    target = tmp_path / "metrics.zip"
    manifest = create_bundle(db, target, run_id, view=view)
    with ZipFile(target) as archive:
        rows = [json.loads(line) for line in archive.read("records.jsonl").splitlines()]
        assert all(b"internal_note" not in archive.read(member) for member in archive.namelist())
    assert rows[1:] == [
        {"id": "0007", "metrics.amount": "literal", "metrics": {"amount": 0, "fee": None}},
        {"id": 7},
        {"id": 8},
    ]
    assert preview_bundle(db, run_id, view)["rows"] == rows
    assert manifest["resources"][0]["schema"]["fields"][2:] == [
        {"path": ["metrics", "amount"], "observed_types": ["integer"], "missing": 3},
        {"path": ["metrics", "fee"], "observed_types": ["null"], "missing": 3},
    ]
    assert verify_bundle(target)["ok"]
    with pytest.raises(ValueError, match="同时选择"):
        parse_view({**definition, "fields": ["metrics"]})


@pytest.mark.parametrize("limit_kind", ["rows", "bytes"])
def test_preview_does_not_silently_report_complete_after_scan_limit(
    stored_run: tuple[Path, str], monkeypatch: pytest.MonkeyPatch, limit_kind: str,
) -> None:
    db, run_id = stored_run
    if limit_kind == "rows":
        monkeypatch.setattr(delivery_bundle, "_MAX_PREVIEW_SCAN_ROWS", 2)
        expected = [{"title": "Null", "id": 1, "notes": None}]
    else:
        monkeypatch.setattr(delivery_bundle, "_MAX_PREVIEW_SCAN_BYTES", 8)
        expected = []
    result = preview_bundle(db, run_id, parse_view(_definition()), limit=2)
    assert result["rows"] == expected
    assert result["truncated"] and result["truncation_reason"] == "scan_budget"


def test_large_raw_record_truncates_preview_and_does_not_publish_an_archive(
    tmp_path: Path, stored_run: tuple[Path, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, run_id = stored_run
    with StateStore(db) as state, state.conn:
        state.conn.execute("UPDATE records SET data_json=? WHERE record_id='r2'",
                           (json.dumps({"title": "small projection", "hidden": "x" * 1024}),))
    monkeypatch.setattr(delivery_bundle, "_MAX_SOURCE_ROW_BYTES", 256)
    view = parse_view(_definition())
    preview = preview_bundle(db, run_id, view)
    assert preview["rows"] == [{"title": "Null", "id": 1, "notes": None}]
    assert preview["truncation_reason"] == "scan_budget"
    target = tmp_path / "oversized.zip"
    with pytest.raises(ValueError, match="原始交付记录"):
        create_bundle(db, target, run_id, view=view)
    assert not target.exists()
    assert not list(tmp_path.glob(".delivery-*.zip"))


def test_duplicate_source_keys_fail_both_preview_and_delivery(
    tmp_path: Path, stored_run: tuple[Path, str],
) -> None:
    db, run_id = stored_run
    with StateStore(db) as state, state.conn:
        duplicate = '{"id": 2, "title": "Duplicate", "notes": {"label": "one", "label": "two"}}'
        state.conn.execute("UPDATE records SET data_json=? WHERE record_id='r2'", (duplicate,))
    view = parse_view(_definition())
    with pytest.raises(ValueError, match="重复字段"):
        preview_bundle(db, run_id, view)
    with pytest.raises(ValueError, match="重复字段"):
        create_bundle(db, tmp_path / "invalid.zip", run_id, view=view)
    assert not (tmp_path / "invalid.zip").exists()


def test_delivery_verifier_rejects_duplicate_manifest_keys_even_with_matching_last_value(
    tmp_path: Path, stored_run: tuple[Path, str],
) -> None:
    db, run_id = stored_run
    good, bad = tmp_path / "good.zip", tmp_path / "bad.zip"
    create_bundle(db, good, run_id, view=parse_view(_definition()))
    with ZipFile(good) as original, ZipFile(bad, mode="w") as modified:
        raw = original.read("datapackage.json").replace(b"{", b'{"profile": "ignored",', 1)
        modified.writestr("datapackage.json", raw)
        modified.writestr("records.jsonl", original.read("records.jsonl"))
    with pytest.raises(ValueError, match="重复字段"):
        verify_bundle(bad)


def test_no_matches_preserves_fields_without_creating_null_rows(tmp_path: Path, stored_run: tuple[Path, str]) -> None:
    db, _ = stored_run
    view = parse_view({**_definition(), "quality": ["valid"]})
    with StateStore(db) as state:
        target_run = state.start_run("empty", "empty.yaml")
        state.finish_run(target_run, "succeeded", {})
    preview = preview_bundle(db, target_run, view)
    assert preview["rows"] == [] and not preview["truncated"]
    assert preview["view"]["fields"] == ["title", "id", "notes"]
    result = create_bundle(db, tmp_path / "empty.zip", target_run, view=view)
    resource = result["resources"][0]
    assert resource["rows"] == 0
    assert [field["name"] for field in resource["schema"]["fields"]] == ["title", "id", "notes"]
