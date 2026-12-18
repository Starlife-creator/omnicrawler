"""A publisher explicitly promises one contiguous, immutable sequence per partition."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.occurrence_lineage import read_record_occurrences


@pytest.fixture
def feed(tmp_path):
    packets: list[bytes] = []
    cursors = []

    class Endpoint(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/robots.txt":
                body = b"User-agent: *\nAllow: /\n"
                content = "text/plain"
            else:
                assert self.path == "/feed"
                cursors.append(self.headers.get("Last-Event-ID"))
                body = packets.pop(0)
                content = "text/event-stream"
            self.send_response(200)
            self.send_header("Content-Type", content)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server:
        config: dict[str, dict] = {
            "project": {"name": "feed", "root": ".", "task_id": "notices", "workspace": "work"},
            "source": {"kind": "sse", "seeds": [f"http://127.0.0.1:{server.server_port}/feed"],
                       "sse_response_stream": {"contract": "native-sse-plaintext-v1", "maximum_bytes": 8192},
                       "max_messages": 3, "duration_seconds": 4},
            "http": {"allow_private_network": True, "respect_robots": True, "auto_browser_fallback": False,
                     "delay_seconds": 0, "timeout_seconds": 3, "retries": 0},
            "egress": {"allowed_domains": ["127.0.0.1"], "allowed_ports": [server.server_port]},
            "plugins": {"paths": [], "enabled_market_plugins": []},
            "extract": {"mode": "json", "item_path": "$"},
            "outputs": {"csv": True, "jsonl": True, "xlsx": False, "verify_jsonl": True, "verify_records_csv": True},
        }
        config["source"]["sse_response_stream"]["event_identity"] = {
            "contract": "ordered-decimal-v1", "partition": "notices", "epoch": "grant-1",
        }
        path = tmp_path / "task.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield path, packets, cursors
        finally:
            server.shutdown()
            thread.join(5)


def frame(n, data="same"):
    return f"id: {n}\ndata: {data}\n\n".encode()


def outputs(path):
    root = path.parent / "work/output"
    return [(p.read_bytes(), p.stat().st_mtime_ns) for p in
            (root / "records.jsonl", root / "records.csv", root / "summary.json")]


def test_occurrences_and_replay_across_runs(feed):
    path, packets, cursors = feed
    packets.extend([frame(1) + frame(2) + frame(1), frame(1) + frame(2), frame(2) + frame(3, "new")])
    first = ApplicationService(path).run()
    before = outputs(path)
    rows = [json.loads(line) for line in before[0][0].decode("utf-8-sig").splitlines()]
    assert len(rows) == 2 and rows[0]["record_id"] != rows[1]["record_id"]
    assert rows[0]["data"] == rows[1]["data"]
    for number, row in enumerate(rows, 1):
        trace = read_record_occurrences(path.parent / "work", first["run_id"], row["record_id"])
        assert trace["status"] == "verified"
        assert trace["observations"][0]["event_id"] == number
    assert first["stream_budget"]["replayed_events"] == 1
    repeat = ApplicationService(path).run()
    assert repeat["export"]["delivery_outcome"]["status"] == "not_published"
    assert outputs(path) == before
    last = ApplicationService(path).run()
    assert last["stream_budget"]["cursor"] == 3
    assert cursors == [None, "2", "2"]
    assert len(outputs(path)[0][0].splitlines()) == 1
    with closing(sqlite3.connect(path.parent / "work/state.sqlite3")) as db:
        assert db.execute("select count(*) from records").fetchone() == (3,)
        assert db.execute("select count(*) from export_commits where status='succeeded'").fetchone() == (2,)


@pytest.mark.parametrize("bad", [frame(1, "changed"), frame(4), b"data: no-id\n\n", frame("02"),
                                  b"id: 2\nid: 3\ndata: duplicate\n\n", frame(1, " same")])
def test_bad_batch_cannot_advance_or_replace(feed, bad):
    path, packets, cursors = feed
    packets.extend([frame(1), frame(2) + bad, frame(2)])
    ApplicationService(path).run()
    before = outputs(path)
    with pytest.raises(ValueError):
        ApplicationService(path).run()
    assert outputs(path) == before
    assert ApplicationService(path).run()["stream_budget"]["cursor"] == 2
    assert cursors == [None, "1", "1"]


@pytest.mark.parametrize("cut", ["start", "before", "after", "after_export"])
def test_real_process_exit_at_cursor_commit(feed, cut):
    path, packets, cursors = feed
    packets.extend([frame(1), frame(2)])
    ApplicationService(path).run()
    old = outputs(path)
    child = """
