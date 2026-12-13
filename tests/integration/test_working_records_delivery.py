from __future__ import annotations

import json
from pathlib import Path

from omnicrawler.cli import main
from omnicrawler.core.config import load_config
from omnicrawler.pipeline import Pipeline
from omnicrawler.services.result_working_changes import WorkingChanges, read_working_changes


def test_working_records_visible_during_cancelled_run_without_replacing_delivery(tmp_path: Path, capsys) -> None:
    task = tmp_path / "task.yaml"
    workspace = tmp_path / "work"
    db = workspace / "state.sqlite3"
    for name, row in (("first.json", 1), ("second.json", 2), ("third.json", 3)):
        (tmp_path / name).write_text(json.dumps([{"id": row}]), encoding="utf-8")
    raw = {
        "project": {"name": "demo", "root": ".", "workspace": "work"},
        "source": {"kind": "file", "local_files": ["first.json"]},
        "crawl": {"max_pages": 10, "concurrency": 1},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": {"id": {"path": "id"}}},
        "outputs": {"jsonl": True, "csv": True, "xlsx": False},
        "storage": {"working_records_enabled": True},
    }
    task.write_text(json.dumps(raw), encoding="utf-8")
    with Pipeline(load_config(task)) as pipeline:
        first = pipeline.run()
    assert first["status"] == "succeeded" and first["records"] == 1
    outputs = tuple(workspace / "output" / name for name in ("records.jsonl", "records.csv"))
    untouched = tuple(p.read_bytes() for p in outputs)
    first_stream = read_working_changes(db, first["run_id"])

    raw["source"]["local_files"] = ["second.json", "third.json"]
    task.write_text(json.dumps(raw), encoding="utf-8")
    seen: list[WorkingChanges] = []
    with Pipeline(load_config(task)) as pipeline:
        def stop_after_one(event: str, info: dict) -> None:
            if event == "crawl_progress" and info["processed"] == 1:
                row = pipeline.state.latest_run()
                assert row is not None and row["run_id"] != first["run_id"]
                working = read_working_changes(db, row["run_id"])
                assert working.run_status == "running"
                assert len(working.changes) == 1 and working.changes[0].action == "upsert"
                assert tuple(p.read_bytes() for p in outputs) == untouched
                seen.append(working)
                pipeline.run_control.request_stop()

        cancelled = pipeline.run(callback=stop_after_one)
    assert seen and cancelled["status"] == "cancelled"
    final = read_working_changes(db, cancelled["run_id"], cursor=seen[-1].cursor)
    assert final.run_status == "cancelled" and not final.changes
    assert tuple(p.read_bytes() for p in outputs) == untouched
    assert read_working_changes(db, first["run_id"]) == first_stream

    stream = seen[-1].cursor
    main(["status", "-c", str(task), "--working-run", cancelled["run_id"],
          "--working-cursor", f"{stream.stream_id}:{stream.sequence}", "--working-limit", "1"])
    result = json.loads(capsys.readouterr().out)
    assert result["kind"] == "working_record_changes" and result["delivery"] is False
    assert result["run_status"] == "cancelled" and result["changes"] == []
