from __future__ import annotations

import json
import sqlite3
import tracemalloc
from pathlib import Path

import pytest
import yaml

from omnicrawler.cli import main
from omnicrawler.core.comparison_scope import _comparison_scope
from omnicrawler.core.config import load_config
from omnicrawler.sdk.data import DatasetReader
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.current_dataset import materialize_current_dataset
from omnicrawler.services.getting_started import create_starter


def _dataset(tmp_path):
    path = create_starter(tmp_path / "dataset")
    raw = yaml.safe_load(path.read_text(encoding="utf8"))
    raw["extract"]["fields"]["region"] = {"path": "region"}
    raw["updates"] = {
        "enabled": True,
        "identity_fields": ["name", "region"],
        "revisit_completed": True,
        "notifications": {
            "enabled": True,
            "include_removed": True,
            "webhook_url": "https://example.test/hook",
        },
    }
    path.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf8")
    return path, path.parent / "items.json"


def _write(data_file, items):
    data_file.write_text(json.dumps({"items": items}, ensure_ascii=False), encoding="utf8")


def _lines(path):
    content = (path / "output" / "records.jsonl").read_bytes()
    return {json.loads(line)["data"]["name"]: line for line in content.splitlines()}


def test_current_dataset_is_live_stable_and_rebuildable_without_empty_overwrite(tmp_path):
    path, data_file = _dataset(tmp_path)
    items = [
        {"name": "苹果", "price": 10, "in_stock": True, "region": "north"},
        {"name": "香蕉", "price": 22, "in_stock": True, "region": "south"},
        {"name": "樱桃", "price": 33, "in_stock": False, "region": "east"},
    ]
    _write(data_file, items)
    assert ApplicationService(path).run()["status"] == "succeeded"
    out = tmp_path / "current"
    first = materialize_current_dataset(load_config(path), out)
    assert first["status"] == "materialized" and first["records"] == 3
    reader = DatasetReader(out)
    assert {row["data"]["name"] for row in reader.records()} == {"苹果", "香蕉", "樱桃"}
    first_lines = _lines(out)
    # Update one entity only: untouched record lines stay byte-for-byte identical.
    items[0]["price"] = 11
    _write(data_file, items)
    assert ApplicationService(path).run()["status"] == "succeeded"
    second = materialize_current_dataset(load_config(path), out)
    assert second["records"] == 3
    second_lines = _lines(out)
    second_bytes = (out / "output" / "records.jsonl").read_bytes()
    assert second_lines["香蕉"] == first_lines["香蕉"] and second_lines["樱桃"] == first_lines["樱桃"]
    assert second_lines["苹果"] != first_lines["苹果"]
    assert json.loads(second_lines["苹果"])["data"]["price"] == 11
    # Deleting the deliverable and rebuilding from persisted history reproduces the same bytes.
    import shutil
    shutil.rmtree(out)
    rebuilt = materialize_current_dataset(load_config(path), out)
    assert rebuilt["records"] == 3
    # Use the returned digest and the pre-delete bytes as the byte-level rebuild check.
    import hashlib
    assert (out / "output" / "records.jsonl").read_bytes() == second_bytes
    assert hashlib.sha256((out / "output" / "records.jsonl").read_bytes()).hexdigest() == rebuilt["records_sha256"]
    # An authoritative removal removes exactly one entity; a no-change replay keeps the current view.
    removed = [item for item in items if item["name"] != "香蕉"]
    _write(data_file, removed)
    assert ApplicationService(path).run()["status"] == "succeeded"
    after_remove = materialize_current_dataset(load_config(path), out)
    assert after_remove["records"] == 2 and after_remove["removed_entities"] == 1
    assert set(_lines(out)) == {"苹果", "樱桃"}
    before_replay = (out / "output" / "records.jsonl").read_bytes()
    assert ApplicationService(path).run()["status"] == "succeeded"
    after_replay = materialize_current_dataset(load_config(path), out)
    assert after_replay["records"] == 2
    assert (out / "output" / "records.jsonl").read_bytes() == before_replay
    assert after_replay["records_sha256"] == after_remove["records_sha256"]



def test_current_dataset_cli_returns_materialized_dataset(tmp_path, capsys):
    path, data_file = _dataset(tmp_path)
    _write(data_file, [
        {"name": "苹果", "price": 10, "in_stock": True, "region": "north"},
        {"name": "香蕉", "price": 22, "in_stock": True, "region": "south"},
    ])
    assert ApplicationService(path).run()["status"] == "succeeded"
    out = tmp_path / "cli-current"
    main(["current-dataset", "-c", str(path), "-o", str(out)])
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "materialized" and result["records"] == 2
    assert {row["data"]["name"] for row in DatasetReader(out).records()} == {"苹果", "香蕉"}


def test_current_dataset_requires_semantic_history(tmp_path):
    path = create_starter(tmp_path / "dataset")
    with pytest.raises(ValueError, match="状态库不存在"):
        materialize_current_dataset(load_config(path), tmp_path / "out")

def _history(tmp_path, count=1):
    path, _ = _dataset(tmp_path)
    config = load_config(path)
    workspace = config.workspace
    workspace.mkdir(exist_ok=True)
    conn = sqlite3.connect(workspace / "state.sqlite3")
    try:
        conn.execute("CREATE TABLE runs(run_id,project_name,status)")
        conn.execute("INSERT INTO runs VALUES('run','A','succeeded')")
        conn.execute("CREATE TABLE run_identities(run_id,task_key)")
        conn.execute("INSERT INTO run_identities VALUES('run',?)", ("id:" + config.section("project")["task_id"],))
        conn.execute("CREATE TABLE stage_checkpoints(run_id,stage,idempotency_key,payload_json)")
        conn.execute("INSERT INTO stage_checkpoints VALUES('run','setup','setup',?)",
                     (json.dumps({"comparison_scope": _comparison_scope(config)}),))
        conn.execute("CREATE TABLE semantic_changes(id INTEGER PRIMARY KEY,run_id,source_url,"
                     "record_type,identity,change_type,after_json,created_at)")
        raw = json.dumps({"name": "x" * 4096})
        conn.executemany("INSERT INTO semantic_changes VALUES(?, 'run', '', 'item', ?, 'added', ?, '')",
                         ((i, str(i), raw) for i in range(count)))
        conn.commit()
    finally:
        conn.close()
    return config


