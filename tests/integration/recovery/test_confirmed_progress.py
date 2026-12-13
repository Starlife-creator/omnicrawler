"""A failed observer is not a failed input after the coordinator confirms it."""
from __future__ import annotations

import json
import threading
from concurrent.futures import CancelledError, Future
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.pipeline import Pipeline

_PRIVATE = "unpublished client details"


def _local(root, count=2, concurrency=1):
    names = [f"{i}.json" for i in range(count)]
    for name in names:
        (root / name).write_text(json.dumps([{"id": name}]), encoding="utf-8")
    task = root / "task.json"
    task.write_text(json.dumps({
        "project": {"name": "done", "workspace": "work"},
        "source": {"kind": "file", "local_files": names},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": {"id": {"path": "id"}}},
        "outputs": {"csv": True, "jsonl": True, "xlsx": False},
        "http": {"retries": 2}, "resources": {"profile": "performance", "adaptive_concurrency": False},
        "crawl": {"concurrency": concurrency, "max_requests": max(2, count), "max_pages": max(2, count)},
        "egress": {"enabled": False},
    }), encoding="utf-8")
    return load_config(task)


def _frontier(host):
    return [tuple(row) for row in host.state.conn.execute("SELECT status,attempts FROM frontier ORDER BY id")]


@pytest.mark.parametrize("kind", [TimeoutError, PermissionError, CancelledError, RuntimeError])
@pytest.mark.parametrize("at", ["checkpoint", "progress"])
def test_after_done_neither_reopens_input_nor_overwrites_delivery(tmp_path, monkeypatch, caplog, kind, at):
    cfg = _local(tmp_path)
    with Pipeline(cfg) as host:
        good = host.run()
        receipt_key = good["run_id"] + ":export:default"
        receipt = host.state.export_commit(receipt_key)
        assert receipt
    before = {Path(path): Path(path).read_bytes() for path in good["export"]["files"].values()}
    for index in range(2):
        (tmp_path / f"{index}.json").write_bytes(b'[{"id":"new"}]')
    calls, notices, errors = [], [], []
    issue = kind(_PRIVATE)
    with Pipeline(cfg) as host:
        fetch, save, emit = host._fetch_checked, host.state.save_checkpoint, host._emit

        def watch(run_id, request):
            calls.append(request.fingerprint)
            return fetch(run_id, request)

        def write(run_id, stage, key, *args, **kwargs):
            if at == "checkpoint" and stage == "fetch" and key == calls[0]:
                assert _frontier(host)[0] == ("done", 0)
                raise issue
            return save(run_id, stage, key, *args, **kwargs)

        def callback(event, payload):
            if event == "crawl_progress":
                notices.append(payload["processed"])
                if at == "progress":
                    raise issue

        def record(event, **kw):
            if event == "on_error":
                exc = kw["error"]
                errors.append((kw["stage"], str(exc), exc.__context__, exc.__cause__, exc.__traceback__))
            return emit(event, **kw)

        monkeypatch.setattr(host, "_fetch_checked", watch)
        monkeypatch.setattr(host.state, "save_checkpoint", write)
        monkeypatch.setattr(host, "_emit", record)
        with pytest.raises(kind) as caught:
            host.run(callback=callback)
        assert caught.value is issue
        run = host.state.latest_run()
        rid = run["run_id"]
        summary = json.loads(run["summary_json"])
        assert run["status"] == "failed" and summary["processed"] == int(at == "progress")
        assert len(calls) == 1 and notices == ([1] if at == "progress" else [])
        assert _frontier(host) == [("done", 0), ("pending", 0)]
        proof = host.state.checkpoint(rid, "fetch", calls[0])
        assert (proof is not None and proof["status"] == "succeeded") == (at == "progress")
        assert host.state.export_commit(receipt_key) == receipt
        assert host.state.export_receipt_status(rid + ":export:default") is None
        assert all(path.read_bytes() == data for path, data in before.items())
        assert len(errors) == 1 and errors[0][0] == "pipeline"
        assert errors[0][2:] == (None, None, None)
        assert not [p.name for p in cfg.workspace.rglob("*.json") if _PRIVATE.encode() in p.read_bytes()]
        assert _PRIVATE not in str(errors) + run["summary_json"] + caplog.text
        rows = host.state.conn.execute("SELECT stage,retryable,message FROM errors WHERE run_id=?", (rid,)).fetchall()
        assert len(rows) == 1 and tuple(rows[0][:2]) == ("pipeline", 0) and _PRIVATE not in rows[0][2]
    with Pipeline(cfg) as host:
        resumed = host.run(resume=True)
        assert resumed["status"] == "succeeded" and resumed["processed"] == 1
        assert _frontier(host) == [("done", 0), ("done", 0)]
        assert host.state.checkpoint(resumed["run_id"], "fetch", calls[0]) is None


