"""The verified built-in cache binds actual output roles, not just their byte multiset."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.pipeline import Pipeline, _exports, exporters


def test_required_record_readback_cache_rejects_swapped_roles_with_same_receipts(tmp_path, monkeypatch):
    path = tmp_path / "task.json"
    path.write_text(json.dumps({
        "project": {"name": "role-cache", "workspace": "work", "task_id": "role-cache"},
        "source": {"kind": "file", "local_files": ["input.json"]},
        "extract": {"mode": "json", "item_path": "$[*]"},
        "outputs": {"jsonl": True, "csv": True, "xlsx": False,
                    "verify_jsonl": True, "verify_records_csv": True},
        "plugins": {"paths": [], "enabled_market_plugins": []},
    }), encoding="utf-8")
    (tmp_path / "input.json").write_text("[]", encoding="utf-8")
    invoked = []
    export = _exports._observed_export

    def observed(config, state, run_id, **kwargs):
        invoked.append(run_id)
        return export(config, state, run_id, **kwargs)

    def no_hardlink(source, destination):
        assert source.is_relative_to(tmp_path) and destination.is_relative_to(tmp_path)
        raise OSError("owned fixture requires the normal rollback copy")

    monkeypatch.setattr(exporters.os, "link", no_hardlink)
    monkeypatch.setattr(_exports, "_observed_export", observed)
    with Pipeline(load_config(path)) as host:
        run = host.state.start_run("role-cache", str(path), task_id="role-cache")
        key = f"{run}:export:default"
        first = host._run_exports(run)
        role_paths = {kind: first["files"][kind] for kind in ("csv", "jsonl")}
        old_bytes = {kind: Path(name).read_bytes() for kind, name in role_paths.items()}
        old_proof = host.state.checkpoint(run, "export_input", key)
        assert first["records"] == 0
        assert first["delivery"]["jsonl_readback"] == {"status": "matched", "records": 0}
        assert first["delivery"]["records_csv_readback"] == {"status": "matched", "records": 0}
        assert host._run_exports(run) == first and invoked == [run]

        # The existing output files and receipts still match byte for byte.
        # Only their labels in this owned work copy's cached result are inconsistent.
        mismatched = {**first, "files": {**first["files"],
                                         "csv": role_paths["jsonl"], "jsonl": role_paths["csv"]}}
        with host.state.conn:
            host.state.conn.execute("UPDATE export_commits SET result_json=? WHERE idempotency_key=?",
                                    (json.dumps(mismatched), key))
        assert host.state.checkpoint(run, "export_input", key) == old_proof
        assert {kind: Path(name).read_bytes() for kind, name in role_paths.items()} == old_bytes

        refreshed = host._run_exports(run)  # Explicit ordinary writer, never the history/reader.
        assert invoked == [run, run]
        assert {kind: refreshed["files"][kind] for kind in role_paths} == role_paths
        assert refreshed["delivery"]["jsonl_readback"] == {"status": "matched", "records": 0}
        assert refreshed["delivery"]["records_csv_readback"] == {"status": "matched", "records": 0}
        assert {kind: Path(name).read_bytes() for kind, name in role_paths.items()} == old_bytes
        assert host._run_exports(run) == refreshed and invoked == [run, run]


def test_checked_warm_readback_refetch_preserves_receipt_value_types():
    initial = {"status": "succeeded", "result": {"records": 0, "delivery": {
        "jsonl_readback": {"status": "matched", "records": 0},
    }}}
    checked = {"status": "succeeded", "payload": {"output_receipts": {"records.jsonl": {"size": 0}}}}

    def copy(value):
        return json.loads(json.dumps(value))

    exact_result = _exports._checked_warm_readback_result
    assert exact_result(initial, copy(initial), checked, copy(checked)) is initial["result"]

    for substituted in (False, 0.0):
        wrong = copy(initial)
        wrong["result"]["delivery"]["jsonl_readback"]["records"] = substituted
        assert wrong == initial  # A typed change that plain container comparison misses.
        with pytest.raises(RuntimeError, match="默认导出回执已变化"):
            exact_result(initial, wrong, checked, copy(checked))

        wrong_proof = copy(checked)
        wrong_proof["payload"]["output_receipts"]["records.jsonl"]["size"] = substituted
        assert wrong_proof == checked
        with pytest.raises(RuntimeError, match="默认导出回执已变化"):
            exact_result(initial, copy(initial), checked, wrong_proof)

    malformed = copy(checked)
    malformed["payload"]["output_receipts"]["records.jsonl"]["size"] = float("nan")
    with pytest.raises(RuntimeError, match="默认导出回执已变化"):
        exact_result(initial, copy(initial), checked, malformed)
