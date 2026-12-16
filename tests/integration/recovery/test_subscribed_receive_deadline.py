"""Active cap in the receive phase only, after one explicitly configured send."""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing
from pathlib import Path

import pytest


@pytest.mark.parametrize("stall", ["late-frame", "expired-before-send"])
def test_subscribed_cli_bounds_receive_without_replaying_subscription(tmp_path, stall):
    serve = pytest.importorskip("websockets.sync.server").serve
    closed_connection = pytest.importorskip("websockets.exceptions").ConnectionClosed
    subscriptions = []
    upgrades = []
    timings = {}
    held = {index: threading.Event() for index in (1, 2, 3)}
    config_message = {"topic": "owned-stream", "op": "listen"}
    early = json.dumps({"item": "early"})
    late = json.dumps({"item": "late"})
    quiet = logging.Logger("owned-subscribed-read", level=logging.CRITICAL + 1)

    def upgrade(conn, _request):
        index = len(upgrades) + 1
        upgrades.append(time.monotonic())
        if index != 1 and stall == "expired-before-send":
            # Opening remains intentionally unchanged for subscribing callers.
            time.sleep(2.35)
        return None

    def server_handler(conn):
        index = len(upgrades)
        start = time.monotonic()
        entry = {"handshake_elapsed": start - upgrades[index - 1], "subscription_received": False,
                 "late_frame_offered": False, "closed": False}
        timings[index] = entry
        try:
            subscription = conn.recv(timeout=5)
            subscriptions.append((index, subscription))
            entry["subscription_received"] = True
            if index != 1 and stall == "late-frame":
                try:
                    unexpected = conn.recv(timeout=3.35)
                    raise AssertionError(f"unexpected second subscription: {unexpected!r}")
                except TimeoutError:
                    pass
            conn.send(early if index == 1 else late)
            entry["late_frame_offered"] = index != 1
            unexpected = conn.recv(timeout=3)
            raise AssertionError(f"unexpected second subscription: {unexpected!r}")
        except closed_connection:
            entry["closed"] = True
        finally:
            entry["after_open"] = time.monotonic() - start
            held[index].set()

    source = Path(__file__).resolve().parents[3] / "src"
    task = tmp_path / "task.json"
    work = tmp_path / "work"

    def cli(*command):
        start = time.monotonic()
        result = subprocess.run(
            [sys.executable, "-m", "omnicrawler.cli", "--json", *command, "-c", str(task)],
            env={**os.environ, "PYTHONPATH": str(source), "PYTHONIOENCODING": "utf-8",
                 "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"},
            cwd=tmp_path, capture_output=True, encoding="utf-8", timeout=25,
        )
        return result, time.monotonic() - start

    with serve(server_handler, "127.0.0.1", 0, process_request=upgrade, ping_interval=None,
               logger=quiet, open_timeout=5, close_timeout=.5) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.socket.getsockname()[1]
            config = {
                "project": {"name": "subscribed", "task_id": "bounded", "workspace": "work"},
                "source": {"kind": "websocket", "seeds": [f"ws://127.0.0.1:{port}/feed"], "max_messages": 3,
                           "subscribe": config_message, "duration_seconds": 9, "open_timeout_seconds": 5},
                "http": {"allow_private_network": True, "verify_tls": True},
                "egress": {"allowed_domains": ["127.0.0.1"], "allowed_ports": [port], "maximum_requests": 4,
                           "maximum_runtime_seconds": 2, "maximum_bytes": 1024},
                "crawl": {"concurrency": 1, "max_pages": 2},
                "extract": {"mode": "json", "item_path": "$"},
                "outputs": {"csv": True, "jsonl": True, "xlsx": False},
            }
            task.write_text(json.dumps(config), encoding="utf-8")
            first, _ = cli("run", "--max-pages", "1")
            assert first.returncode == 0, (first.stdout, first.stderr)
            assert held[1].wait(2)
            output = work / "output"
            assert json.loads((output / "records.jsonl").read_bytes())["data"] == {"item": "early"}
            original = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in output.iterdir() if p.is_file()}

            timed, wall = cli("resume", "--max-pages", "1")
            assert held[2].wait(2)
            print(json.dumps({"stall": stall, "timed_wall": wall, "peer": timings[2]}))
            assert timed.returncode == 1, (timed.stdout, timed.stderr)
            expected_sends = [(1, json.dumps(config_message))]
            assert len(upgrades) == 2 and timings[2]["closed"]
            if stall == "late-frame":
                expected_sends.append((2, json.dumps(config_message)))
                assert timings[2]["after_open"] < 2.25 and not timings[2]["late_frame_offered"]
            else:
                assert timings[2]["handshake_elapsed"] >= 2.3 and timings[2]["after_open"] < .8
                assert not timings[2]["subscription_received"] and not timings[2]["late_frame_offered"]
            assert subscriptions == expected_sends
            assert all((p.read_bytes(), p.stat().st_mtime_ns) == item for p, item in original.items())
            with closing(sqlite3.connect((work / "state.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
                timed_run, status = db.execute("SELECT run_id,status FROM runs ORDER BY started_at DESC LIMIT 1").fetchone()
                assert status == "failed"
                assert db.execute("SELECT count(*) FROM records WHERE run_id=?", (timed_run,)).fetchone() == (0,)
                assert db.execute("SELECT count(*) FROM stage_checkpoints WHERE stage='stream_event' AND run_id=?",
                                  (timed_run,)).fetchone() == (0,)
                assert db.execute("SELECT count(*) FROM export_commits WHERE run_id=?", (timed_run,)).fetchone() == (0,)
                receipt = json.loads(db.execute(
                    "SELECT payload_json FROM stage_checkpoints WHERE stage='egress_budget' "
                    "AND idempotency_key='task' AND run_id=?", (timed_run,),
                ).fetchone()[0])
                assert receipt["requests"] == 2 and receipt["bytes"] == len(early.encode())
            blocked, _ = cli("resume", "--max-pages", "1")
            assert blocked.returncode == 1
            assert subscriptions == expected_sends and len(upgrades) == 2
            assert all((p.read_bytes(), p.stat().st_mtime_ns) == item for p, item in original.items())

            # Explicit fresh fixture, not automatic replay of the failed
            # subscribed attempt. Exercise explicit zero and absent setting.
            config["project"].update(workspace="fresh", task_id="no-cap")
            if stall == "late-frame":
                config["egress"]["maximum_runtime_seconds"] = 0
            else:
                del config["egress"]["maximum_runtime_seconds"]
            task.write_text(json.dumps(config), encoding="utf-8")
            uncapped, wall = cli("run", "--max-pages", "1")
            assert uncapped.returncode == 0, (uncapped.stdout, uncapped.stderr)
            assert held[3].wait(2)
            assert subscriptions == [*expected_sends, (3, json.dumps(config_message))] and len(upgrades) == 3
            assert timings[3]["late_frame_offered"] and timings[3]["closed"]
            assert json.loads((tmp_path / "fresh/output/records.jsonl").read_bytes())["data"] == {"item": "late"}
            print(json.dumps({"stall": stall, "uncapped_wall": wall, "peer": timings[3], "timed_receipt": receipt}))
        finally:
            server.shutdown()
            thread.join(5)