import os, sys
from omnicrawler.state import StateStore
from omnicrawler.pipeline.ordered_sse import OrderedSse
from omnicrawler.pipeline._exports import _PipelineExports
from omnicrawler.services.application_service import ApplicationService
save = StateStore.save_checkpoint
commit = OrderedSse.commit
def save_and_interrupt(self, run, stage, key, *args, **kwargs):
    if stage == 'ordered_sse_v1' and key == 'subscription' and sys.argv[2] == 'start':
        os._exit(70)
    result = save(self, run, stage, key, *args, **kwargs)
    if stage == 'ordered_sse_v1' and key == 'cursor' and sys.argv[2] == 'before':
        os._exit(71)
    return result
def interrupt_after(self, *args):
    commit(self, *args)
    os._exit(72)
export = _PipelineExports._run_exports
def halt_export(self, *args, **kwargs):
    export(self, *args, **kwargs)
    os._exit(73)
StateStore.save_checkpoint = save_and_interrupt
if sys.argv[2] == "after_export":
    _PipelineExports._run_exports = halt_export
else:
    OrderedSse.commit = interrupt_after
ApplicationService(sys.argv[1]).run()
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", child, str(path), cut], cwd=path.parent, timeout=20,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[3] / "src")},
    )
    if cut == "start":
        assert result.returncode == 70 and cursors == [None] and outputs(path) == old
        assert ApplicationService(path).run()["stream_budget"]["cursor"] == 2
        return
    if cut == "after_export":
        assert result.returncode == 73
        second = outputs(path)
        assert second != old
        packets.append(frame(2))
        assert ApplicationService(path).run()["stream_budget"]["replayed_events"] == 1
        assert cursors == [None, "1", "2"] and outputs(path) == second
        return
    assert result.returncode == (71 if cut == "before" else 72)
    assert outputs(path) == old and cursors == [None, "1"]
    with closing(sqlite3.connect(path.parent / "work/state.sqlite3")) as db:
        run = db.execute("SELECT run_id FROM runs ORDER BY rowid DESC LIMIT 1").fetchone()[0]
        assert db.execute("SELECT count(*) FROM records WHERE run_id=?", (run,)).fetchone()[0] == int(cut == "after")
        assert db.execute("SELECT count(*) FROM stage_checkpoints WHERE run_id=? AND stage='ordered_sse_v1' "
                          "AND idempotency_key='cursor'", (run,)).fetchone()[0] == int(cut == "after")
    if cut == "after":
        with pytest.raises(ValueError, match=run):
            ApplicationService(path).run()
        assert len(cursors) == 2 and outputs(path) == old
        ApplicationService(path).export(run_id=run)
        with pytest.raises(ValueError, match="重复"):
            ApplicationService(path).export(run_id=run)
        assert len(outputs(path)[0][0].splitlines()) == 1
        packets.append(frame(3))
    else:
        packets.append(frame(2))
    ApplicationService(path).run()
    assert cursors[-1] == ("1" if cut == "before" else "2")


@pytest.mark.parametrize("reason", ["partition", "epoch", "task", "record", "csv", "queue", "disabled"])
def test_refuse_changed_scope_and_lost_custody(feed, reason):
    path, packets, cursors = feed
    packets.append(frame(1))
    ApplicationService(path).run()
    if reason in {"partition", "epoch", "task", "disabled"}:
        config = json.loads(path.read_text(encoding="utf-8"))
        if reason == "task":
            config["project"]["task_id"] = "another"
        elif reason == "disabled":
            del config["source"]["sse_response_stream"]["event_identity"]
        else:
            config["source"]["sse_response_stream"]["event_identity"][reason] = "another"
        path.write_text(json.dumps(config), encoding="utf-8")
    elif reason == "csv":
        (path.parent / "work/output/records.csv").write_bytes(b"changed")
    else:
        with closing(sqlite3.connect(path.parent / "work/state.sqlite3")) as db:
            if reason == "queue":
                db.execute("CREATE TABLE old_queue(x)")
                db.execute("ALTER TABLE frontier RENAME TO new_queue")
                db.execute("ALTER TABLE old_queue RENAME TO frontier")
                db.execute("INSERT INTO frontier VALUES (1)")
            else:
                db.execute("UPDATE records SET data_json='{}'")
            db.commit()
    old = outputs(path)
    if reason == "disabled":
        with pytest.raises(ValueError, match="受信 SSE"):
            ApplicationService(path).export()
    with pytest.raises(ValueError):
        ApplicationService(path).run()
    assert cursors == [None] and outputs(path) == old


def test_cancelled_receipt_is_not_an_interrupted_export(feed, monkeypatch):
    from omnicrawler.pipeline.ordered_sse import OrderedSse

    path, packets, cursors = feed
    packets.extend([frame(1), frame(2)])
    ApplicationService(path).run()
    old = outputs(path)
    commit = OrderedSse.commit

    def stop(self, *args):
        count = commit(self, *args)
        ApplicationService(path).stop()
        return count

    monkeypatch.setattr(OrderedSse, "commit", stop)
    result = ApplicationService(path).run()
    assert result["status"] == "cancelled"
    with pytest.raises(ValueError, match="取消"):
        ApplicationService(path).export(run_id=result["run_id"])
    assert outputs(path) == old and cursors == [None, "1"]