def test_history_special_path(tmp_path):
    config = _history(tmp_path)
    destination = config.workspace.rename(tmp_path / "历史 #1")
    config.workspace = destination
    assert materialize_current_dataset(config)["records"] == 1


def test_rebuild_is_window_bounded(tmp_path):
    config = _history(tmp_path, 4000)
    tracemalloc.start()
    try:
        report = materialize_current_dataset(config)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert report["records"] == 4000
    assert peak < 8 * 1024 * 1024
    with Path(report["records_path"]).open(encoding="utf8") as stream:
        assert [json.loads(line)["identity"] for line in stream] == [str(i) for i in range(4000)]


def test_rebuild_never_overwrites_source_or_unrelated_output(tmp_path):
    config = _history(tmp_path)
    for target in (config.workspace, config.workspace / "output", tmp_path / "other"):
        output = target / "output"
        output.mkdir(parents=True)
        old = output / "records.jsonl"
        old.write_bytes(b"unrelated")
        with pytest.raises(ValueError):
            materialize_current_dataset(config, target)
        assert old.read_bytes() == b"unrelated"


def test_rebuild_restores_pair_after_publish_failure_and_interrupted_swap(tmp_path, monkeypatch):
    config = _history(tmp_path)
    target = tmp_path / "copy"
    materialize_current_dataset(config, target)
    output = target / "output"
    old = {p.name: p.read_bytes() for p in output.iterdir()}
    original = Path.rename

    def interrupt(self, dest):
        if Path(dest) == output and self.name.startswith(".current-stage-"):
            raise OSError("injected")
        return original(self, dest)

    with monkeypatch.context() as scoped:
        scoped.setattr(Path, "rename", interrupt)
        with pytest.raises(OSError, match="injected"):
            materialize_current_dataset(config, target)
    assert {p.name: p.read_bytes() for p in output.iterdir()} == old
    output.rename(target / ".current-previous")
    with monkeypatch.context() as scoped:
        scoped.setattr(Path, "rename", interrupt)
        with pytest.raises(OSError, match="injected"):
            materialize_current_dataset(config, target)
    assert {p.name: p.read_bytes() for p in output.iterdir()} == old
    (output / "records.jsonl").write_bytes(b"changed")
    with pytest.raises(ValueError):
        materialize_current_dataset(config, target)
    assert (output / "records.jsonl").read_bytes() == b"changed"

def test_explicit_removal_tracking_does_not_require_delivery_of_notifications(tmp_path):
    path, data_file = _dataset(tmp_path)
    raw = yaml.safe_load(path.read_text(encoding="utf8"))
    raw["updates"]["notifications"] = {"enabled": False, "include_removed": True}
    path.write_text(yaml.safe_dump(raw), encoding="utf8")
    config = load_config(path)
    items = [{"name": name, "price": 1, "in_stock": True, "region": "north"} for name in ("A", "B")]
    for sample in (items, items[:1], items):
        _write(data_file, sample)
        assert ApplicationService(path).run()["status"] == "succeeded"
        result = materialize_current_dataset(config)
        assert result["records"] == len(sample)
        assert set(_lines(config.workspace / "current")) == {row["name"] for row in sample}

def test_rebuild_does_not_discard_late_edits(tmp_path, monkeypatch):
    from omnicrawler.services import current_dataset

    config = _history(tmp_path)
    target = tmp_path / "copy"
    materialize_current_dataset(config, target)
    write = current_dataset._write_snapshot

    def late(*args):
        result = write(*args)
        (target / "output" / "notes.txt").write_bytes(b"keep")
        return result

    monkeypatch.setattr(current_dataset, "_write_snapshot", late)
    with pytest.raises(ValueError):
        materialize_current_dataset(config, target)
    assert (target / "output" / "notes.txt").read_bytes() == b"keep"

def test_rebuild_rejects_foreign_history_and_empty_replacement(tmp_path):
    config = _history(tmp_path)
    other = _history(tmp_path / "second")
    out = tmp_path / "current"
    old = materialize_current_dataset(config, out)
    with pytest.raises(ValueError, match="归属"):
        materialize_current_dataset(other, out)
    db = sqlite3.connect(config.workspace / "state.sqlite3")
    try:
        db.execute("INSERT INTO runs VALUES('foreign','B','succeeded')")
        db.execute("INSERT INTO run_identities VALUES('foreign','id:other')")
        db.execute("INSERT INTO stage_checkpoints SELECT 'foreign',stage,idempotency_key,payload_json FROM stage_checkpoints")
        db.execute("INSERT INTO semantic_changes VALUES(1,'foreign','','item','0','removed',NULL,'')")
        db.commit()
        assert materialize_current_dataset(config, out)["records_sha256"] == old["records_sha256"]
        db.execute("DELETE FROM semantic_changes")
        db.commit()
        with pytest.raises(ValueError, match="成功历史"):
            materialize_current_dataset(config, out)
        assert json.loads(Path(old["summary_path"]).read_bytes())["records_sha256"] == old["records_sha256"]
    finally:
        db.close()
