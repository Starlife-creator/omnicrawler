"""The staged response writer reuses its owned projection without altering delivery."""
from __future__ import annotations

import codecs
import csv
import json
from pathlib import Path
from urllib.parse import urlsplit

from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest, ExtractedRecord
from omnicrawler.pipeline import exporters
from omnicrawler.state import StateStore


def test_response_projection_reuses_owned_rows_without_changing_csv(tmp_path: Path, monkeypatch) -> None:
    task = tmp_path / "task.json"
    task.write_text(json.dumps({
        "project": {"name": "owned-response-csv", "workspace": "work"},
        "source": {"kind": "file", "local_files": ["input.json"]},
        "extract": {"mode": "json", "item_path": "$[*]"},
        "ai": {"mode": "disabled"}, "updates": {"enabled": False},
        "egress": {"enabled": False},
        "outputs": {"csv": True, "jsonl": True, "xlsx": False},
    }), encoding="utf-8")
    (tmp_path / "input.json").write_text("[]", encoding="utf-8")
    config = load_config(task)
    start_url = "https://fixture.invalid/input"
    urls = (
        "https://sample-user:K60-USERINFO@fixture.invalid/z?api_key=K60-QUERY",
        "https://fixture.invalid/a",
    )
    types = ("=1+1", "text/x,owned")
    acquired = []
    projected_urls = []
    original_write = exporters._write_rows
    original_redact = exporters.redact_log_text
    observed_csv = []

    def observe_csv(handle, headers, rows):
        if Path(handle.name).name == "responses.csv":
            observed_csv.append(True)
            assert rows is acquired[0]
        return original_write(handle, headers, rows)

    def observe_redaction(value):
        if value in urls:
            projected_urls.append(value)
        return original_redact(value)

    monkeypatch.setattr(exporters, "_write_rows", observe_csv)
    monkeypatch.setattr(exporters, "redact_log_text", observe_redaction)
    with StateStore(config.workspace / "state.sqlite3") as state:
        run_id = state.start_run(config.project_name, str(task))
        state.save_records(run_id, CrawlRequest(start_url), [
            ExtractedRecord(start_url, "item", {"amount": "0017"}),
        ])
        with state.conn:
            for index, (url, content_type) in enumerate(zip(urls, types, strict=True), 1):
                state.conn.execute(
                    "INSERT INTO responses(run_id, request_fingerprint, url, final_url, status_code,"
                    " content_type, size_bytes, content_sha256, raw_path, changed, elapsed_seconds, fetched_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, 3, 'owned-hash', NULL, 1, 0.1, 'owned-stamp')",
                    (run_id, f"owned-{index}", start_url, url, 200 + index, content_type),
                )
        original_rows = state.rows

        def observe_query(sql, params=()):
            rows = original_rows(sql, params)
            if sql.startswith("SELECT final_url, status_code,"):
                acquired.append(rows)
            return rows

        monkeypatch.setattr(state, "rows", observe_query)
        delivery = exporters.export_all(config, state, run_id)
        assert state.conn.execute(
            "SELECT final_url FROM responses WHERE run_id=? ORDER BY id", (run_id,),
        ).fetchall()[0][0] == urls[0]

    assert len(acquired) == len(observed_csv) == 1 and projected_urls == list(urls)
    assert delivery["responses"] == delivery["delivery"]["pages_visited"] == 2
    assert delivery["records"] == 1 and {"quality_report_json", "error_center_json"} <= delivery["files"].keys()
    data = Path(delivery["files"]["responses_csv"]).read_bytes()
    assert data.startswith(codecs.BOM_UTF8) and data.count(b"\r\n") == 3
    assert b'"text/x,owned"' in data and b"K60-USERINFO" not in data and b"K60-QUERY" not in data
    rows = list(csv.DictReader(data.decode("utf-8-sig").splitlines()))
    assert [urlsplit(row["final_url"]).path for row in rows] == ["/z", "/a"]
    assert [row["status_code"] for row in rows] == ["201", "202"]
    assert [row["content_type"] for row in rows] == ["'=1+1", "text/x,owned"]
