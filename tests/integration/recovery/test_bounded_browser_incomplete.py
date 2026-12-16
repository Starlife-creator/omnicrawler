"""Opted-in ordinary Playwright load: hold incomplete DOM at the native entry."""
from __future__ import annotations

import csv
import json
import os
import select
import socket
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest


@pytest.mark.parametrize("mode", ["bounded-load", "no-broker-cap", "default-wait", "bounded-siblings"])
def test_browser_navigation_incomplete_does_not_replace_verified_delivery(tmp_path, mode):
    two_pages = mode == "bounded-siblings"
    playwright = pytest.importorskip("playwright.sync_api")
    chrome = os.environ.get("OMNICRAWL_TEST_LOCAL_CHROMIUM")
    if not chrome:
        with playwright.sync_playwright() as host:
            chrome = host.chromium.executable_path
    executable = Path(chrome).resolve()
    if not executable.is_file():
        pytest.skip("this test requires an installed local Chromium")
    sandbox = os.environ.get("OMNICRAWL_TEST_CHROMIUM_SANDBOX") == "1"
    source = Path(__file__).resolve().parents[3] / "src"
    task = tmp_path / "task.json"
    work = tmp_path / "work"
    temp = tmp_path / "temp"
    temp.mkdir()
    phase = "before"
    peer_closed = threading.Event()
    received = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            self.close_connection = True
            received.append((phase, self.path))
            if self.path == "/robots.txt":
                self.reply(b"User-agent: *\nAllow: /\n", "text/plain")
            elif self.path in {"/owned-page", "/sibling-page"}:
                css = "/sibling.css" if self.path == "/sibling-page" else "/owned.css"
                label = "sibling-" if self.path == "/sibling-page" else ""
                body = (
                    f'<!doctype html><link rel="icon" href="data:,"><link rel="stylesheet" href="{css}">'
                    f'<article class="record"><span>shell-{label}{phase}</span></article>'
                    '<script>window.addEventListener("load",() => {'
                    'if (getComputedStyle(document.documentElement).getPropertyValue("--fixture").trim() === "ready") {'
                    'const row=document.createElement("article"); row.className="record";'
                    f'row.innerHTML="<span>ready-{label}{phase}</span>"; document.body.append(row);'
                    '}});</script>'
                ).encode()
                self.reply(body, "text/html")
            elif self.path in {"/owned.css", "/sibling.css"}:
                body = b":root { --fixture: ready; }"
                self.headers_for(body, "text/css")
                if phase == "delayed" and self.path == "/owned.css":
                    ready, _, _ = select.select([self.connection], [], [], 5)
                    try:
                        if ready and not self.connection.recv(1, socket.MSG_PEEK):
                            peer_closed.set()
                            return
                    except (ConnectionResetError, ConnectionAbortedError):
                        peer_closed.set()
                        return
                self.wfile.write(body)
                self.wfile.flush()
            else:
                self.send_error(404)

        def headers_for(self, body, mime):
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Connection", "close")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.flush()

        def reply(self, body, mime):
            self.headers_for(body, mime)
            self.wfile.write(body)
            self.wfile.flush()

        def log_message(self, *args):
            pass

    def cli(*args):
        return subprocess.run(
            [sys.executable, "-m", "omnicrawler.cli", "--json", *args, "-c", str(task)],
            cwd=tmp_path, capture_output=True, encoding="utf-8", timeout=22,
            env={**os.environ, "PYTHONPATH": str(source), "PYTHONIOENCODING": "utf-8",
                 "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1", "PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD": "1",
                 "LOCALAPPDATA": str(tmp_path / "local"), "TEMP": str(temp), "TMP": str(temp),
                 **({"DEBUG": "pw:browser"} if sandbox else {})},
        )

    def state():
        with closing(sqlite3.connect((work / "state.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
            run, status, raw = db.execute("SELECT run_id,status,summary_json FROM runs ORDER BY rowid DESC LIMIT 1").fetchone()
            summary = json.loads(raw)
            rows = [json.loads(row) for row, in db.execute("SELECT data_json FROM records WHERE run_id=? ORDER BY rowid", (run,))]
            errors = db.execute("SELECT error_type,retryable FROM errors WHERE run_id=?", (run,)).fetchall()
            commits, = db.execute("SELECT count(*) FROM export_commits WHERE run_id=?", (run,)).fetchone()
            frontier = dict(db.execute("SELECT url,status FROM frontier"))
            assert db.execute("PRAGMA quick_check").fetchone() == ("ok",)
            return {"run": run, "status": status, "summary": summary, "rows": rows, "errors": errors,
                    "commits": commits, "frontier": frontier}

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        port = server.server_port
        url = f"http://127.0.0.1:{port}/owned-page"
        sibling = f"http://127.0.0.1:{port}/sibling-page"
        config = {
            "project": {"name": "complete-load", "workspace": "work", "task_id": "one-owner"},
            "source": {"kind": "browser", "seeds": [sibling, url] if two_pages else [url]},
            "browser": {"engine": "playwright", "executable_path": str(executable),
                        "headless": True, "pool_size": 1, "persist_profile": False,
                        "wait_until": "load", "render_timeout_ms": 8000, "capture_api_responses": False},
            "http": {"allow_private_network": True, "respect_robots": True,
                     "verify_tls": True, "timeout_seconds": 8, "delay_seconds": 0, "retries": 0},
            "egress": {"allowed_domains": ["127.0.0.1"], "allowed_ports": [port],
                       "maximum_runtime_seconds": 0 if mode == "no-broker-cap" else 6, "maximum_requests": 12},
            "crawl": {"max_pages": 2 if two_pages else 1, "concurrency": 1, "max_depth": 0},
            "extract": {"mode": "html", "item_selector": "article.record", "fields": {"mark": {"selector": "span"}}},
            "updates": {"enabled": True, "revisit_completed": True, "use_conditional_requests": False,
                        "notifications": {"enabled": False}},
            "session": {"persist_cookies": False},
            "ai": {"mode": "disabled"}, "plugins": {"paths": [], "enabled_market_plugins": []},
            "outputs": {"csv": True, "jsonl": True, "xlsx": False},
        }
        if mode == "default-wait":
            del config["browser"]["wait_until"]
        if sandbox:
            config["browser"]["chromium_sandbox"] = True
        task.write_text(json.dumps(config), encoding="utf-8")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            initial = cli("run")
            assert initial.returncode == 0, (initial.stdout, initial.stderr)
            if sandbox:
                launches = [line for line in initial.stderr.splitlines() if "<launching>" in line]
                assert launches and all("--no-sandbox" not in line for line in launches), initial.stderr
            old = state()
            initial_marks = {"shell-before", "ready-before"}
            if two_pages:
                initial_marks |= {"shell-sibling-before", "ready-sibling-before"}
            assert {row["mark"] for row in old["rows"]} == initial_marks
            output = work / "output"
            products = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in output.iterdir()
                        if p.is_file()}
            assert {output / name for name in ("records.jsonl", "records.csv", "pipeline_summary.json")} <= products.keys()

            # This is a shorter navigation timeout, NOT expiry of the 6s cap.
            config["http"]["timeout_seconds"] = 1.0
            task.write_text(json.dumps(config), encoding="utf-8")
            phase = "delayed"
            timed = cli("run")
            assert peer_closed.wait(2), received
            assert received.count(("delayed", "/owned.css")) == 1
            held = state()
            outcome = held["summary"]["export"].get("delivery_outcome")
            print(json.dumps({"mode": mode, "status": held["status"], "rows": held["rows"], "outcome": outcome,
                              "errors": held["errors"], "sent": received}, ensure_ascii=False))
            if mode in {"no-broker-cap", "default-wait"}:
                assert timed.returncode == 0, (timed.stdout, timed.stderr)
                assert held["status"] == "succeeded" and held["commits"] == 1
                assert held["rows"] != [{"mark": "shell-delayed"}, {"mark": "ready-delayed"}]
                assert not all((p.read_bytes(), p.stat().st_mtime_ns) == metadata for p, metadata in products.items())
                return

            envelope = json.loads(timed.stdout)
            assert timed.returncode == 1 and envelope["error"]["reason"] == "browser_navigation_incomplete"
            assert held["status"] == "failed" and held["errors"] == [("BrowserNavigationIncompleteError", 0)]
            assert held["summary"]["failure_reason"] == "browser_navigation_incomplete"
            assert held["commits"] == 0 and held["frontier"][url] == "pending"
            if two_pages:
                assert held["frontier"][sibling] == "done"
                assert {row["mark"] for row in held["rows"]} == {"shell-sibling-delayed", "ready-sibling-delayed"}
            else:
                assert held["rows"] == []
            assert outcome == {"status": "not_published", "reason": "browser_navigation_incomplete"}
            assert all((p.read_bytes(), p.stat().st_mtime_ns) == metadata for p, metadata in products.items())
            assert {p for p in output.iterdir() if p.is_file()} == products.keys()
            rolling = json.loads((output / "pipeline_summary.json").read_bytes())
            assert rolling["run_id"] == old["run"]
            status = cli("status")
            assert status.returncode == 0, (status.stdout, status.stderr)
            visible = json.loads(status.stdout)["crawl"]["latest_run"]
            assert visible["status"] == "failed" and visible["run_id"] == held["run"]
            assert json.loads(visible["summary_json"])["export"]["delivery_outcome"] == outcome

            phase = "restored"
            requests_before_resume = list(received)
            recovered = cli("resume")
            if two_pages:
                # The existing uncertain-delivery preflight must not accidentally
                # publish only the pending page and call it the full new collection.
                error = json.loads(recovered.stdout)["error"]
                assert recovered.returncode == 1 and error["type"] == "ValueError" and not error["is_retryable"]
                assert received == requests_before_resume
                blocked = state()
                assert (blocked["run"], blocked["frontier"], blocked["commits"]) == (held["run"], held["frontier"], 0)
                assert all((p.read_bytes(), p.stat().st_mtime_ns) == metadata for p, metadata in products.items())
                config["project"]["workspace"] = "fresh"
                task.write_text(json.dumps(config), encoding="utf-8")
                work = tmp_path / "fresh"
                output = work / "output"
                recovered = cli("run")
            assert recovered.returncode == 0, (recovered.stdout, recovered.stderr)
            done = state()
            assert done["status"] == "succeeded" and done["commits"] == 1
            assert set(done["frontier"].values()) == {"done"}
            recovered_marks = {"shell-restored", "ready-restored"}
            if two_pages:
                recovered_marks |= {"shell-sibling-restored", "ready-sibling-restored"}
                assert received.count(("restored", "/sibling.css")) == 1
                assert all((p.read_bytes(), p.stat().st_mtime_ns) == metadata for p, metadata in products.items())
            assert {row["mark"] for row in done["rows"]} == recovered_marks
            with (output / "records.csv").open(encoding="utf-8-sig", newline="") as file:
                assert {row["mark"] for row in csv.DictReader(file)} == recovered_marks
            restored = (output / "records.jsonl").read_text("utf-8").splitlines()
            assert {json.loads(line)["data"]["mark"] for line in restored} == recovered_marks
            assert received.count(("restored", "/owned.css")) == 1
            print(json.dumps({"mode": mode, "preserved_files": len(products), "final_marks": sorted(recovered_marks),
                              "resumed": not two_pages, "fresh": two_pages}, ensure_ascii=False))
        finally:
            server.shutdown()
            thread.join(5)
