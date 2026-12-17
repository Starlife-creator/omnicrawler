"""Real localhost-only CLI evidence for opt-in task lifetime body accounting."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from .test_stream_source_window import cli, delivered
from .test_task_request_scope import config, history, snapshot_output, store

_ROBOTS = b"User-agent: *\nAllow: /\n"
_BODY = {"item": "owned stable response"}
_LATER_BODY = {"item": "owned revised result!"}
_RAW = json.dumps(_BODY).encode()
_RAW_LATER = json.dumps(_LATER_BODY).encode()
assert len(_RAW_LATER) == len(_RAW)
_CHARGE = len(_ROBOTS) + len(_RAW)


@contextmanager
def owned_body_source(*, change_on_second_response: bool = False):
    calls: list[str] = []
    blocked = threading.Event()
    release = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            calls.append(self.path)
            robots = self.path == "/robots.txt"
            body = _ROBOTS if robots else (_RAW_LATER if change_on_second_response and len(calls) == 4 else _RAW)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain" if robots else "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.path == "/waiting":
                blocked.set()
                release.wait(15)
                return
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_port, calls, blocked
        finally:
            release.set()
            server.shutdown()
            thread.join(5)


def task_body(port: int, kind: str):
    data = config(port, kind, 12)
    data["egress"].update(maximum_bytes=2 * _CHARGE, body_budget_scope="task")
    return data


@pytest.mark.parametrize(("kind", "second"), [("rest", "run"), ("rest", "resume"), ("long_poll", "run"),
                                               ("long_poll", "resume")])
def test_distinct_processes_carry_settled_body_charges_until_exhausted(tmp_path, kind, second):
    task, work = tmp_path / "task.json", tmp_path / "work"
    changed_response = kind == "rest" and second == "run"
    with owned_body_source(change_on_second_response=changed_response) as (port, calls, _):
        data = task_body(port, kind)
        if second == "resume" and kind == "rest":
            data["source"]["seeds"].append(f"http://127.0.0.1:{port}/resume")
        elif second == "resume":
            data["source"]["max_messages"] = 3
        store(task, data)
        for step in ("run", second):
            result = cli(task, step, "--max-pages", "1")
            assert result[0] == 0, result
        rows = history(work)
        assert [row[2]["bytes"] for row in rows] == [_CHARGE, 2 * _CHARGE]
        assert [row[2]["requests"] for row in rows] == [2, 4]
        assert all(row[2]["request_scope"] == row[2]["body_scope"] == "task" for row in rows)
        assert delivered(work, kind) == [_LATER_BODY if changed_response else _BODY]
        last = "/resume" if second == "resume" and kind == "rest" else "/feed"
        assert calls == ["/robots.txt", "/feed", "/robots.txt", last]
        old = snapshot_output(work)
        result = cli(task, "run", "--max-pages", "1")
        assert result[0] != 0 and result[-1]["error"]["type"] == "TaskQuotaExhaustedError", result
        assert calls == ["/robots.txt", "/feed", "/robots.txt", last]
        assert history(work) == rows and snapshot_output(work) == old


def test_legacy_request_scope_keeps_fresh_body_reset_and_cannot_be_upgraded_in_place(tmp_path):
    task, work = tmp_path / "task.json", tmp_path / "work"
    with owned_body_source() as (port, calls, _):
        data = task_body(port, "rest")
        del data["egress"]["body_budget_scope"]
        data["egress"]["maximum_bytes"] = _CHARGE
        store(task, data)
        for _ in range(2):
            result = cli(task, "run", "--max-pages", "1")
            assert result[0] == 0, result
        rows = history(work)
        assert [row[2]["bytes"] for row in rows] == [_CHARGE, _CHARGE]
        assert [row[2]["requests"] for row in rows] == [2, 4]
        assert all("body_scope" not in row[2] for row in rows)
        old = snapshot_output(work)
        data["egress"]["body_budget_scope"] = "task"
        store(task, data)
        assert cli(task, "run", "--max-pages", "1")[0] != 0
        assert calls == ["/robots.txt", "/feed"] * 2
        assert history(work) == rows and snapshot_output(work) == old


@pytest.mark.parametrize("change", ["scope", "cap", "latest-receipt"])
def test_bound_task_body_cannot_reissue_on_scope_cap_or_missing_receipt(tmp_path, change):
    task, work = tmp_path / "task.json", tmp_path / "work"
    with owned_body_source() as (port, calls, _):
        data = task_body(port, "rest")
        store(task, data)
        assert cli(task, "run", "--max-pages", "1")[0] == 0
        old = snapshot_output(work)
        if change == "scope":
            data["egress"]["body_budget_scope"] = "run"
        elif change == "cap":
            data["egress"]["maximum_bytes"] += 10
        else:
            with closing(sqlite3.connect(work / "state.sqlite3")) as db, db:
                db.execute("UPDATE stage_checkpoints SET payload_json=json_remove(payload_json,'$.bytes') "
                           "WHERE stage='egress_budget' AND idempotency_key='task'")
        store(task, data)
        prior = history(work)
        assert cli(task, "run", "--max-pages", "1")[0] != 0
        assert calls == ["/robots.txt", "/feed"]
        assert history(work) == prior and snapshot_output(work) == old


def test_body_allowance_requires_positive_cap_and_qualified_request_scope(tmp_path):
    task = tmp_path / "task.json"
    with owned_body_source() as (port, calls, _):
        for delta in ({"maximum_bytes": 0}, {"maximum_bytes": True}, {"request_budget_scope": "run"},
                      {"body_budget_scope": "fresh"}):
            data = task_body(port, "rest")
            data["egress"].update(delta)
            store(task, data)
            assert cli(task, "run", "--max-pages", "1")[0] != 0
        data = task_body(port, "rest")
        data["http"]["auto_browser_fallback"] = True
        store(task, data)
        assert cli(task, "run", "--max-pages", "1")[0] != 0
        assert calls == [] and not (tmp_path / "work" / "state.sqlite3").exists()


def test_blocked_body_reservation_survives_abrupt_process_exit(tmp_path):
    task, work = tmp_path / "task.json", tmp_path / "work"
    with owned_body_source() as (port, calls, blocked):
        data = task_body(port, "rest")
        store(task, data)
        assert cli(task, "run", "--max-pages", "1")[0] == 0
        old = snapshot_output(work)
        data["source"]["seeds"] = [f"http://127.0.0.1:{port}/waiting"]
        store(task, data)
        src = Path(__file__).resolve().parents[3] / "src"
        command = [sys.executable, "-m", "omnicrawler.cli", "--json", "run", "--max-pages", "1", "-c", str(task)]
        owner = subprocess.Popen(
            command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=tmp_path,
            env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONPATH": str(src)},
        )
        try:
            assert blocked.wait(10)
            deadline = time.monotonic() + 6
            while True:
                rows = history(work)
                if rows[-1][2]["bytes"] == 2 * _CHARGE:
                    break
                assert time.monotonic() < deadline and owner.poll() is None
                time.sleep(0.03)
            assert rows[-1][1] == "running" and rows[-1][3] == []
            assert rows[-1][2]["requests"] == 4
            concurrent = cli(task, "run", "--max-pages", "1")
            assert concurrent[0] != 0 and owner.poll() is None
            assert calls == ["/robots.txt", "/feed", "/robots.txt", "/waiting"]
            assert history(work) == rows
        finally:
            if owner.poll() is None:
                owner.terminate()
            owner.wait(timeout=10)
        result = cli(task, "run", "--max-pages", "1")
        assert result[0] != 0 and result[-1]["error"]["type"] == "TaskQuotaExhaustedError", result
        assert calls == ["/robots.txt", "/feed", "/robots.txt", "/waiting"]
        assert history(work) == rows and snapshot_output(work) == old


@pytest.mark.parametrize(("change", "match"), [
    ("latest-regressed", "额度使用量早于立即上一轮"),
    ("prior-regressed", "上一轮使用量早于工作区锚点"),
    ("prior-invalid-version", "任务级请求额度回执无效"),
    ("prior-absent", "任务级请求额度回执无效"),
    ("prior-unconfirmed", "任务级请求额度回执无效"),
    ("prior-foreign-owner", "工作区已绑定其他任务或配置"),
    ("prior-foreign-config", "工作区已绑定其他任务或配置"),
    ("prior-other-byte-cap", "响应正文额度回执缺失、无效或上限已变化"),
])
def test_three_run_body_receipt_cannot_skip_or_regress_predecessor(tmp_path, change, match):
    from omnicrawler.state import StateStore

    task = str(tmp_path / "owned-task.json")
    with StateStore(tmp_path / "synthetic.sqlite3") as state:
        def receipt(requests, body):
            return {"version": 1, "request_scope": "task", "body_scope": "task",
                    "requests": requests, "maximum_requests": 12, "bytes": body, "maximum_bytes": 200}

        runs = []
        for requests, used in ((2, 56), (4, 112), (6, 168)):
            with state.record_stage_transaction():
                run_id = state.start_run("fixture", task, task_id="owned", initial_egress_budget=receipt(requests, used))
                state.advance_task_request_head(run_id)
            runs.append(run_id)
        # An interrupted predecessor can still own a durable reservation.
        assert state.task_egress_usage("owned", task, 12, 200) == (6, 168)
        previous, latest = runs[-2:]
        if change == "latest-regressed":
            state.save_checkpoint(latest, "egress_budget", "task", receipt(6, 90))
        elif change == "prior-regressed":
            state.save_checkpoint(previous, "egress_budget", "task", receipt(4, 40))
        elif change == "prior-invalid-version":
            state.save_checkpoint(previous, "egress_budget", "task", {**receipt(4, 112), "version": True})
        elif change == "prior-absent":
            with state.conn:
                state.conn.execute("DELETE FROM stage_checkpoints WHERE run_id=? AND stage='egress_budget' "
                                   "AND idempotency_key='task'", (previous,))
        elif change == "prior-unconfirmed":
            state.save_checkpoint(previous, "egress_budget", "task", receipt(4, 112), status="pending")
        elif change == "prior-foreign-owner":
            with state.conn:
                state.conn.execute("UPDATE run_identities SET task_key='id:other' WHERE run_id=?", (previous,))
        elif change == "prior-foreign-config":
            with state.conn:
                state.conn.execute("UPDATE runs SET config_path=? WHERE run_id=?", (task + ".other", previous))
        else:
            state.save_checkpoint(previous, "egress_budget", "task", {**receipt(4, 112), "maximum_bytes": 220})
        with pytest.raises(ValueError, match=match):
            state.task_egress_usage("owned", task, 12, 200)
