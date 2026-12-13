from __future__ import annotations

import json
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import yaml

from omnicrawler.core.config import load_config
from omnicrawler.extraction import html_tools
from omnicrawler.pipeline import Pipeline

_PAGES = {"/one": "<table><tr><th>name</th></tr><tr><td>one</td></tr></table><a href='/two'>two</a>",
          "/two": "<table><tr><th>name</th></tr><tr><td>two</td></tr></table>"}


def test_table_and_links_use_one_tree_per_real_response(tmp_path: Path, monkeypatch):
    visits = []

    class Server(BaseHTTPRequestHandler):
        def do_GET(self):
            visits.append(self.path)
            text = "User-agent: *\nAllow: /\n" if self.path == "/robots.txt" else _PAGES[self.path]
            content = text.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain" if self.path == "/robots.txt" else "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def log_message(self, *_args):
            return

    with ThreadingHTTPServer(("127.0.0.1", 0), Server) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_port
            raw = {"project": {"name": "table-parse", "workspace": str(tmp_path / "work")},
                   "source": {"kind": "crawl", "seeds": [f"http://127.0.0.1:{port}/one"]},
                   "extract": {"mode": "table"}, "http": {"delay_seconds": 0, "allow_private_network": True},
                   "egress": {"allowed_domains": ["127.0.0.1"], "allowed_ports": [port]},
                   "crawl": {"max_pages": 2, "max_depth": 1, "concurrency": 1}}
            path = tmp_path / "task.yaml"
            path.write_text(yaml.safe_dump(raw), encoding="utf-8")
            config = load_config(path)
            parse = html_tools.parse_html
            calls = Counter()

            def counted(text):
                calls[text] += 1
                return parse(text)

            html_tools.clear_shared_document()
            monkeypatch.setattr(html_tools, "parse_html", counted)
            with Pipeline(config) as pipeline:
                result = pipeline.run()
        finally:
            server.shutdown()
            thread.join(timeout=5)

    assert result["status"] == "succeeded" and visits == ["/robots.txt", "/one", "/two"]
    rows = [json.loads(line) for line in (config.workspace / "output" / "records.jsonl").read_bytes().splitlines()]
    assert [row["data"]["name"] for row in rows] == ["one", "two"]
    assert calls[_PAGES["/one"]] == calls[_PAGES["/two"]] == 1


def test_response_scope_embedded_pipeline_projects_ten_views_once(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from contextvars import copy_context
    from threading import Barrier

    from omnicrawler.core.config import AppConfig
    from omnicrawler.core.models import ProcessResult
    from omnicrawler.extraction.extractors import HTMLProcessor

    # Local embedding fixture, not an external plugin. The default run is sequential.
    page = tmp_path / "items.html"
    html = "".join(f'<article id="group{i}"><b>item-{i}</b></article>' for i in range(10))
    html += "<section><span>plain text</span></section>" * 1200
    page.write_text(html, encoding="utf8")
    path = tmp_path / "task.yaml"
    path.write_text(json.dumps({
        "project": {"name": "local-views", "workspace": "work"},
        "source": {"kind": "file", "local_files": [page.name]},
        "extract": {"mode": "local-projections"},
        "outputs": {"jsonl": True, "xlsx": False, "csv": False, "verify_jsonl": True},
    }), encoding="utf8")
    config = load_config(path)
    views = []
    for i in range(10):
        raw = dict(config.raw, extract={"mode": "html", "item_selector": f"article#group{i}",
                                       "fields": {"name": {"selector": "b"}}})
        views.append(HTMLProcessor(AppConfig(path, tmp_path, raw, config.workspace)))

    class LocalViews:
        def process(self, result):
            gate = Barrier(len(views))

            def read(view):
                gate.wait(timeout=10)
                return view.process(result).records

            with ThreadPoolExecutor(max_workers=len(views)) as pool:
                work = [pool.submit(copy_context().run, read, view) for view in views]
                return ProcessResult(records=[row for future in work for row in future.result(timeout=15)])

    parse = html_tools.parse_html
    calls = []

    def counted(text):
        import time

        calls.append(None)
        time.sleep(0.025)  # Let the other projections subscribe; no timing assertions.
        return parse(text)

    monkeypatch.setattr(html_tools, "parse_html", counted)
    with Pipeline(config) as pipeline:
        pipeline.registry.register_processor("local-projections", lambda *_: LocalViews())
        report = pipeline.run()
    assert report["status"] == "succeeded" and report["responses"] == 1
    saved = json.loads((config.workspace / "output/summary.json").read_text(encoding="utf8"))
    assert saved["delivery"]["jsonl_readback"] == {"status": "matched", "records": 10}
    rows = [json.loads(line) for line in (config.workspace / "output/records.jsonl").read_bytes().splitlines()]
    assert [row["data"]["name"] for row in rows] == [f"item-{i}" for i in range(10)]
    assert all(row["evidence"]["name"]["source_url"] == page.as_uri() for row in rows)
    assert len(calls) == 1
