import json
from pathlib import Path

import pytest

from omnicrawler.cli._main import main
from omnicrawler.state.state_store import StateStore


def test_preview_notifications_cli_reports_comparison(tmp_path: Path, capsys):
    path = tmp_path / "history.json"
    path.write_text(json.dumps({
        "previous_policy": {}, "proposed_policy": {"confirmations": 2},
        "history": [
            {"observed_at": "2026-12-06T00:00:00Z", "data": {"price": 1}},
            {"observed_at": "2026-12-06T00:01:00Z", "data": {"price": 2}},
        ],
    }), encoding="utf-8")
    main(["preview-notifications", str(path)])
    result = json.loads(capsys.readouterr().out)
    assert result["decisions"][1]["previous"]["status"] == "would_send"
    assert result["decisions"][1]["proposed"]["reason"] == "awaiting_confirmation"


def test_facets_cli_prints_object_not_repr(tmp_path: Path, capsys):
    workspace = tmp_path / "work"
    workspace.mkdir()
    config = tmp_path / "task.yaml"
    config.write_text("project: {name: fixture, workspace: work}\nsource: {kind: static_html, seeds: ['https://example.invalid/']}\n",
                      encoding="utf-8")
    with StateStore(workspace / "state.sqlite3") as state:
        run_id = state.start_run("fixture", str(config))
        with state.conn:
            state.conn.execute(
                "INSERT INTO records(record_id,source_url,record_type,created_at,data_json,"
                "evidence_json,run_id,request_fingerprint) VALUES(?,?,?,?,?,?,?,?)",
                ("local-1", "https://example.invalid/", "row", "2026-12-06", "{}", "{}", run_id, "fp"),
            )
        state.finish_run(run_id, "succeeded", {})
    main(["result-facets", "-c", str(config), "--run-id", run_id, "--status", "unassessed"])
    result = json.loads(capsys.readouterr().out)
    assert result["counts"] == {"valid": 0, "review": 0, "unassessed": 1}
    assert result["record_ids"] == ["local-1"]


def test_cli_named_delivery_preview_and_archive_share_exact_projection(tmp_path: Path, capsys):
    from zipfile import ZipFile

    workspace = tmp_path / "work"
    workspace.mkdir()
    config = tmp_path / "task.yaml"
    config.write_text("project: {name: fixture, workspace: work}\nsource: {kind: static_html, seeds: ['https://example.invalid/']}\n",
                      encoding="utf-8")
    with StateStore(workspace / "state.sqlite3") as state:
        run_id = state.start_run("fixture", str(config))
        with state.conn:
            state.conn.execute(
                "INSERT INTO records(record_id,source_url,record_type,created_at,data_json,"
                "evidence_json,run_id,request_fingerprint) VALUES(?,?,?,?,?,?,?,?)",
                ("local-1", "https://example.invalid/", "row", "2026-12-06",
                 '{"id":1,"value":null,"hidden":"fixture"}', "{}", run_id, "fp"),
            )
        state.finish_run(run_id, "succeeded", {})
    definition = tmp_path / "view.json"
    definition.write_text('{"version":1,"name":"sample","fields":["value","id"],"quality":["unassessed"]}',
                          encoding="utf-8")
    main(["delivery", "view-save", str(definition), "--view-dir", str(workspace / "delivery_views")])
    assert json.loads(capsys.readouterr().out)["name"] == "sample"
    args = ["-c", str(config), "--run-id", run_id, "--view", "sample"]
    main(["delivery", "view-preview", *args])
    preview = json.loads(capsys.readouterr().out)
    archive = tmp_path / "handoff.zip"
    main(["delivery", "create", *args, "-o", str(archive)])
    capsys.readouterr()
    with ZipFile(archive) as bundle:
        exported = [json.loads(line) for line in bundle.read("records.jsonl").splitlines()]
    assert preview["rows"] == exported == [{"value": None, "id": 1}]
    assert list(exported[0]) == ["value", "id"]


def test_delivery_batch_seal_required_for_view_and_fields_not_preview(tmp_path: Path, capsys):
    from omnicrawler.core.config import load_config
    from omnicrawler.core.models import CrawlRequest, FetchResult
    from omnicrawler.pipeline_ops.record_batch_delivery import (
        batch_input_manifest,
        checked_batch_export,
        seal_batch_delivery,
    )

    workspace = tmp_path / "work"
    workspace.mkdir()
    source = tmp_path / "parts.txt"
    source.write_text("local fixture", encoding="utf-8")
    config = tmp_path / "original.json"
    plain = tmp_path / "later.json"
    task = {"project": {"name": "fixture", "workspace": "work"},
            "source": {"kind": "file", "local_files": [source.name]}}
    plain.write_text(json.dumps(task), encoding="utf-8")
    config.write_text(json.dumps({**task, "extract": {"mode": "row-producer", "plugin_batch": {
        "version": 1, "producer": "row-producer", "dataset": "rows"}}}), encoding="utf-8")
    request = CrawlRequest(source.as_uri())
    fp = request.fingerprint
    with StateStore(workspace / "state.sqlite3") as state:
        for good in (True, False):
            run = state.start_run("fixture", str(config))
            state.save_checkpoint(run, "plugin_batch_inputs", "selection", batch_input_manifest([fp]))
            state.save_response(run, FetchResult(request, request.url, 200, {}, b"synthetic", 0), None)
            with state.conn:
                state.conn.execute(
                    "INSERT INTO records(record_id,source_url,record_type,created_at,data_json,"
                    "evidence_json,run_id,request_fingerprint) VALUES(?,?,?,?,?,?,?,?)",
                    (run, request.url, "row", "2026-12-06", json.dumps({"id": int(good), "note": "private"}),
                     "{}", run, fp),
                )
            state.save_checkpoint(run, "projected_records", "plugin-v1:" + fp,
                                  {"request_fingerprint": fp, "record_ids": [run]})
            if good:
                old = run
                seal_batch_delivery(load_config(config), state, run, "succeeded")
            else:
                pending = run
                state.save_checkpoint(run, "plugin_batch_delivery", "required", {}, status="pending")
            state.finish_run(run, "succeeded", {})
        with pytest.raises(ValueError, match="插件批次"):
            checked_batch_export(load_config(plain), state, pending)

    definition = tmp_path / "view.json"
    definition.write_text('{"version":1,"name":"tiny","fields":["id"]}', encoding="utf-8")
    main(["delivery", "view-save", str(definition), "--view-dir", str(workspace / "delivery_views")])
    capsys.readouterr()
    accepted, denied = tmp_path / "sealed.zip", tmp_path / "pending.zip"
    base = ["-c", str(plain), "--run-id"]
    main(["delivery", "create", *base, old, "--view", "tiny", "-o", str(accepted)])
    capsys.readouterr()
    original = accepted.read_bytes()
    main(["delivery", "view-preview", *base, pending, "--view", "tiny"])
    assert json.loads(capsys.readouterr().out)["rows"] == [{"id": 0}]
    for selector in (["--view", "tiny"], ["--field", "id"]):
        with pytest.raises(SystemExit) as error:
            main(["delivery", "create", *base, pending, *selector, "-o", str(denied)])
        captured = capsys.readouterr()
        assert error.value.code and "插件批次" in captured.err and "private" not in captured.err
        assert not denied.exists() and not list(tmp_path.glob(".delivery-*"))
        assert accepted.read_bytes() == original
    main(["delivery", "verify", str(accepted)])
    assert json.loads(capsys.readouterr().out)["ok"] is True