@pytest.mark.parametrize("where", ["fetch", "mark"])
def test_timeout_before_confirmation_still_retries(tmp_path, monkeypatch, where):
    cfg = _local(tmp_path, count=1)
    with Pipeline(cfg) as host:
        attempts, notifications = [], []
        fetch, done = host._fetch_checked, host.state.mark_done

        def read(run_id, request):
            attempts.append(request.fingerprint)
            if where == "fetch" and len(attempts) == 1:
                raise TimeoutError("before fetch")
            return fetch(run_id, request)

        def finish(key, **kwargs):
            if where == "mark" and len(attempts) == 1:
                raise TimeoutError("before mark")
            return done(key, **kwargs)

        def report(event, info):
            if event == "crawl_progress":
                notifications.append(info["processed"])

        monkeypatch.setattr(host, "_fetch_checked", read)
        monkeypatch.setattr(host.state, "mark_done", finish)
        result = host.run(callback=report)
        assert result["status"] == "partial_success" and result["processed"] == 1
        assert len(attempts) == 2 and attempts[0] == attempts[1] and notifications == [1]
        assert _frontier(host) == [("done", 1)]
        assert host.state.checkpoint(result["run_id"], "fetch", attempts[0])["status"] == "succeeded"


@pytest.mark.parametrize("stop", [False, True])
def test_failing_progress_does_not_break_inflight_cleanup(tmp_path, monkeypatch, stop):
    cfg = _local(tmp_path, count=7, concurrency=5)
    calls, held, progress = [], [], []
    issue = TimeoutError("observer closed")
    with Pipeline(cfg) as host:
        class Controlled:
            def submit(self, fetch, run_id, request):
                future = Future()
                result = fetch(run_id, request)
                if stop and calls:
                    held.append((future, result))
                else:
                    future.set_result(result)
                calls.append(request.fingerprint)
                return future

        def notify(event, info):
            if event == "crawl_progress":
                progress.append(info["processed"])
                if not stop or len(progress) > 1:
                    raise issue

        def cancel():
            if not stop or not progress:
                return False
            for future, result in held:
                future.set_result(result)
            held.clear()
            return True

        monkeypatch.setattr(host, "_get_executor", lambda _: Controlled())
        if stop:
            assert host.run(callback=notify, should_stop=cancel)["status"] == "cancelled"
        else:
            with pytest.raises(TimeoutError) as caught:
                host.run(callback=notify)
            assert caught.value is issue
        run = host.state.latest_run()
        assert run["status"] == ("cancelled" if stop else "failed")
        assert len(calls) == len(set(calls)) == 5 and progress == ([1, 2] if stop else [1])
        assert _frontier(host) == [("done", 0)] * 5 + [("pending", 0)] * 2
        assert json.loads(run["summary_json"])["processed"] == 5
        assert all(host.state.checkpoint(run["run_id"], "fetch", fp)["status"] == "succeeded" for fp in calls)
        assert not (cfg.workspace / "output/records.jsonl").exists()


