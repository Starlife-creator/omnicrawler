import json
import shutil
from pathlib import Path
from zipfile import ZipFile

import pytest

from omnicrawler.services.delivery_bundle import create_bundle, verify_bundle
from omnicrawler.state.state_store import StateStore


def test_portable_delivery_is_field_selected_and_self_verifying(tmp_path: Path):
    db = tmp_path / "fixture.db"
    with StateStore(db) as state:
        run_id = state.start_run("private workspace", "never-shared.yaml")
        with state.conn:
            state.conn.executemany(
                "INSERT INTO records(record_id,source_url,record_type,created_at,data_json,"
                "evidence_json,run_id,request_fingerprint) VALUES(?,?,?,?,?,?,?,?)",
                [
                    ("one", "https://example.invalid/sensitive", "row", "2026-12-06",
                     json.dumps({"id": 9007199254740993, "price": None, "exclude": "fixture-exclude"}), "{}", run_id, "a"),
                    ("two", "https://example.invalid/sensitive", "row", "2026-12-06",
                     json.dumps({"id": "2"}), '{"notes":"fixture-exclude"}', run_id, "b"),
                ],
            )
        state.finish_run(run_id, "succeeded", {"export": {"delivery": {"budget_exhausted": True}}})
    package = tmp_path / "data.zip"
    manifest = create_bundle(db, package, run_id, ["id", "price"])
    assert manifest["run"] == {"id": run_id, "status": "succeeded", "coverage": "partial"}
    assert manifest["resources"][0]["schema"]["fields"] == [
        {"name": "id", "observed_types": ["integer", "string"], "missing": 0},
        {"name": "price", "observed_types": ["null"], "missing": 1},
    ]
    moved_path = tmp_path / "receiver"
    moved_path.mkdir()
    moved = Path(shutil.copy2(package, moved_path / "received.zip"))
    with ZipFile(moved) as archive:
        assert archive.namelist() == ["records.jsonl", "datapackage.json"]
        records = archive.read("records.jsonl")
        assert b"9007199254740993" in records
        assert b"fixture-exclude" not in records
        assert b"example.invalid" not in records
        assert b"never-shared.yaml" not in archive.read("datapackage.json")
    assert verify_bundle(moved)["authenticity_verified"] is False
    with pytest.raises(FileExistsError):
        create_bundle(db, package, run_id, ["id"])
    assert verify_bundle(package)["ok"]


@pytest.mark.parametrize("defect", ["missing", "data", "schema"])
def test_portable_delivery_rejects_incomplete_or_changed_content(tmp_path: Path, defect: str):
    db = tmp_path / "fixture.db"
    with StateStore(db) as state:
        run_id = state.start_run("fixture", "fixture.yaml")
        state.finish_run(run_id, "succeeded", {})
    original = tmp_path / "original.zip"
    manifest = create_bundle(db, original, run_id, ["id"])
    changed = tmp_path / "changed.zip"
    with ZipFile(changed, "w") as archive:
        if defect != "missing":
            archive.writestr("records.jsonl", '{"id": "changed"}\n' if defect == "data" else "")
        if defect == "schema":
            manifest["resources"][0]["schema"]["fields"][0]["observed_types"] = ["number"]
        archive.writestr("datapackage.json", json.dumps(manifest))
    with pytest.raises(ValueError):
        verify_bundle(changed)


def test_non_delivery_zip_is_rejected_before_opening_full_directory(tmp_path: Path, monkeypatch):
    from omnicrawler.services import delivery_bundle

    archive = tmp_path / "ordinary.zip"
    with ZipFile(archive, "w") as out:
        for index in range(10):
            out.writestr(f"notes-{index}.txt", "synthetic notes")

    def forbid_open(*args, **kwargs):
        pytest.fail("unexpectedly built the index of a non-delivery zip")

    monkeypatch.setattr(delivery_bundle, "ZipFile", forbid_open)
    with pytest.raises(ValueError, match="双文件归档"):
        verify_bundle(archive)


@pytest.mark.parametrize("queue_state", ["in_progress", "blocked"])
def test_handoff_keeps_known_unfinished_legacy_frontier_partial(tmp_path: Path, queue_state: str):
    db = tmp_path / "legacy.db"
    with StateStore(db) as state:
        run_id = state.start_run("legacy", "task.yaml")
        state.finish_run(run_id, "succeeded", {"frontier": {"done": 4, queue_state: 1}})
    manifest = create_bundle(db, tmp_path / "records.zip", run_id, ["id"])
    assert manifest["run"] == {"id": run_id, "status": "succeeded", "coverage": "partial"}


def test_creation_does_not_reparse_its_jsonl_but_verifier_still_does(tmp_path, monkeypatch):
    from omnicrawler.services import delivery_bundle

    database = tmp_path / "records.db"
    with StateStore(database) as state:
        run_id = state.start_run("test delivery", "task.yaml")
        with state.conn:
            state.conn.executemany(
                "INSERT INTO records(record_id,source_url,record_type,created_at,data_json,"
                "evidence_json,run_id,request_fingerprint) VALUES(?,?,?,?,?,?,?,?)",
                [(str(i), "https://fixture.invalid/", "row", "2030-01-01", json.dumps({"id": i, "value": None}),
                  "{}", run_id, str(i)) for i in range(12)],
            )
        state.finish_run(run_id, "succeeded", {})
    raw_row = delivery_bundle._row
    calls = []

    def read_row(raw):
        calls.append(type(raw))
        return raw_row(raw)

    monkeypatch.setattr(delivery_bundle, "_row", read_row)
    path = tmp_path / "verified.zip"
    create_bundle(database, path, run_id, ["id", "value"])
    assert calls == [str] * 12
    calls.clear()
    assert verify_bundle(path)["ok"]
    assert calls == [bytes] * 13  # The archive manifest plus all twelve rows.
