import json
import shutil
from pathlib import Path
from zipfile import ZipFile

import pytest

from omnicrawler.pipeline_ops.record_batch_delivery import batch_input_manifest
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


@pytest.mark.parametrize(("stage", "key", "status", "payload", "finished"), [
    ("projected_records", "plugin-v1:old", "succeeded", {}, "succeeded"),
    ("plugin_batch_inputs", "selection", "succeeded", {}, "succeeded"),
    ("plugin_batch_error", "input", "failed", {}, "failed"),
    ("plugin_batch_retry", "parent", "succeeded", {}, "partial_success"),
    ("plugin_batch_reuse", "source", "succeeded", {}, "succeeded"),
    ("plugin_batch_delivery", "required", "pending", {}, "succeeded"),
    ("plugin_batch_delivery", "required", "failed", {"reason": "retry_export_incomplete"}, "failed"),
    ("plugin_batch_delivery", "required", "succeeded", {"sources": 1, "accepted_sources": 1}, "cancelled"),
    ("plugin_batch_delivery", "required", "succeeded", {"sources": 2, "accepted_sources": 1}, "succeeded"),
    ("plugin_batch_delivery", "required", "succeeded", {"sources": 1, "accepted_sources": True}, "succeeded"),
    ("plugin_batch_delivery", "required", "succeeded", {}, "succeeded"),
    ("plugin_batch_delivery", "required", "succeeded", {"sources": 0, "accepted_sources": 0}, "succeeded"),
])
def test_bundle_rejects_unsealed_or_inconsistent_batch_before_staging(
    tmp_path, monkeypatch, stage, key, status, payload, finished,
):
    from omnicrawler.services import delivery_bundle

    db = tmp_path / "state.sqlite3"
    with StateStore(db) as state:
        run = state.start_run("batch", "task.yaml")
        state.save_checkpoint(run, stage, key, payload, status=status)
        if stage == "plugin_batch_delivery":
            state.save_checkpoint(run, "plugin_batch_inputs", "selection", batch_input_manifest(["fp"]))
            state.save_checkpoint(run, "projected_records", "plugin-v1:fp",
                                  {"request_fingerprint": "fp", "record_ids": ["one"]})
        state.finish_run(run, finished, {})
    target = tmp_path / "never.zip"
    monkeypatch.setattr(delivery_bundle, "NamedTemporaryFile", lambda **kw: pytest.fail("staging began"))
    expected = "该次补跑的输入已接收" if payload.get("reason") == "retry_export_incomplete" else "插件批次"
    with pytest.raises(ValueError, match=expected):
        create_bundle(db, target, run, ["id"])
    assert not target.exists()


@pytest.mark.parametrize("gap", ["missing", "empty", "extra", "failed", "error", "selection", "no_fingerprint",
                                 "other_input", "missing_selection", "duplicate_source"])
def test_bundle_batch_needs_same_run_source_receipts(tmp_path, gap):
    db = tmp_path / "state.sqlite3"
    with StateStore(db) as state:
        run = state.start_run("batch", "task.yaml")
        state.save_checkpoint(run, "plugin_batch_delivery", "required", {"sources": 1, "accepted_sources": 1})
        if gap != "missing":
            proof: dict[str, object] = {"record_ids": [] if gap == "empty" else ["one"]}
            if gap != "no_fingerprint":
                proof["request_fingerprint"] = "fp"
            state.save_checkpoint(run, "projected_records", "plugin-v1:fp", proof,
                                  status="failed" if gap == "failed" else "succeeded")
        if gap == "extra":
            state.save_checkpoint(run, "projected_records", "plugin-v1:another",
                                  {"request_fingerprint": "another", "record_ids": ["two"]})
        if gap == "error":
            state.save_checkpoint(run, "plugin_batch_error", "another", {}, status="failed")
        if gap == "duplicate_source":
            state.save_checkpoint(run, "projected_records", "plugin-v1:dup",
                                  {"request_fingerprint": "fp", "record_ids": ["two"]})
        if gap != "missing_selection":
            selection = batch_input_manifest(["other" if gap == "other_input" else "fp"])
            if gap == "selection":
                selection["count"] = 2
            state.save_checkpoint(run, "plugin_batch_inputs", "selection", selection)
        state.finish_run(run, "succeeded", {})
    target = tmp_path / "never.zip"
    with pytest.raises(ValueError, match="批次"):
        create_bundle(db, target, run, ["id"])
    assert not target.exists() and not list(tmp_path.glob(".delivery-*"))


@pytest.mark.parametrize("finished", ["failed", "cancelled", "partial_success"])
def test_bundle_keeps_ordinary_partial_run_eligible(tmp_path, finished):
    db = tmp_path / "state.sqlite3"
    with StateStore(db) as state:
        run = state.start_run("ordinary", "task.yaml")
        state.save_checkpoint(run, "projected_records", "builtin:one", {})
        state.finish_run(run, finished, {})
        other = state.start_run("batch", "task.yaml")
        state.save_checkpoint(other, "plugin_batch_delivery", "required", {}, status="pending")
        state.finish_run(other, "cancelled", {})
    target = tmp_path / "ordinary.zip"
    assert create_bundle(db, target, run, ["id"])["run"]["coverage"] == "partial"
    assert verify_bundle(target)["ok"]


def test_bundle_batch_seal_and_rows_use_same_read_snapshot(tmp_path, monkeypatch):
    from omnicrawler.services import delivery_bundle

    db, target = tmp_path / "state.sqlite3", tmp_path / "snapshot.zip"
    with StateStore(db) as state:
        run = state.start_run("batch", "task.yaml")
        state.save_checkpoint(run, "plugin_batch_delivery", "required", {}, status="pending")
        state.finish_run(run, "succeeded", {})
        observed = delivery_bundle._run_receipt

        def another_writer(*args):
            result = observed(*args)
            with state.conn:
                state.conn.execute(
                    "INSERT INTO records(record_id,source_url,record_type,created_at,data_json,"
                    "evidence_json,run_id,request_fingerprint) VALUES(?,?,?,?,?,?,?,?)",
                    ("one", "file:///local.txt", "row", "2026-12-06", '{"id":2}', "{}", run, "fp"),
                )
            state.save_checkpoint(run, "projected_records", "plugin-v1:fp",
                                  {"request_fingerprint": "fp", "record_ids": ["one"]})
            state.save_checkpoint(run, "plugin_batch_inputs", "selection", batch_input_manifest(["fp"]))
            state.save_checkpoint(run, "plugin_batch_delivery", "required",
                                  {"sources": 1, "accepted_sources": 1})
            return result

        with monkeypatch.context() as patch:
            patch.setattr(delivery_bundle, "_run_receipt", another_writer)
            with pytest.raises(ValueError, match="批次"):
                create_bundle(db, target, run, ["id"])
        assert not target.exists()
    assert create_bundle(db, target, run, ["id"])["resources"][0]["rows"] == 1
    assert verify_bundle(target)["ok"]