def test_unowned_old_wal_database_is_not_upgraded(feed):
    path, _, cursors = feed
    database = path.parent / "work/state.sqlite3"
    database.parent.mkdir(exist_ok=True)
    with closing(sqlite3.connect(database)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE frontier (url TEXT)")
        db.execute("INSERT INTO frontier VALUES ('unclaimed')")
        db.commit()
        wal = database.with_name("state.sqlite3-wal")
        image = (database.read_bytes(), wal.read_bytes())
        with pytest.raises(ValueError, match="历史队列"):
            ApplicationService(path).run()
        assert (database.read_bytes(), wal.read_bytes()) == image
        assert db.execute("SELECT url FROM frontier").fetchall() == [("unclaimed",)]
        assert not cursors


def test_missing_subscription_invalidates_readback(feed):
    path, packets, _ = feed
    packets.append(frame(1))
    run = ApplicationService(path).run()["run_id"]
    workspace = path.parent / "work"
    with closing(sqlite3.connect(workspace / "state.sqlite3")) as db:
        record = db.execute("SELECT record_id FROM records").fetchone()[0]
        db.execute("DELETE FROM stage_checkpoints WHERE idempotency_key='subscription'")
        db.commit()
    assert read_record_occurrences(workspace, run, record)["status"] == "unverified"


def test_structured_event_identity_is_distinct_from_business_version(feed):
    path, packets, _ = feed
    packets.append(frame(1, '{"project":"p","lot":7,"version":"v1","previous":"v0"}')
                   + frame(2, '{"project":"p","lot":7,"version":"v2","previous":"v1"}')
                   + frame(3, '{"lot":7,"lot":3}'))
    service = ApplicationService(path)
    run = service.run()["run_id"]
    rows = [json.loads(line) for line in outputs(path)[0][0].decode("utf-8-sig").splitlines()]
    roles = {name: "data." + name for name in ("project", "lot", "version", "previous")}
    first, second = [service.record_occurrences(run, row["record_id"], business_fields=roles)
                     for row in rows[:2]]
    assert first["business"]["lot"] == second["business"]["lot"]
    assert first["business"]["version"]["sha256"] == second["business"]["previous"]["sha256"]
    assert service.record_occurrences(run, rows[2]["record_id"], business_fields={"lot": "data.lot"})[
        "status"
    ] == "unverified"


def test_untrusted_ids_preserve_arrivals_without_claiming_continuity(feed):
    path, packets, cursors = feed
    config = json.loads(path.read_text(encoding="utf-8"))
    del config["source"]["sse_response_stream"]["event_identity"]
    path.write_text(json.dumps(config), encoding="utf-8")
    packets.extend([frame(1) * 2, frame(1) * 2])
    for _ in range(2):
        assert ApplicationService(path).run()["stream_budget"]["continuity"] == "unverified"
        assert len(outputs(path)[0][0].splitlines()) == 2
    assert cursors == [None, None]


def test_old_replay_checks_the_original_batch_and_fields(feed):
    path, packets, cursors = feed
    packets.extend([frame(1), frame(2), frame(1)])
    first = ApplicationService(path).run()["run_id"]
    ApplicationService(path).run()
    original = outputs(path)
    with closing(sqlite3.connect(path.parent / "work/state.sqlite3")) as db:
        db.execute("UPDATE stage_checkpoints SET payload_json=json_set(payload_json, '$.records[0].fields.data','x') "
                   "WHERE run_id=? AND stage='ordered_sse_v1' AND idempotency_key='event:1'", (first,))
        db.commit()
    with pytest.raises(ValueError, match="字段"):
        ApplicationService(path).run()
    assert outputs(path) == original and cursors == [None, "1", "2"]


@pytest.mark.parametrize("change", ["http", "blank", "extra", "backend", "verify", "non_integer"])
def test_invalid_publisher_contract_stops_before_creation(feed, change):
    from omnicrawler.core.config import load_config
    from omnicrawler.core.errors import ConfigParseError

    path, _, cursors = feed
    config = json.loads(path.read_text(encoding="utf-8"))
    identity = config["source"]["sse_response_stream"]["event_identity"]
    if change == "http":
        config["source"]["seeds"] = ["http://publisher.invalid/feed"]
    elif change == "blank":
        identity["epoch"] = ""
    elif change == "extra":
        identity["cursor"] = "123"
    elif change == "backend":
        config["storage"] = {"records": {"backends": [{"backend": "postgresql"}]}}
    elif change == "verify":
        config["outputs"]["verify_records_csv"] = False
    else:
        identity["partition"] = True
    path.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(ConfigParseError):
        load_config(path)
    assert not cursors and not (path.parent / "work/state.sqlite3").exists()
