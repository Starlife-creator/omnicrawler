"""Only the inert, explicitly empty list may forgo its browser navigation."""
from __future__ import annotations

import json
import os
import threading
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from omnicrawler.core.config import load_config, validate_config
from omnicrawler.pipeline import Pipeline

pytestmark = pytest.mark.skipif(os.environ.get("OMNICRAWL_BROWSER_TESTS") != "1", reason="requires local Chromium")


def test_empty_static_list_and_live_placeholders_keep_correct_records(tmp_path):
    data = '<script type="application/ld+json">{"name":"catalog"}</script>' * 3
    empty = ('<!doctype html><html lang="en"><head><meta charset="utf-8">' + data
             + '</head><body><main id="app"><p class="empty">No entries</p></main></body></html>')
    js = """<script>document.querySelector("main").innerHTML="<article><h2>Script</h2></article>"</script>"""
    event = """<body onload="document.querySelector('main').innerHTML='<article><h2>Event</h2></article>'">"""
    pages = {
        "/empty": empty,
        "/dynamic": empty.replace("</body>", js + "</body>"),
        "/event": empty.replace("<body>", event),
        "/full": empty.replace('<p class="empty">No entries</p>', '<article><h2>Static</h2></article>'),
    }
    hits = []

    class Local(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            hits.append((self.path, self.headers.get("Sec-Fetch-Dest", "")))
            if self.path == "/robots.txt":
                body, mime = b"User-agent: *\nAllow: /\n", "text/plain"
            elif self.path in pages:
                body, mime = pages[self.path].encode(), "text/html"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Local) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            root = f"http://127.0.0.1:{server.server_port}"
            task = {
                "project": {"name": "empty-shell", "workspace": str(tmp_path / "work")},
                "source": {"kind": "static_html", "seeds": [root + path for path in pages]},
                "crawl": {"max_depth": 0, "max_pages": 4, "concurrency": 1},
                "http": {"respect_robots": True, "robots_fail_closed": True, "allow_private_network": True,
                         "delay_seconds": 0, "retries": 0},
                "egress": {"allowed_domains": ["127.0.0.1"], "allowed_ports": [server.server_port],
                           "maximum_requests": 16},
                "browser": {"engine": "playwright", "headless": True, "pool_size": 1,
                            "wait_until": "load", "capture_api_responses": False},
                "extract": {"mode": "html", "item_selector": "article",
                            "fields": {"name": {"selector": "h2", "required": True}},
                            "processor_options": {"collection_contract": {"empty_selector": "p.empty"}}},
            }
            path = tmp_path / "task.yaml"
            path.write_text(json.dumps(task), encoding="utf-8")
            config = load_config(path)
            assert not validate_config(config, strict=True)[0]
            with Pipeline(config) as pipe:
                result = pipe.run()
                run = (result["run_id"],)
                records = pipe.state.rows("SELECT data_json FROM records WHERE run_id=?", run)
                responses = pipe.state.rows("SELECT url, status_code FROM responses WHERE run_id=?", run)
                checks = pipe.state.rows("SELECT payload_json FROM stage_checkpoints WHERE run_id=? AND stage='extract'", run)
                decisions = [c for c in pipe.metrics.snapshot()["counters"]
                             if c["name"] == "omnicrawler_browser_decisions_total"]
        finally:
            server.shutdown()
            thread.join(5)

    titles = sorted(json.loads(row["data_json"])["name"] for row in records)
    states = [json.loads(row["payload_json"]).get("collection_state") for row in checks]
    print(json.dumps({"requests": hits, "titles": titles, "states": states, "decisions": decisions,
                      "processed": result["processed"], "failures": result["errors"]}))
    assert result["status"] == "succeeded" and result["processed"] == 4 and result["errors"] == 0
    assert titles == ["Event", "Script", "Static"] and states.count("confirmed_empty") == 1
    assert len(responses) == 4 and {r["url"] for r in responses} == {root + path for path in pages}
    assert all(row["status_code"] == 200 for row in responses)
    assert Counter(url for url, _dest in hits if url in pages) == {
        "/empty": 1, "/dynamic": 2, "/event": 2, "/full": 2,
    }
    assert sum(dest == "document" for _url, dest in hits) == 3
    assert hits.count(("/robots.txt", "")) == 1
    assert any(row["labels"] == {"reason": "confirmed_inert_empty", "action": "keep_http"}
               and row["value"] == 1 for row in decisions)
