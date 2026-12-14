"""Two real loopback origins: permission to render is not permission to archive."""
from __future__ import annotations

import json
import os
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

from omnicrawler.core.config import load_config, validate_config
from omnicrawler.pipeline import Pipeline


@contextmanager
def _site(handler):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.skipif(os.environ.get("OMNICRAWL_BROWSER_TESTS") != "1", reason="requires local Chromium")
@pytest.mark.parametrize("include_partner", [False, True])
def test_cross_origin_can_render_but_must_opt_in_to_evidence(tmp_path: Path, include_partner: bool):
    visited: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path == "/":
                body = f"""<!doctype html><main></main><script>
                (async () => {{
                  const partner = await (await fetch('{partner}/partner')).json();
                  const local = await (await fetch('/local')).json();
                  if (partner.items.length && local.items.length) {{
                    document.querySelector('main').innerHTML = '<h1>Rendered both</h1>';
                  }}
                }})();
                </script>""".encode()
                typ = "text/html"
            elif self.path in {"/local", "/partner"}:
                visited.append(self.path)
                body = json.dumps({"items": [{"name": "marker-" + self.path[1:]}]}).encode()
                typ = "application/json"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", typ)
            self.send_header("Access-Control-Allow-Origin", home)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with _site(Handler) as a, _site(Handler) as b:
        home, partner = f"http://127.0.0.1:{a}", f"http://127.0.0.1:{b}"
        task = tmp_path / "scope.yaml"
        browser = {
            "engine": "playwright", "pool_size": 1, "wait_until": "domcontentloaded",
            "readiness": {"selector": "h1", "stable_ms": 0, "response_url": partner + "/partner"},
        }
        if include_partner:
            browser["api_capture_origins"] = [partner]
        task.write_text(yaml.safe_dump({
            "project": {"name": "scope", "workspace": "work"},
            "source": {"kind": "browser", "seeds": [home + "/"]},
            "http": {"allow_private_network": True, "respect_robots": False, "delay_seconds": 0, "retries": 0},
            "crawl": {"max_pages": 1, "max_depth": 0, "concurrency": 1, "allow_domains": ["127.0.0.1"]},
            "egress": {"enabled": True, "allowed_schemes": ["http"],
                       "allowed_domains": ["127.0.0.1"], "allowed_ports": [a, b], "audit": True},
            "browser": browser,
            "extract": {"mode": "html"},
            "outputs": {"jsonl": True, "csv": False, "xlsx": False},
        }), encoding="utf8")
        config = load_config(task)
        errors, _ = validate_config(config, strict=True)
        assert not errors
        with Pipeline(config) as pipeline:
            summary = pipeline.run()
            assert summary["status"] == "succeeded"
            rows = pipeline.state.rows("SELECT data_json FROM records WHERE run_id=?", (summary["run_id"],))
            assert len(rows) == 1
            data = json.loads(rows[0]["data_json"])
        assert visited == ["/partner", "/local"]
        assert data["heading"] == "Rendered both"
        expected = {home + "/local"}
        if include_partner:
            expected.add(partner + "/partner")
        (archive,) = (config.workspace / "raw" / "browser_api").glob("*.json")
        archived = json.loads(archive.read_text(encoding="utf8"))
        assert {x["url"] for x in archived} == expected
        assert {x["url"] for x in data["browser_api_responses"]} == expected
        out = config.workspace / "output"
        assert ("marker-partner" in (out / "records.jsonl").read_text(encoding="utf-8-sig")) is include_partner
        discovery = out / "api_discovery"
        (report,) = discovery.glob("*.json")
        endpoints = json.loads(report.read_text(encoding="utf8"))["endpoints"]
        assert {x["sample_url"] for x in endpoints} == expected
        templates = list(discovery.glob("*.yaml"))
        assert len(templates) == len(expected)
        assert {yaml.safe_load(p.read_text(encoding="utf8"))["source"]["seeds"][0] for p in templates} == expected