def test_last_discovered_link_remains_for_resume_without_reopening_the_parent(tmp_path):
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/robots.txt":
                body = b"User-agent: *\nAllow: /\n"
            else:
                hits.append(self.path)
                body = b"<article><b>record</b></article>"
                if self.path == "/first":
                    body += b'<a href="/tail">last</a>'
            self.send_response(200)
            self.send_header("Content-Type", "text/html" if self.path != "/robots.txt" else "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    def fail_progress(event, info):
        if event == "crawl_progress":
            raise TimeoutError("observer closed")

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            path = tmp_path / "task.json"
            path.write_text(json.dumps({
                "project": {"name": "tail", "workspace": "work"},
                "source": {"kind": "crawl", "seeds": [f"http://127.0.0.1:{server.server_port}/first"]},
                "extract": {"mode": "html", "item_selector": "article", "fields": {"key": {"selector": "b"}}},
                "crawl": {"max_pages": 2, "max_requests": 2, "concurrency": 1, "allow_domains": ["127.0.0.1"]},
                "http": {"respect_robots": True, "delay_seconds": 0, "allow_private_network": True, "retries": 2},
                "outputs": {"jsonl": True, "csv": False, "xlsx": False},
            }), encoding="utf-8")
            cfg = load_config(path)
            with Pipeline(cfg) as host:
                with pytest.raises(TimeoutError):
                    host.run(callback=fail_progress)
                assert hits == ["/first"] and _frontier(host) == [("done", 0), ("pending", 0)]
            with Pipeline(cfg) as host:
                assert host.run(resume=True)["processed"] == 1
                assert hits == ["/first", "/tail"]
                assert _frontier(host) == [("done", 0)] * 2
        finally:
            server.shutdown()
            thread.join(timeout=5)


def test_other_failed_input_must_not_inherit_private_callback_trace(tmp_path, monkeypatch, caplog):
    cfg = _local(tmp_path, count=3, concurrency=3)
    cause = ValueError("local client")
    issue = TimeoutError(_PRIVATE)
    held = []

    class Controlled:
        def submit(self, fetch, run_id, request):
            future = Future()
            if not held:
                future.set_result(fetch(run_id, request))
            held.append((future, request, run_id))
            return future

    with Pipeline(cfg) as host:
        def failed(event, details):
            if event == "crawl_progress":
                assert len(held) == 3
                held[1][0].set_exception(TimeoutError("genuine sibling failure"))
                pending, request, run_id = held[2]
                pending.set_result(host._fetch_checked(run_id, request))
                raise issue from cause

        monkeypatch.setattr(host, "_get_executor", lambda _: Controlled())
        with pytest.raises(TimeoutError) as caught:
            host.run(callback=failed)
        assert caught.value is issue and caught.value.__cause__ is cause
        assert _frontier(host) == [("done", 0), ("pending", 1), ("done", 0)]
        run = host.state.latest_run()
        assert run["status"] == "failed" and json.loads(run["summary_json"])["processed"] == 2
        stages = host.state.conn.execute("SELECT stage,retryable FROM errors WHERE run_id=?", (run["run_id"],))
        assert sorted(tuple(row) for row in stages) == [("fetch", 1), ("pipeline", 0)]
        assert _PRIVATE not in caplog.text
        assert not [p.name for p in cfg.workspace.rglob("*.json") if _PRIVATE.encode() in p.read_bytes()]


def test_missing_frontier_row_never_creates_an_acknowledgement(tmp_path, monkeypatch):
    cfg = _local(tmp_path, count=1)
    with Pipeline(cfg) as host:
        missing = []
        def no_update(fp, **kwargs):
            missing.append(fp)
            return 0

        monkeypatch.setattr(host.state, "mark_done", no_update)
        with pytest.raises(RuntimeError, match="missing frontier completion"):
            host.run()
        latest = host.state.latest_run()
        assert len(missing) == 1 and latest["status"] == "failed"
        assert host.state.checkpoint(latest["run_id"], "fetch", missing[0]) is None
        assert not (cfg.workspace / "output/records.jsonl").exists()


@pytest.mark.parametrize("at", ["checkpoint", "progress"])
def test_real_workers_are_drained_before_terminal_acknowledgement(tmp_path, monkeypatch, at):
    cfg = _local(tmp_path, count=4, concurrency=3)
    ready = threading.Barrier(3, timeout=10)
    workers, calls, observed, exits = set(), [], [], []
    issue = TimeoutError(_PRIVATE)
    with Pipeline(cfg) as host:
        fetch, save, finish = host._fetch_checked, host.state.save_checkpoint, host.state.finish_run

        def watch(run_id, request):
            result = fetch(run_id, request)
            workers.add(threading.get_ident())
            calls.append(request.fingerprint)
            ready.wait()
            return result

        def write(run_id, stage, key, *args, **kwargs):
            if at == "checkpoint" and stage == "fetch" and key in calls:
                raise issue
            return save(run_id, stage, key, *args, **kwargs)

        def callback(event, details):
            if event == "crawl_progress":
                observed.append(details["processed"])
                raise issue

        def terminal(*args, **kwargs):
            exits.append(_frontier(host))
            return finish(*args, **kwargs)

        monkeypatch.setattr(host, "_fetch_checked", watch)
        monkeypatch.setattr(host.state, "save_checkpoint", write)
        monkeypatch.setattr(host.state, "finish_run", terminal)
        with pytest.raises(TimeoutError) as caught:
            host.run(callback=callback)
        assert caught.value is issue
        assert len(workers) == len(calls) == len(set(calls)) == 3
        assert exits == [[("done", 0)] * 3 + [("pending", 0)]]
        assert observed == ([1] if at == "progress" else [])
        run = host.state.latest_run()
        assert run["status"] == "failed"
        assert json.loads(run["summary_json"])["processed"] == (3 if at == "progress" else 0)
        assert all((host.state.checkpoint(run["run_id"], "fetch", fp) is not None) == (at == "progress") for fp in calls)
        assert host.state.export_receipt_status(run["run_id"] + ":export:default") is None
        assert not [p.name for p in cfg.workspace.rglob("*.json") if _PRIVATE.encode() in p.read_bytes()]
