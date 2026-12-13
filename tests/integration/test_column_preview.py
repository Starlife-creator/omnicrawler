"""#43: prove a real archived, source-grouped column preview is immutable."""
from __future__ import annotations

import csv
import hashlib
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from omnicrawler.cli import main
from omnicrawler.extraction.extractors import JSONProcessor
from omnicrawler.pipeline import Pipeline
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.state.state_store import StateStore


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def snapshot(tmp: Path) -> dict[str, str]:
    # Read already closed connections only; include old delivery, raw bytes, SQLite and WAL.
    return {file.relative_to(tmp).as_posix(): digest(file) for file in tmp.rglob("*") if file.is_file()}


def prepare(tmp: Path, *, duplicate: bool = False, has_identity: bool = True) -> dict:
    rows = [{"sku": key, "label": "same-label-not-the-key", "old": "old", "new": value}
            for key, value in [(1, False), (True, 0), ("1", None), ("001", "1.20")]]
    if duplicate:
        # Identical old data but conflicting new values must NOT pick the first/last item.
        rows.append({**rows[-1], "new": "9.50"})
    task = {
        "project": {"name": "Column preview", "task_id": "column-preview", "workspace": "work"},
        "source": {"kind": "file", "local_files": ["input.json"]},
        "crawl": {"concurrency": 1, "max_depth": 0, "max_pages": 1},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": {
            "sku": {"path": "sku"}, "label": {"path": "label"}, "price": {"path": "old"},
        }},
        "updates": {"enabled": True, "identity_fields": ["sku"] if has_identity else []},
        "incremental": {"archive_raw": True},
        "outputs": {"jsonl": True, "csv": True, "xlsx": False},
    }
    config = tmp / "task.yaml"
    config.write_text(json.dumps(task), encoding="utf-8")
    source = tmp / "input.json"
    source.write_text(json.dumps(rows), encoding="utf-8")
    result = ApplicationService(config).run()
    assert result["status"] == "succeeded", result
    run = result["run_id"]
    db = tmp / "work" / "state.sqlite3"
    with closing(sqlite3.connect(db.resolve(strict=True).as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
        records = conn.execute("SELECT record_id,data_json FROM records WHERE run_id=?", (run,)).fetchall()
        archive, sha, fingerprint = conn.execute(
            "SELECT raw_path,content_sha256,request_fingerprint FROM responses WHERE run_id=?", (run,),
        ).fetchone()
        observation = json.loads(conn.execute(
            "SELECT payload_json FROM stage_checkpoints WHERE run_id=? AND stage='record_observation' "
            "AND idempotency_key=?", (run, fingerprint),
        ).fetchone()[0])
    assert observation["content_sha256"] == sha == digest(Path(archive)) == digest(source)
    assert len(observation["records"]) == len(rows)
    ids = {json.dumps(json.loads(data)["sku"]): rid for rid, data in records}
    assert set(ids) == {"1", "true", '"1"', '"001"'}, records
    source.write_text('[{"sku":1,"new":"LIVE-INPUT-MUST-NOT-WIN"}]', encoding="utf-8")
    return {"run": run, "config": config, "ids": ids, "sha": sha, "archive": Path(archive), "db": db}


def attempt(tmp, fixture, monkeypatch, capsys, *, field="price", path="new", run=None):
    seen = []
    process = JSONProcessor.process

    def observe(self, response):
        seen.append(set(self.config.section("extract")["fields"]))
        return process(self, response)

    def forbid(*_args, **_kwargs):
        pytest.fail("preview must never start Pipeline or open a writable StateStore")

    monkeypatch.setattr(Pipeline, "__init__", forbid)
    monkeypatch.setattr(StateStore, "__init__", forbid)
    monkeypatch.setattr(JSONProcessor, "process", observe)
    capsys.readouterr()
    baseline = snapshot(tmp)
    try:
        main(["reprocess", "-c", str(fixture["config"]), "--run-id", run or fixture["run"],
              "--record-id", fixture["ids"]["1"], "--preview-field", field, "--json-path", path])
    finally:
        assert snapshot(tmp) == baseline, "preview changed persisted bytes"
    raw = capsys.readouterr().out
    assert "same-label-not-the-key" not in raw and "LIVE-INPUT-MUST-NOT-WIN" not in raw
    return json.loads(raw), seen


def test_real_fixture_valid_without_preview(tmp_path):
    fixture = prepare(tmp_path)
    out = tmp_path / "work" / "output"
    assert len((out / "records.jsonl").read_text(encoding="utf-8").splitlines()) == 4
    with (out / "records.csv").open(encoding="utf-8-sig", newline="") as handle:
        assert len(list(csv.DictReader(handle))) == 4
    before = snapshot(tmp_path)
    assert fixture["sha"] and len(fixture["ids"]) == 4
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("field", ["price", "extra"])
def test_one_archive_one_pass_single_column_typed_identity(tmp_path, capsys, monkeypatch, field):
    f = prepare(tmp_path)
    with StateStore(f["db"]) as store:
        store.edit_record(f["ids"]['"1"'], "label", "unrelated-human-edit")
    report, seen = attempt(tmp_path, f, monkeypatch, capsys, field=field)
    assert seen == [{"sku", field}]
    assert report["status"] == "preview" and report["run_id"] == f["run"]
    assert report["content_sha256"] == f["sha"] and report["field"] == field
    assert len(report["candidates"]) == 4 and "unrelated-human-edit" not in json.dumps(report)
    by_id = {r["record_id"]: r for r in report["candidates"]}
    expected = {"1": False, "true": 0, '"1"': None, '"001"': "1.20"}
    for key, rid in f["ids"].items():
        row = by_id[rid]
        assert len(row["base_sha256"]) == 64
        assert row["before_present"] is (field == "price")
        if field == "price":
            assert row["before"] == "old"
        assert row["after_present"] is True and json.dumps(row["after"]) == json.dumps(expected[key])


@pytest.mark.parametrize("problem", ["duplicate", "missing_identity", "manual_edit", "raw_tamper", "wrong_run",
                                    "identity_edit", "config_change", "changed_base", "ambiguous_hits"])
def test_unsafe_preview_is_blocked_without_mutation(tmp_path, capsys, monkeypatch, problem):
    f = prepare(tmp_path, duplicate=problem == "duplicate", has_identity=problem != "missing_identity")
    if problem in {"manual_edit", "identity_edit"}:
        with StateStore(f["db"]) as store:
            store.edit_record(f["ids"]['"1"'], "price" if problem == "manual_edit" else "sku", "human")
    elif problem == "raw_tamper":
        f["archive"].write_bytes(f["archive"].read_bytes() + b" ")
    elif problem == "config_change":
        task = json.loads(f["config"].read_text(encoding="utf-8"))
        task["extract"]["fields"]["sku"]["path"] = "label"
        f["config"].write_text(json.dumps(task), encoding="utf-8")
    elif problem == "changed_base":
        with closing(sqlite3.connect(f["db"])) as conn, conn:
            conn.execute("UPDATE records SET data_json=json_set(data_json,'$.price','changed') WHERE record_id=?",
                         (f["ids"]['"1"'],))
    report, _ = attempt(tmp_path, f, monkeypatch, capsys,
                        run="wrong" if problem == "wrong_run" else None,
                        path="$.*" if problem == "ambiguous_hits" else "new")
    assert report["status"] == "blocked" and report["reason"]
    assert report["candidates"] == []


@pytest.mark.parametrize("args", [
    ["--json-path", "new"], ["--preview-field", "price"],
    ["--preview-field", "", "--json-path", "new"], ["--preview-field", "price", "--json-path", ""],
])
def test_incomplete_preview_never_falls_back(tmp_path, monkeypatch, args):
    fixture = prepare(tmp_path)
    baseline = snapshot(tmp_path)
    monkeypatch.setattr(Pipeline, "__init__", lambda *_args, **_kwargs: pytest.fail("entered ordinary reprocess"))
    with pytest.raises(SystemExit) as error:
        main(["reprocess", "-c", str(fixture["config"]), "--run-id", fixture["run"],
              "--record-id", fixture["ids"]["1"], *args])
    assert error.value.code != 0 and snapshot(tmp_path) == baseline


def test_pending_wal_cannot_be_ignored(tmp_path, capsys, monkeypatch):
    f = prepare(tmp_path)
    with closing(sqlite3.connect(f["db"])) as writer:
        writer.execute("UPDATE records SET data_json=json_set(data_json,'$.price','edited') WHERE record_id=?",
                       (f["ids"]["1"],))
        writer.commit()
        assert f["db"].with_name("state.sqlite3-wal").stat().st_size > 0
        report, seen = attempt(tmp_path, f, monkeypatch, capsys)
        assert report["status"] == "blocked" and "日志" in report["reason"]
        assert report["candidates"] == [] and not seen


@pytest.mark.parametrize("problem", ["foreign_path", "wrong_hash", "wrong_proof", "wrong_path", "missing_observation",
                                    "cancelled", "blank_identity", "reversed_observation"])
def test_source_and_identity_guards(tmp_path, capsys, monkeypatch, problem):
    f = prepare(tmp_path)
    with closing(sqlite3.connect(f["db"])) as db, db:
        if problem == "foreign_path":
            other = tmp_path / f["archive"].name
            other.write_bytes(f["archive"].read_bytes())
            db.execute("UPDATE responses SET raw_path=?", (str(other),))
        elif problem == "wrong_hash":
            db.execute("UPDATE stage_checkpoints SET payload_json=json_set(payload_json,'$.content_sha256','wrong') "
                       "WHERE stage='record_observation'")
        elif problem == "wrong_proof":
            db.execute("UPDATE records SET evidence_json=json_set(evidence_json,'$.price.clean_value','different')")
        elif problem == "wrong_path":
            db.execute("UPDATE records SET evidence_json=json_set(evidence_json,'$.price.path','other')")
        elif problem == "missing_observation":
            db.execute("DELETE FROM stage_checkpoints WHERE stage='record_observation'")
        elif problem == "cancelled":
            db.execute("UPDATE runs SET status='cancelled'")
        else:
            payload = json.loads(db.execute(
                "SELECT payload_json FROM stage_checkpoints WHERE stage='record_observation'",
            ).fetchone()[0])
            if problem == "blank_identity":
                payload["records"][0]["data"]["sku"] = " "
            else:
                payload["records"].reverse()
            db.execute("UPDATE stage_checkpoints SET payload_json=? WHERE stage='record_observation'",
                       (json.dumps(payload),))
    report, _ = attempt(tmp_path, f, monkeypatch, capsys)
    if problem == "reversed_observation":
        assert report["status"] == "preview"
        assert {r["record_id"]: r["after"] for r in report["candidates"]}[f["ids"]['"001"']] == "1.20"
    else:
        assert report["status"] == "blocked" and report["candidates"] == []


@pytest.mark.parametrize("race", ["same_bytes_new_archive", "database_timestamp"])
def test_rejects_mid_preview_changes_even_when_file_bytes_match(tmp_path, capsys, monkeypatch, race):
    f = prepare(tmp_path)
    process = JSONProcessor.process

    def change(self, response):
        if race == "same_bytes_new_archive":
            replacement = tmp_path / "replacement.json"
            replacement.write_bytes(f["archive"].read_bytes())
            replacement.replace(f["archive"])
        else:
            state = f["db"].stat()
            os.utime(f["db"], ns=(state.st_atime_ns, state.st_mtime_ns + 2_000_000_000))
        return process(self, response)

    monkeypatch.setattr(JSONProcessor, "process", change)
    report, _ = attempt(tmp_path, f, monkeypatch, capsys)
    assert report["status"] == "blocked" and "预演期间" in report["reason"]
    assert report["candidates"] == []


def test_hot_rollback_journal_is_not_ignored(tmp_path, capsys, monkeypatch):
    f = prepare(tmp_path)
    f["db"].with_name("state.sqlite3-journal").write_bytes(b"synthetic-pending-journal")
    report, seen = attempt(tmp_path, f, monkeypatch, capsys)
    assert report["status"] == "blocked" and "日志" in report["reason"]
    assert report["candidates"] == [] and not seen


@pytest.mark.parametrize(("field", "path"), [
    ("price", "$.missing"), ("price", "$"), ("price", "new[*]"), ("sku", "new"),
    ("_review", "new"), ("extra", "credentials.api_key"), ("password", "new"),
])
def test_missing_ambiguous_or_sensitive_target_does_not_publish(tmp_path, capsys, monkeypatch, field, path):
    f = prepare(tmp_path)
    report, _ = attempt(tmp_path, f, monkeypatch, capsys, field=field, path=path)
    assert report["status"] == "blocked" and report["candidates"] == []


def test_selected_missing_groups_archive_and_never_returns_sibling_values(tmp_path, capsys, monkeypatch):
    from omnicrawler.services import column_preview

    f = prepare(tmp_path)
    selected_ids = (f["ids"]["1"], f["ids"]["true"])
    entries = [
        {"record_id": selected_ids[0], "field": "extra", "json_path": "new"},
        {"record_id": selected_ids[1], "field": "extra", "json_path": "new"},
        {"record_id": selected_ids[1], "field": "price", "json_path": "new"},
        {"record_id": "not-from-this-run", "field": "extra", "json_path": "new"},
    ]
    selection = tmp_path / "cells.json"
    selection.write_text(json.dumps({"format": 1, "cells": entries}), encoding="utf-8")
    reads = []
    original = column_preview._source

    def trace(*args, **kwargs):
        reads.append(args[-1])
        return original(*args, **kwargs)

    monkeypatch.setattr(column_preview, "_source", trace)
    before = snapshot(tmp_path)
    capsys.readouterr()
    main(["reprocess", "-c", str(f["config"]), "--run-id", f["run"], "--selection", str(selection)])
    report = json.loads(capsys.readouterr().out)
    assert snapshot(tmp_path) == before and report["applied"] is False and report["network_requests"] == 0
    assert report["source_rule_groups"] == 2
    assert len(reads) == report["verified_source_archives"] == 1
    assert [cell["record_id"] for cell in report["cells"]] == [entry["record_id"] for entry in entries]
    assert [cell["state"] for cell in report["cells"]] == [
        "ready_for_review", "ready_for_review", "already_present", "not_in_run",
    ]
    assert json.dumps([cell["candidate"]["after"] for cell in report["cells"][:2]]) == "[false, 0]"
    assert f["ids"]['"001"'] not in json.dumps(report)
    from omnicrawler.core.config import load_config
    from omnicrawler.services.column_revisions import accept_column

    only = report["cells"][0]
    accepted = accept_column(
        load_config(f["config"]), run_id=f["run"], record_id=only["record_id"], field=only["field"],
        json_path=only["json_path"], confirm=only["candidate"]["confirm_token"], reason="verified from archive",
    )
    assert accepted["status"] == "accepted"
    assert all(digest(tmp_path / name) == sha for name, sha in before.items()
               if not name.startswith("work/state.sqlite3"))
    with closing(sqlite3.connect(f["db"])) as conn:
        rows = conn.execute("SELECT record_id,field_name FROM column_revisions").fetchall()
    assert rows == [(selected_ids[0], "extra")]


def test_selected_columns_rejects_duplicate_cells_without_touching_workspace(tmp_path):
    from omnicrawler.core.config import load_config
    from omnicrawler.services.column_preview import preview_selected_missing

    f = prepare(tmp_path)
    selection = tmp_path / "duplicates.json"
    cell = {"record_id": f["ids"]["1"], "field": "extra", "json_path": "new"}
    selection.write_text(json.dumps({"format": 1, "cells": [cell, {**cell, "json_path": "old"}]}), encoding="utf-8")
    before = snapshot(tmp_path)
    with pytest.raises(ValueError, match="重复"):
        preview_selected_missing(load_config(f["config"]), run_id=f["run"], selection=selection)
    assert snapshot(tmp_path) == before


def test_changed_archive_invalidates_every_rule_from_that_source(tmp_path, monkeypatch):
    from omnicrawler.core.config import load_config
    from omnicrawler.services import column_preview

    f = prepare(tmp_path)
    selection = tmp_path / "two-fields.json"
    entries = [{"record_id": f["ids"]["1"], "field": field, "json_path": "new"}
               for field in ("extra", "second")]
    selection.write_text(json.dumps({"format": 1, "cells": entries}), encoding="utf-8")
    original = column_preview._checked_preview

    def edit_after_first(*args, **kwargs):
        result = original(*args, **kwargs)
        if args[4] == "extra":
            path = f["archive"]
            path.write_bytes(path.read_bytes() + b" ")
        return result

    monkeypatch.setattr(column_preview, "_checked_preview", edit_after_first)
    report = column_preview.preview_selected_missing(load_config(f["config"]), run_id=f["run"], selection=selection)
    assert report["verified_source_archives"] == 0
    assert [cell["state"] for cell in report["cells"]] == ["archive_not_verified"] * 2
    assert all("candidate" not in item for item in report["cells"])
    assert report["network_requests"] == 0 and not report["applied"]
