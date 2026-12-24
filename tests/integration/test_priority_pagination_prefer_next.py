"""Opt-in Next-chain preference closes tiny zero-yield unlock budgets without changing the default rotation."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yaml

from omnicrawler.core.config import load_config, validate_config
from omnicrawler.core.errors import ConfigParseError
from omnicrawler.pipeline import Pipeline


def _serve():
    pages = {
        "/robots.txt": ("User-agent: *\nAllow: /\n", "text/plain"),
        "/home": (
            "".join(f'<a href="/detail/p{i}">p{i}</a>' for i in range(4))
            + '<a rel="next" href="/next/0">more</a>'
        , "text/html"),
        "/next/0": ('<p>zero</p><a rel="next" href="/next/1">next</a>', "text/html"),
        "/next/1": ('<p>zero</p><a rel="next" href="/detail/hidden">next</a>', "text/html"),
        "/detail/hidden": ("<article><b>H0</b></article><article><b>H1</b></article>", "text/html"),
        **{f"/detail/p{i}": (f"<article><b>P{i}</b></article>", "text/html") for i in range(4)},
    }
    visits = []
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/robots.txt":
                visits.append(self.path)
            body, kind = pages.get(self.path, ("missing", "text/plain"))
            data = body.encode()
            self.send_response(200 if self.path in pages else 404)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        def log_message(self, *_args): pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, visits


def _run(tmp_path, *, prefer):
    server, thread, visits = _serve()
    try:
        port = server.server_port
        raw = {
            "project": {"name": "prefer-next", "workspace": str(tmp_path / "work")},
            "source": {"kind": "crawl", "seeds": [f"http://127.0.0.1:{port}/home"]},
            "crawl": {"strategy": "priority", "focus_keywords": ["/detail/"], "max_pages": 4,
                      "max_requests": 4, "max_depth": 3, "concurrency": 1,
                      "priority_pagination": {"after": 2, "prefer_next": prefer}},
            "http": {"delay_seconds": 0, "respect_robots": True, "allow_private_network": True},
            "egress": {"allowed_domains": ["127.0.0.1"], "allowed_ports": [port]},
            "extract": {"mode": "html", "item_selector": "article", "fields": {"id": {"selector": "b"}}},
            "incremental": {"skip_unchanged": False},
        }
        path = tmp_path / "task.yaml"
        path.parent.mkdir(exist_ok=True)
        path.write_text(yaml.safe_dump(raw), encoding="utf8")
        config = load_config(path)
        assert validate_config(config, strict=True)[0] == []
        with Pipeline(config) as pipeline:
            result = pipeline.run(run_pdf=False)
            records = [json.loads(row["data_json"]).get("id") for row in pipeline.state.rows(
                "SELECT data_json FROM records ORDER BY rowid")]
        return result, visits[:], records
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_prefer_next_claims_zero_yield_chain_for_tiny_budget(tmp_path):
    result, visits, records = _run(tmp_path / "prefer", prefer=True)
    assert result["status"] == "succeeded"
    assert visits == ["/home", "/next/0", "/next/1", "/detail/hidden"]
    assert sorted(records) == ["H0", "H1"]


def test_default_rotation_does_not_claim_next_first(tmp_path):
    result, visits, records = _run(tmp_path / "default", prefer=False)
    assert result["status"] == "succeeded"
    assert visits == ["/home", "/detail/p0", "/detail/p1", "/next/0"]
    assert sorted(records) == ["P0", "P1"]


def test_prefer_next_requires_bool(tmp_path):
    values: tuple[object, ...] = (1, "true", [], {})
    for value in values:
        task = tmp_path / f"bad-{type(value).__name__}.yaml"
        task.write_text(yaml.safe_dump({"source": {"kind": "crawl", "seeds": ["https://example.invalid/"]},
                                        "crawl": {"strategy": "priority", "priority_pagination":
                                                  {"after": 1, "prefer_next": value}}}), encoding="utf8")
        with pytest.raises(ConfigParseError, match="prefer_next"):
            load_config(task)
