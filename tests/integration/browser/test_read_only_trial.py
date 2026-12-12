"""The server's log, not the JS promise result, witnesses trial side effects."""
from __future__ import annotations

import json
import os
import threading
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yaml

from omnicrawler.core.config import load_config
from omnicrawler.fetching.http_client import build_safe_opener
from omnicrawler.pipeline import Pipeline
from omnicrawler.pipeline_ops.trial import trial_config


@pytest.fixture
def trial(tmp_path):
    visits = []
    page = b"""<html><body><article></article><script>
        document.cookie = "trial=private";
        const attempts = ["POST", "PATCH", "PUT", "DELETE"].map(method => fetch("/mutate", {method}));
        attempts.push(fetch("/redirect"), fetch("/forbidden"), fetch("/deny"));
        try { new WebSocket("ws://" + location.host + "/socket"); } catch (_) {}
        if (navigator.serviceWorker) {
            attempts.push(navigator.serviceWorker.register("/worker.js"));
        }
        window.open("/popup");
        Promise.allSettled(attempts).then(async () => {
            const reply = await fetch("/read");
            document.querySelector("article").innerHTML = "<h2>" + await reply.text() + "</h2>";
        });
    </script></body></html>"""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            visits.append((self.command, self.path, self.headers.get("cookie")))
            status = 302 if self.path == "/redirect" else 200
            data = {"/robots.txt": b"User-agent: *\nDisallow: /forbidden\n", "/": page}.get(self.path, b"confirmed")
            self.send_response(status)
            if status == 302:
                self.send_header("Location", "/after-redirect")
            self.send_header("Set-Cookie", "secret=must-not-replay")
            self.send_header("Content-Type", "text/html" if self.path == "/" else "text/plain")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_POST = do_PATCH = do_PUT = do_DELETE = do_OPTIONS = do_GET

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        path = tmp_path / "task.yaml"
        path.write_text(yaml.safe_dump({
            "project": {"name": "read-only", "workspace": str(tmp_path / "work")},
            "source": {"kind": "browser", "seeds": [base + "/"]},
            "http": {"allow_private_network": True, "respect_robots": True, "delay_seconds": 0, "retries": 1},
            "egress": {"allowed_domains": ["127.0.0.1"], "allowed_ports": [server.server_port]},
            "crawl": {"max_pages": 1, "max_depth": 0, "deny_patterns": ["/deny"]},
            "browser": {"wait_until": "domcontentloaded", "pool_size": 1,
                        "readiness": {"selector": "article h2", "timeout_ms": 2500, "stable_ms": 0}},
            "extract": {"mode": "html", "item_selector": "article", "fields": {"title": {"selector": "h2"}}},
        }), encoding="utf-8")
        try:
            cfg = trial_config(load_config(path), tmp_path / "trial", 1)
            yield cfg, visits, base
        finally:
            server.shutdown()
            thread.join(5)


def test_trial_and_explicit_read_only_opener_reject_redirects(trial):
    cfg, visits, base = trial
    for runtime, redirects in [(True, True), (False, False)]:
        cfg.trial = runtime
        with pytest.raises(urllib.error.HTTPError) as err:
            build_safe_opener(cfg, allow_redirects=redirects).open(base + "/redirect", timeout=3)
        assert err.value.code == 302
        err.value.close()
    assert visits == [("GET", "/redirect", None)] * 2


@pytest.mark.skipif(os.environ.get("OMNICRAWL_BROWSER_TESTS") != "1", reason="requires local Chromium")
def test_read_only_trial_keeps_dynamic_get_and_fences_side_effects(trial):
    cfg, visits, _ = trial
    with Pipeline(cfg) as pipeline:
        result = pipeline.run(run_pdf=False)
        assert result["status"] == "succeeded", visits
        rows = pipeline.state.rows("SELECT data_json FROM records WHERE run_id=?", (result["run_id"],))
        assert [json.loads(r["data_json"])["title"] for r in rows] == ["confirmed"]
    assert visits == [("GET", path, None) for path in ("/robots.txt", "/", "/redirect", "/read")]
    assert not list(cfg.workspace.rglob("*.playwright.json"))
