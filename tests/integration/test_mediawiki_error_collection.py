"""Only explicitly selected MediaWiki API errors invalidate category collection evidence."""
from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest

from omnicrawler.core.config import AppConfig
from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.extraction.extractors import JSONProcessor
from omnicrawler.review.run_compare import compare_runs
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.state import StateStore

_EXTRACT = {
    "mode": "json",
    "item_path": "query.categorymembers[*]",
    "processor_options": {"collection_contract": {"object_array": True}},
    "fields": {"page_id": {"path": "pageid", "required": True}, "title": {"path": "title", "required": True}},
}
_ROW = {"pageid": 3, "title": "Fixture three"}
_REMOTE_TEXT = "arbitrary remote detail that must not be echoed"
_OLD = {"code": "badtitle", "info": _REMOTE_TEXT}
_NEW = [{"code": "maxlag", "text": _REMOTE_TEXT}]


def _process(root, kind, payload):
    raw = {"source": {"kind": kind}, "extract": _EXTRACT}
    cfg = AppConfig(root / "task.yaml", root, raw, root)
    url = "https://wiki.example.invalid/w/api.php"
    response = FetchResult(CrawlRequest(url), url, 200, {"content-type": "application/json"},
                           json.dumps(payload).encode(), 0)
    return JSONProcessor(cfg).process(response)


@pytest.mark.parametrize("envelope", [{"error": _OLD}, {"errors": _NEW}])
@pytest.mark.parametrize("rows", [[], [_ROW]])
def test_only_explicit_mediawiki_treats_error_envelopes_as_fatal(tmp_path, envelope, rows):
    payload = {**envelope, "query": {"categorymembers": rows}}
    with pytest.raises(ValueError, match="MediaWiki API") as failure:
        _process(tmp_path, "site_mediawiki", payload)
    assert _REMOTE_TEXT not in str(failure.value)
    ordinary = _process(tmp_path, "rest", payload)
    assert len(ordinary.records) == len(rows) and ordinary.confirmed_empty == (not rows)


@pytest.mark.parametrize("envelope", [{"warnings": {"main": {"warnings": "compatibility notice"}}},
                                      {"error": {}, "errors": []}])
def test_warnings_or_empty_error_members_do_not_invalidate_valid_mediawiki_data(tmp_path, envelope):
    assert _process(tmp_path, "site_mediawiki", {**envelope, "query": {"categorymembers": []}}).confirmed_empty
    row = {**_ROW, "error": _OLD}
    assert len(_process(tmp_path, "site_mediawiki", {**envelope, "query": {"categorymembers": [row]}}).records) == 1


@pytest.mark.parametrize("after,ok", [
    ({"query": {"categorymembers": []}}, True),
    ({"error": _OLD, "query": {"categorymembers": []}}, False),
    ({"errors": _NEW, "query": {"categorymembers": [_ROW]}}, False),
])
def test_error_never_confirms_removal_or_delivers_partial_members(tmp_path: Path, after, ok):
    fixture = {"body": {"query": {"categorymembers": [
        {"pageid": 1, "title": "Fixture one"}, {"pageid": 2, "title": "Fixture two"},
    ]}}}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            robots = self.path == "/robots.txt"
            body = b"User-agent: *\nAllow: /\n" if robots else json.dumps(fixture["body"]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain" if robots else "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            port = server.server_port
            config = tmp_path / "wiki.yaml"
            config.write_text(json.dumps({
                "project": {"name": "wiki-error-fixture", "root": ".", "workspace": "work"},
                "source": {"kind": "site_mediawiki", "seeds": [f"http://127.0.0.1:{port}/w/api.php"],
                           "params": {"action": "query", "list": "categorymembers"}},
                "http": {"respect_robots": True, "allow_private_network": True, "delay_seconds": 0},
                "egress": {"enabled": True, "allowed_schemes": ["http"], "allowed_domains": ["127.0.0.1"],
                           "allowed_ports": [port]},
                "crawl": {"max_pages": 2, "concurrency": 1, "allow_domains": ["127.0.0.1"]},
                "extract": _EXTRACT,
                "updates": {"enabled": True, "revisit_completed": True, "identity_fields": ["page_id"]},
                "outputs": {"jsonl": True, "csv": False, "xlsx": False},
            }), encoding="utf-8")
            service = ApplicationService(config)
            first = service.run()
            assert (first["status"], first["records"]) == ("succeeded", 2)
            fixture["body"] = after
            second = service.run()
        finally:
            server.shutdown()
            thread.join(timeout=3)
    assert (second["status"], second["records"], second["errors"]) == (
        "succeeded" if ok else "failed", 0, 0 if ok else 1,
    )
    with StateStore(tmp_path / "work/state.sqlite3") as state:
        result = compare_runs(state, first["run_id"], second["run_id"])
    assert (result["removed"], result["possibly_removed"]) == ((2, 0) if ok else (0, 2))
