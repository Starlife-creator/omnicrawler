"""Ordinary ordered SSE stop, explicit disposition, and one next delivery."""
from __future__ import annotations

import csv
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
from collections import deque
from contextlib import closing
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer
from tempfile import TemporaryDirectory
from typing import Any

_SOURCE = Path(__file__).resolve().parents[3] / "src"
_PYTHON = (sys.executable, "-I", "-B", "-X", "utf8")
_REFUSAL = "ordered SSE cooperative settlement unavailable"
_CHECKPOINTS = (
    "SELECT stage,idempotency_key,status,payload_json,updated_at FROM stage_checkpoints "
    "WHERE run_id=? ORDER BY stage,idempotency_key"
)
_CLI = """
import logging
import runpy
import sys
sys.path.insert(0, sys.argv.pop(1))
try:
    runpy.run_module("omnicrawler.cli", run_name="__main__")
finally:
    logging.shutdown()
"""


def _owned_env(root: Path) -> dict[str, str]:
    root.mkdir()
    # Win32 needs SystemRoot to start Python. Do not inherit proxy, token, profile, or Python settings.
    keep = {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE"}
    env = {key: value for key, value in os.environ.items() if key.upper() in keep}
    paths = (
        "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_DATA_HOME", "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME", "TMP", "TEMP", "TMPDIR", "OMNICRAWL_INSTALL_ROOT", "OMNICRAWL_PORTABLE_ROOT",
    )
    for name in paths:
        child = root / name
        child.mkdir()
        env[name] = str(child)
    # A named private data choice short-circuits probing the checkout's own data-mode file.
    install_root = Path(env["OMNICRAWL_INSTALL_ROOT"])
    (install_root / "data-mode.json").write_text('{"mode":"portable"}', encoding="utf-8")
    env["OMNICRAWL_SECRET_STORE_PATH"] = str(root / "unused-secret-store")
    env["OMNICRAWL_KEYRING_DISABLE"] = "1"  # The plain local feed requires no credentials.
    env["NO_PROXY"] = "127.0.0.1"
    return env


class _OwnedServer(ThreadingHTTPServer):
    def server_bind(self) -> None:
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address  # Do not reverse-resolve the loopback address.


def _settle(task: Path, run_id: str, root: Path) -> dict[str, Any]:
    proc = subprocess.run(
        [
            *_PYTHON, "-c", _CLI, str(_SOURCE), "--json", "recovery", "settle-ordered-stop",
            "-c", str(task), "--run-id", run_id,
        ],
        cwd=task.parent,
        env=_owned_env(root),
        capture_output=True,
        encoding="utf-8",
        timeout=20,
        check=False,
    )
    try:
        receipt = json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise AssertionError("cooperative_settlement_receipt: invalid CLI JSON") from None
    if proc.returncode:
        error = receipt.get("error") if isinstance(receipt, dict) else None
        if isinstance(error, dict) and error.get("message") == _REFUSAL:
            raise AssertionError(f"cooperative_settlement_receipt: {_REFUSAL}")
        raise AssertionError("cooperative_settlement_receipt: unexpected CLI failure")
    assert receipt == {
        "status": "not_published", "disposition": "retained_for_replay", "run_id": run_id, "cursor": 1,
    }, "cooperative_settlement_receipt: unexpected CLI disposition"
    return receipt


def _exercise(root: Path) -> None:
    sys.path.insert(0, str(_SOURCE))
    import omnicrawler
    from omnicrawler import Pipeline
    from omnicrawler.core.config import load_config
    from omnicrawler.services.application_service import ApplicationService

    assert omnicrawler.__file__ is not None
    assert Path(omnicrawler.__file__).resolve().is_relative_to(_SOURCE.resolve()), "candidate_source"
    task = root / "task.json"
    work = root / "work"
    output = work / "output"
    control = work / "run_control.json"
    database_uri = (work / "state.sqlite3").as_uri() + "?mode=ro"
    cursors: list[str | None] = []
    frames = deque((b"id: 1\ndata: sample-one\n\n", b"id: 2\ndata: sample-two\n\n", b"id: 2\ndata: sample-two\n\n"))

    def inspect(query: str, *values: Any) -> list[tuple[Any, ...]]:
        with closing(sqlite3.connect(database_uri, uri=True)) as db:
            return db.execute(query, values).fetchall()

    def snapshot() -> dict[str, tuple[str, int]]:
        return {
            file.relative_to(output).as_posix(): (sha256(file.read_bytes()).hexdigest(), file.stat().st_mtime_ns)
            for file in output.rglob("*") if file.is_file()
        }

    def delivered() -> dict[str, Any]:
        with (output / "records.csv").open(encoding="utf-8-sig", newline="") as opened:
            csv_row, = csv.DictReader(opened, strict=True)
        json_row, = (output / "records.jsonl").read_text(encoding="utf-8-sig").splitlines()
        record = json.loads(json_row)
        assert csv_row["data"] == record["data"]["data"], "CSV_JSONL_same_delivery"
        return record

    class Publisher(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/robots.txt":
                body, mime = b"User-agent: *\nAllow: /\n", "text/plain"
            elif self.path == "/feed" and frames:
                cursors.append(self.headers.get("Last-Event-ID"))
                body, mime = frames.popleft(), "text/event-stream"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format: str, *args: Any) -> None:
            pass

    with _OwnedServer(("127.0.0.1", 0), Publisher) as server:
        port = server.server_port
        task.write_text(json.dumps({
            "project": {"name": "sse-recovery-test", "task_id": "sse-recovery-test", "root": ".", "workspace": "work"},
            "source": {
                "kind": "sse", "seeds": [f"http://127.0.0.1:{port}/feed"], "max_messages": 3, "duration_seconds": 8,
                "sse_response_stream": {
                    "contract": "native-sse-plaintext-v1", "maximum_bytes": 8192,
                    "event_identity": {"contract": "ordered-decimal-v1", "partition": "test-feed", "epoch": "test-v1"},
                },
            },
            "http": {
                "engine": "urllib", "allow_private_network": True, "respect_robots": True, "verify_tls": True,
                "auto_browser_fallback": False, "delay_seconds": 0, "timeout_seconds": 4, "retries": 0,
            },
            "egress": {"allowed_domains": ["127.0.0.1"], "allowed_ports": [port]},
            "plugins": {"paths": [], "enabled_market_plugins": []},
            "extract": {"mode": "json", "item_path": "$"},
            "outputs": {"csv": True, "jsonl": True, "xlsx": False, "verify_jsonl": True, "verify_records_csv": True},
        }), encoding="utf-8")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            app = ApplicationService(task)
            config = load_config(task)
            assert config.workspace == work, "owned_workspace"
            first = app.run()
            assert first["status"] == "succeeded" and first["stream_budget"]["cursor"] == 1, "baseline_published"
            assert delivered()["data"]["data"] == "sample-one" and cursors == [None], "baseline_readback"
            prior = snapshot()
            assert {"records.csv", "records.jsonl", "summary.json", "pipeline_summary.json"} <= prior.keys()
            stop: dict[str, Any] = {}

            def request_stop(event: Any) -> None:
                if event.stage == "stream_export" and event.state == "running" and not stop:
                    stop.update(app.stop())

            with Pipeline(config) as pipeline:
                stopped = pipeline.run(on_progress=request_stop)
            stopped_id = stopped["run_id"]
            budget = stopped["stream_budget"]
            assert stop.get("stop_requested") is True and stopped["status"] == "cancelled", "user_stop"
            assert budget["cursor"] == 1 and budget["unpublished_candidate_events"] == 1
            assert budget["cooperative_prepublication_stop"] is True
            assert stopped["export"]["delivery_outcome"] == {"status": "not_published", "reason": "cancelled"}
            assert cursors == [None, "1"] and snapshot() == prior, "stop_retains_existing_delivery"
            assert not inspect("SELECT 1 FROM export_commits WHERE run_id=?", stopped_id), "no_export_attempt"
            assert not inspect("SELECT 1 FROM stage_checkpoints WHERE run_id=? AND stage='export_input'", stopped_id)
            (record_id, payload), = inspect("SELECT record_id,data_json FROM records WHERE run_id=?", stopped_id)
            assert json.loads(payload)["data"] == "sample-two", "stopped_observation_kept"
            control_before = control.read_bytes()
            lineage = app.record_occurrences(stopped_id, record_id)
            assert lineage["status"] == "verified" and len(lineage["observations"]) == 1
            original, = lineage["observations"]
            assert original["event_id"] == 2 and original["basis"] == "ordered_sse_v1"
            assert re.fullmatch(r"[0-9a-f]{64}", original["version_sha256"])
            assert re.fullmatch(r"[0-9a-f]{64}", original["field_sha256"]["data"])
            checkpoints = inspect(_CHECKPOINTS, stopped_id)
            audit = inspect("SELECT COUNT(*) FROM audit_events")

            receipt = _settle(task, stopped_id, root / "first-cli")
            settled = inspect(_CHECKPOINTS, stopped_id)
            assert set(checkpoints) <= set(settled)
            extra, = set(settled) - set(checkpoints)
            assert extra[:3] == ("ordered_sse_v1", "stop_disposition", "succeeded")
            assert _settle(task, stopped_id, root / "second-cli") == receipt
            assert inspect(_CHECKPOINTS, stopped_id) == settled and inspect("SELECT COUNT(*) FROM audit_events") == audit
            assert snapshot() == prior and control.read_bytes() == control_before and cursors == [None, "1"]
            after = app.record_occurrences(stopped_id, record_id)
            assert "sample-two" not in json.dumps(after)
            assert after == {
                **lineage,
                "observations": [{
                    **original, "delivery_disposition": "not_published", "observation_disposition": "retained_for_replay",
                }],
            }, "verified_lineage_retains_unpublished_observation"

            renewed = app.run()
            latest = delivered()
            assert renewed["status"] == "succeeded" and renewed["stream_budget"]["cursor"] == 2, "replayed_publish"
            assert cursors == [None, "1", "1"] and not frames, "replay_from_last_delivered_cursor"
            assert latest["run_id"] == renewed["run_id"] and latest["record_id"] != record_id
            assert latest["data"]["data"] == "sample-two"
            replayed, = app.record_occurrences(renewed["run_id"], latest["record_id"])["observations"]
            assert replayed["event_id"] == original["event_id"] and replayed["version_sha256"] == original["version_sha256"]
            assert renewed["export"]["delivery"]["cumulative_records"] == 2
            assert inspect("SELECT COUNT(*) FROM records") == [(3,)]
            assert inspect("SELECT COUNT(*) FROM export_commits WHERE status='succeeded'") == [(2,)]
            assert inspect("SELECT status FROM runs WHERE run_id=?", stopped_id) == [("cancelled",)]
        finally:
            server.shutdown()
            thread.join(5)
            assert not thread.is_alive(), "owned_publisher_stopped"


def test_ordered_sse_settlement_replays_from_last_delivery(tmp_path: Path) -> None:
    with TemporaryDirectory(prefix="sse-recovery-", dir=tmp_path) as private:
        root = Path(private).resolve()
        result = subprocess.run(
            [*_PYTHON, str(Path(__file__).resolve()), str(root)],
            cwd=root,
            env=_owned_env(root / "profile"),
            capture_output=True,
            encoding="utf-8",
            timeout=70,
            check=False,
        )
        summary = result.stderr.splitlines()[-1:] if result.stderr else []
        assert result.returncode == 0, summary


if __name__ == "__main__":
    # The sibling CLI subprocesses have already exited/closed their own handlers when this returns.
    _exercise(Path(sys.argv[1]))
