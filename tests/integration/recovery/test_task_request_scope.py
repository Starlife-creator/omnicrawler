"""Independent native CLI generations share only explicit task-level request admissions."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from .test_stream_source_window import cli, config_for, delivered


@contextmanager
def owned_source():
    calls = []
    arrived = threading.Event()
    release = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            calls.append(self.path)
            if self.path == "/waiting":
                arrived.set()
                release.wait(15)
                return
            robots = self.path == "/robots.txt"
            body = (b"User-agent: *\nAllow: /\n" if robots
                    else json.dumps({"item": f"owned row {len(calls)}"}).encode())
            self.send_response(200)
            self.send_header("Content-Type", "text/plain" if robots else "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_port, calls, arrived
        finally:
            release.set()
            server.shutdown()
            thread.join(5)


def config(port, kind, cap):
    data = config_for(port, kind)
    if kind == "long_poll":
        data["source"].update(duration_seconds=12, max_messages=1)
    else:
        data["source"] = {"kind": kind, "seeds": [f"http://127.0.0.1:{port}/feed"]}
    data["http"].update(auto_browser_fallback=False, timeout_seconds=15)
    data["plugins"] = {"paths": [], "enabled_market_plugins": []}
    data["egress"].update(maximum_requests=cap, request_budget_scope="task")
    return data


def store(task, config):
    task.write_text(json.dumps(config), encoding="utf-8")


def history(work):
    db_url = (work / "state.sqlite3").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(db_url, uri=True)) as db:
        assert db.execute("PRAGMA quick_check").fetchone() == ("ok",)
        return [
            (task, status, json.loads(payload), [json.loads(row) for row, in db.execute(
                "SELECT data_json FROM records WHERE run_id=?", (run_id,),
            )])
            for run_id, task, status, payload in db.execute(
                "SELECT r.run_id,i.task_key,r.status,c.payload_json FROM runs r "
                "JOIN run_identities i USING(run_id) JOIN stage_checkpoints c USING(run_id) "
                "WHERE c.stage='egress_budget' AND c.idempotency_key='task' ORDER BY r.rowid",
            )
        ]


def snapshot_output(work):
    paths = [p for p in (work / "output").rglob("*") if p.is_file()]
    assert len(paths) >= 4
    return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in paths}


@pytest.mark.parametrize("second_command", ["run", "resume"])
@pytest.mark.parametrize("kind", ["rest", "long_poll"])
def test_distinct_native_runs_use_same_task_request_allowance(tmp_path, kind, second_command):
    task = tmp_path / "task.json"
    work = tmp_path / "work"
    with owned_source() as (port, calls, _arrived):
        data = config(port, kind, 4)
        if second_command == "resume":
            if kind == "rest":
                data["source"]["seeds"].append(f"http://127.0.0.1:{port}/resume")
            else:
                data["source"]["max_messages"] = 3
        store(task, data)
        first = cli(task, "run", "--max-pages", "1")
        assert first[0] == 0, first
        second = cli(task, second_command, "--max-pages", "1")
        assert second[0] == 0, second
        rows = history(work)
        assert [row[2]["requests"] for row in rows] == [2, 4]
        assert all(row[2]["request_scope"] == "task" for row in rows)
        assert rows[-1][3] == delivered(work, kind) == [{"item": "owned row 4"}]
        second_path = "/resume" if kind == "rest" and second_command == "resume" else "/feed"
        expected = ["/robots.txt", "/feed", "/robots.txt", second_path]
        assert calls == expected
        with closing(sqlite3.connect((work / "state.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
            row, = db.execute(
                "SELECT run_id,payload_json FROM stage_checkpoints "
                "WHERE stage='egress_request_scope' AND idempotency_key='workspace-head-v1'",
            )
            generations = [run_id for run_id, in db.execute("SELECT run_id FROM runs ORDER BY rowid")]
            assert row[0] == generations[0] and json.loads(row[1]) == {"run_id": generations[-1]}
        old = snapshot_output(work)
        blocked = cli(task, "run", "--max-pages", "1")
        assert blocked[0] != 0 and blocked[-1]["error"]["type"] == "TaskRequestBudgetExhaustedError", blocked
        assert calls == expected
        assert history(work) == rows and snapshot_output(work) == old

        data["project"]["task_id"] = "other"
        store(task, data)
        assert cli(task, "run", "--max-pages", "1")[0] != 0
        assert calls == expected and history(work) == rows

        # A true new task has an independent workspace instead of reusing queue state.
        data["project"]["workspace"] = "independent"
        data["source"]["seeds"] = [f"http://127.0.0.1:{port}/new"]
        store(task, data)
        new = cli(task, "run", "--max-pages", "1")
        assert new[0] == 0, new
        assert calls == [*expected, "/robots.txt", "/new"]
        assert history(tmp_path / "independent")[-1][2]["requests"] == 2
        assert history(work) == rows and snapshot_output(work) == old

        # A different config path still cannot reacquire the original scope.
        data["project"].update(task_id="window", workspace="work")
        moved = task.with_name("renamed.json")
        store(moved, data)
        assert cli(moved, "run", "--max-pages", "1")[0] != 0
        assert len(calls) == 6


@pytest.mark.parametrize("kind", ["rest", "long_poll"])
def test_uncertain_request_is_not_refunded_to_next_process(tmp_path, kind):
    task = tmp_path / "task.json"
    work = tmp_path / "work"
    with owned_source() as (port, calls, arrived):
        data = config(port, kind, 4)
        store(task, data)
        first = cli(task, "run", "--max-pages", "1")
        assert first[0] == 0, first
        old = snapshot_output(work)

        data["source"]["seeds"] = [f"http://127.0.0.1:{port}/waiting"]
        store(task, data)
        source = Path(__file__).resolve().parents[3] / "src"
        command = [sys.executable, "-m", "omnicrawler.cli", "--json", "run", "--max-pages", "1", "-c", str(task)]
        owner = subprocess.Popen(
            command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=tmp_path,
            env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONPATH": str(source)},
        )
        try:
            assert arrived.wait(10)
            rows = history(work)
            assert rows[-1][1] == "running" and rows[-1][3] == []
            assert rows[-1][2]["requests"] == 4
            active = cli(task, "run", "--max-pages", "1")
            assert active[0] != 0, active
            assert history(work) == rows
        finally:
            if owner.poll() is None:
                owner.terminate()
            owner.wait(timeout=10)
        after = cli(task, "run", "--max-pages", "1")
        assert after[0] != 0 and after[-1]["error"]["type"] == "TaskRequestBudgetExhaustedError", after
        assert calls == ["/robots.txt", "/feed", "/robots.txt", "/waiting"]
        assert history(work) == rows and snapshot_output(work) == old

        data["project"]["task_id"] = "unrelated"
        data["source"]["seeds"] = [f"http://127.0.0.1:{port}/new-feed"]
        # A true new task must not use either mode to acquire the old workspace.
        for mode in ("task", "run"):
            data["egress"]["request_budget_scope"] = mode
            store(task, data)
            assert cli(task, "run", "--max-pages", "1")[0] != 0
            assert history(work) == rows and len(calls) == 4
        data["egress"]["request_budget_scope"] = "task"
        data["project"]["workspace"] = "independent"
        store(task, data)
        result = cli(task, "run", "--max-pages", "1")
        assert result[0] == 0, result
        assert calls[-2:] == ["/robots.txt", "/new-feed"]
        assert history(tmp_path / "independent")[-1][2]["requests"] == 2
        assert snapshot_output(work) == old


@pytest.mark.parametrize("kind", ["rest", "long_poll"])
def test_legacy_config_unchanged_and_task_scope_cannot_be_reissued(tmp_path, kind):
    task = tmp_path / "task.json"
    work = tmp_path / "work"
    with owned_source() as (port, calls, _arrived):
        data = config(port, kind, 2)
        del data["egress"]["request_budget_scope"]
        store(task, data)
        for _ in range(2):
            assert cli(task, "run", "--max-pages", "1")[0] == 0
        assert [row[2]["requests"] for row in history(work)] == [2, 2]
        legacy = list(calls)
        data["egress"]["request_budget_scope"] = "task"
        store(task, data)
        assert cli(task, "run", "--max-pages", "1")[0] != 0
        assert calls == legacy

        data["project"].update(workspace="new-work", task_id="new-task")
        store(task, data)
        assert cli(task, "run", "--max-pages", "1")[0] == 0
        old = snapshot_output(tmp_path / "new-work")
        for egress in (
            {"request_budget_scope": "run", "maximum_requests": 4},
            {"request_budget_scope": "task", "maximum_requests": 4},
            {"request_budget_scope": "task", "maximum_requests": 1},
        ):
            data["egress"].update(egress)
            store(task, data)
            assert cli(task, "run", "--max-pages", "1")[0] != 0
        data["egress"].pop("request_budget_scope")
        data["project"].pop("task_id")
        store(task, data)
        assert cli(task, "run", "--max-pages", "1")[0] != 0
        assert calls == [*legacy, "/robots.txt", "/feed"]
        assert snapshot_output(tmp_path / "new-work") == old


@pytest.mark.parametrize("corruption", ["absent", "invalid", "rolled-back"])
def test_missing_invalid_or_stale_authority_cannot_reissue(tmp_path, corruption):
    task = tmp_path / "task.json"
    work = tmp_path / "work"
    with owned_source() as (port, calls, _arrived):
        data = config(port, "rest", 6)
        store(task, data)
        for _ in range(2):
            assert cli(task, "run", "--max-pages", "1")[0] == 0
        old = snapshot_output(work)
        rows = history(work)
        with closing(sqlite3.connect(work / "state.sqlite3")) as db, db:
            stage = "egress_request_scope"
            if corruption == "absent":
                db.execute("DELETE FROM stage_checkpoints WHERE stage=?", (stage,))
            else:
                anchor, = db.execute("SELECT run_id FROM stage_checkpoints WHERE stage=?", (stage,)).fetchone()
                payload = "[]"
                if corruption == "rolled-back":
                    payload = json.dumps({"run_id": anchor})
                db.execute("UPDATE stage_checkpoints SET payload_json=? WHERE stage=?", (payload, stage))
        for setting in ("task", "run"):
            data["egress"]["request_budget_scope"] = setting
            store(task, data)
            assert cli(task, "run", "--max-pages", "1")[0] != 0
        assert history(work) == rows and calls == ["/robots.txt", "/feed"] * 2
        assert snapshot_output(work) == old
