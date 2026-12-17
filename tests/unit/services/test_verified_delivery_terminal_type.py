"""The terminal receipt must match the types in the committed local delivery."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from omnicrawler.services.verified_delivery import (
    VerifiedDeliveryUnavailableError,
    read_verified_delivery,
    verified_rolling_delivery,
)


def test_terminal_preview_refuses_typed_receipt_difference(tmp_path: Path) -> None:
    run_id = "d" * 32
    key = f"{run_id}:export:default"
    work = tmp_path / "work"
    output = work / "output"
    output.mkdir(parents=True)
    files = {role: str(output / name) for role, name in (
        ("csv", "records.csv"), ("jsonl", "records.jsonl"), ("summary", "summary.json"),
    )}
    commit = {
        "run_id": run_id, "records": 1, "files": files,
        "delivery": {"records_csv_readback": {"status": "matched", "records": 1}},
    }
    # Use owned bytes and an independently computed exact digest for each leaf.
    # As in the writer, the on-disk summary doesn't list itself.
    for name, data in {
        "records.csv": "record_id,amount\r\nr1,0017\r\n".encode("utf-8-sig"),
        "records.jsonl": (json.dumps({
            "record_id": "r1", "run_id": run_id, "data": {"amount": "0017"},
        }) + "\n").encode("utf-8"),
        "summary.json": json.dumps({
            **commit, "files": {role: path for role, path in files.items() if role != "summary"},
        }).encode("utf-8"),
    }.items():
        (output / name).write_bytes(data)
    before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in output.iterdir()}
    proof = {"fingerprint": "e" * 64, "output_receipts": {
        path.name: {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        for path, (data, _) in before.items()
    }}
    history = {"status": "succeeded", "run_id": run_id, "export": {**commit, "plugin_exporters": {}}}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE runs(run_id, status, finished_at, summary_json);
            CREATE TABLE export_commits(run_id, idempotency_key, status, exporter, result_json);
            CREATE TABLE stage_checkpoints(run_id, idempotency_key, stage, status, payload_json);
        """)
        db.execute("INSERT INTO runs VALUES (?, 'succeeded', 'owned-terminal', ?)", (run_id, json.dumps(history)))
        db.execute("INSERT INTO export_commits VALUES (?, ?, 'succeeded', 'default', ?)",
                   (run_id, key, json.dumps(commit, sort_keys=True)))
        db.execute("INSERT INTO stage_checkpoints VALUES (?, ?, 'export_input', 'succeeded', ?)",
                   (run_id, key, json.dumps(proof)))
        initial = read_verified_delivery(work, run_id, _snapshot=db)
        assert initial.placement == "published" and initial.records_total == 1
        assert initial.records[0]["data"] == {"amount": "0017"}
        assert verified_rolling_delivery(work, run_id, _snapshot=db)

        disputed = json.loads(json.dumps(history))
        disputed["export"]["delivery"]["records_csv_readback"]["records"] = 1.0
        assert disputed == history  # Ordinary Python equality loses the type distinction.
        db.execute("UPDATE runs SET summary_json=? WHERE run_id=?", (json.dumps(disputed), run_id))
        changes = db.total_changes
        with pytest.raises(VerifiedDeliveryUnavailableError, match="本次终态与默认导出的提交不是同一份"):
            read_verified_delivery(work, run_id, _snapshot=db)
        assert not verified_rolling_delivery(work, run_id, _snapshot=db)
        assert db.total_changes == changes
    assert set(output.iterdir()) == before.keys()
    assert all((path.read_bytes(), path.stat().st_mtime_ns) == signature for path, signature in before.items())
