"""A rejected single local JSON wrapper cannot replace the confirmed previous run."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from omnicrawler.cli._main import main


def _outputs(path: Path):
    return {
        p.name: (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_size, p.stat().st_mtime_ns)
        for p in path.iterdir() if p.is_file()
    }


def _last(workspace: Path):
    with closing(sqlite3.connect((workspace / "state.sqlite3").as_uri() + "?mode=ro", uri=True)) as conn:
        rid, status, raw = conn.execute("SELECT run_id,status,summary_json FROM runs ORDER BY rowid DESC LIMIT 1").fetchone()
        records = conn.execute("SELECT COUNT(*) FROM records WHERE run_id=?", (rid,)).fetchone()[0]
    return (rid, status, json.loads(raw), records)


@pytest.mark.parametrize("features", [[], [{"id": "must-not-be-delivered"}]])
def test_explicit_wrong_local_root_preserves_confirmed_csv_and_jsonl(tmp_path: Path, capsys, features):
    src, task = tmp_path / "contents.json", tmp_path / "config.json"
    work = tmp_path / "workspace"
    config = {
        "project": {"root": str(tmp_path), "workspace": str(work)},
        "source": {"kind": "file", "local_files": [src.name]},
        "plugins": {"paths": [], "enabled_market_plugins": []},
        "egress": {"enabled": False},
        "extract": {
            "mode": "json", "item_path": "$.features[*]", "enrich": False,
            "processor_options": {"collection_contract": {"object_array": True,
                "root_literal": {"key": "type", "value": "FeatureCollection"}}},
        },
        "updates": {"enabled": True, "revisit_completed": True, "identity_fields": ["id"]},
        "outputs": {"csv": True, "jsonl": True, "xlsx": False},
    }
    task.write_text(json.dumps(config), encoding="utf-8")
    src.write_text(json.dumps({"type": "FeatureCollection", "features": [{"id": "A"}, {"id": "B"}]}), encoding="utf-8")
    with pytest.raises(SystemExit) as accepted:
        main(["run", "-c", str(task), "--strict", "--json"])
    assert accepted.value.code == 0
    capsys.readouterr()
    run_a, st_a, _, rows_a = _last(work)
    assert (st_a, rows_a) == ("succeeded", 2)
    before = _outputs(work / "output")
    assert {"records.csv", "records.jsonl", "summary.json", "pipeline_summary.json"} <= before.keys()

    src.write_text(json.dumps({"type": "ErrorEnvelope", "features": features}), encoding="utf-8")
    with pytest.raises(SystemExit) as fail:
        main(["run", "-c", str(task), "--strict", "--json"])
    assert fail.value.code == 1
    reported = json.loads(capsys.readouterr().out)
    assert reported["error"]["reason"] == "collection_contract_mismatch"
    assert reported["error"]["is_retryable"] is False
    run_b, st_b, summary, rows_b = _last(work)
    assert run_b != run_a and (st_b, rows_b) == ("failed", 0)
    assert summary["export"]["delivery_outcome"] == {"status": "not_published", "reason": "collection_contract_mismatch"}
    assert _outputs(work / "output") == before

    for fmt in ("jsonl", "csv"):
        main(["delivery", "read-verified", "--workspace", str(work), "--run-id", run_a, "--format", fmt])
        previous = json.loads(capsys.readouterr().out)
        assert previous["run_id"] == run_a and previous["placement"] == "published" and previous["records_total"] == 2
        values = previous["records"]
        assert [row["data"]["id"] if fmt == "jsonl" else row["id"] for row in values] == ["A", "B"]
