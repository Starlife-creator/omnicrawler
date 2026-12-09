"""Opt-in local acceptance for the published WordPress template × JSON Feed exporter.

Set OMNI_TEST_MARKET_ROOT to an official market checkout. The contract was verified
with wordpress-rest 1.2.0 and feed-builder 1.0.2; record the actual signed versions.
No public website, private key, draft package or relaxed plugin sandbox is used.
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit

import pytest

from omnicrawler.plugins.market_client import (
    download_and_verify,
    download_template_and_verify,
    fetch_catalog_verified,
    verify_installed,
    verify_installed_template,
)
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.plugin_application import PluginApplicationService
from omnicrawler.state import StateStore
from omnicrawler.templates.template_catalog import TemplateCatalog

TEMPLATE = "cms/market/wordpress-rest"
EXPORTER = "feed-builder"


@contextmanager
def wordpress_origin(posts: bytes):
    """Serve a synthetic WordPress response and robots.txt only on numeric loopback."""
    requested_posts: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = urlsplit(self.path).path
            if path == "/robots.txt":
                status, mime, data = 200, "text/plain", b"User-agent: *\nAllow: /\n"
            elif path == "/wp-json/wp/v2/posts":
                requested_posts.append(path)
                status, mime, data = 200, "application/json", posts
            else:
                status, mime, data = 404, "text/plain", b"Not a fixture"
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", server.server_port, requested_posts
        finally:
            server.shutdown()
            thread.join(timeout=5)


def test_signed_wordpress_to_json_feed_preserves_html_urls_and_missing_utc(tmp_path, record_property):
    market = os.environ.get("OMNI_TEST_MARKET_ROOT")
    if not market:
        pytest.skip("Set OMNI_TEST_MARKET_ROOT to run the published strict-worker acceptance")
    market = str(Path(market).resolve())
    trust = str(Path(__file__).resolve().parents[3] / "configs/plugin_trust.pub.pem")
    catalog = fetch_catalog_verified(market, trust)
    template_version = next(entry["version"] for entry in catalog["templates"] if entry["id"] == TEMPLATE)
    exporter_version = next(entry["version"] for entry in catalog["plugins"] if entry["id"] == EXPORTER)

    templates = tmp_path / "templates_installed"
    installed = download_template_and_verify(TEMPLATE, market, templates, trust)
    ok, why = verify_installed_template(templates, TEMPLATE, trust)
    assert ok, why
    renderer = TemplateCatalog(installed.parent)
    assert renderer.get(TEMPLATE).metadata.version == template_version
    plugins = tmp_path / "plugins_installed"
    download_and_verify(EXPORTER, market, plugins, trust)
    ok, why = verify_installed(plugins, EXPORTER, trust)
    assert ok, why
    service = PluginApplicationService(plugins, trust)
    approved = service.authorize_activation(service.preview_activation(EXPORTER))
    assert approved.version == exporter_version
    assert set(approved.permissions) == {"records:read", "artifacts:write"}
    record_property("template_version", template_version)
    record_property("exporter_version", exporter_version)

    # Fixed business truth from the signed WordPress sample, not a reconstructed Feed.
    body = (installed.parent / "sample/body.txt").read_bytes()
    with wordpress_origin(body) as (origin, port, seen):
        config = renderer.render(TEMPLATE, {"site_url": origin, "end_page": 1}, strict=True)
        config["project"]["workspace"] = str(tmp_path / "work")
        config["crawl"]["allow_domains"] = ["127.0.0.1"]
        config["http"].update(delay_seconds=0, allow_private_network=True, respect_robots=True)
        config["egress"] = {"enabled": True, "allowed_schemes": ["http"],
                            "allowed_domains": ["127.0.0.1"], "allowed_ports": [port]}
        config["plugins"] = service.enable_project_plugin({
            "signature_policy": "strict", "trust_public_key": trust,
            "paths": ["plugins_installed/"],
        }, approved)
        config["outputs"].update(plugin_exporters=[EXPORTER], exporter_options={
            EXPORTER: {"format": "json", "channel": {"title": "Fixture articles"}, "name": "articles.feed.json"},
        })
        task = tmp_path / "task.json"
        task.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
        result = ApplicationService(task).run()
    assert seen, "No WordPress request reached the local fixture"
    assert (result["status"], result["records"], result["errors"]) == ("succeeded", 2, 0)
    with StateStore(tmp_path / "work/state.sqlite3") as state:
        rows = state.rows("SELECT data_json FROM records WHERE run_id=? ORDER BY rowid", (result["run_id"],))
        sql_titles = [json.loads(row["data_json"])["title"] for row in rows]
    out = tmp_path / "work/output"
    jl_titles = [json.loads(line)["data"]["title"] for line in (out / "records.jsonl").read_text("utf-8").splitlines()]
    with (out / "records.csv").open(encoding="utf-8-sig", newline="") as source:
        csv_titles = [row["title"] for row in csv.DictReader(source)]
    assert sql_titles == jl_titles == csv_titles == ["A", "B"]

    artifact, = out.rglob("articles.feed.json")
    receipt = result["export"]["plugin_exporters"][EXPORTER]
    assert receipt["count"] == 2
    assert receipt["artifact"]["sha256"] == hashlib.sha256(artifact.read_bytes()).hexdigest()
    first, second = json.loads(artifact.read_bytes())["items"]
    assert [(item["url"], item["content_html"]) for item in (first, second)] == [
        ("https://example.test/a", "<p>A</p>"), ("https://example.test/b", "<p>B</p>"),
    ]
    assert first["date_published"] == "2026-01-01T02:00:00Z"
    assert "date_published" not in second
