"""Formal HTTP runs on the existing loopback fixture, no browser or external site."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

from omnicrawler.services.application_service import ApplicationService

from .browser.test_browser_capture_origins import _site

_BODY = b'{"items":[{"id":"ok"}]}'


def _run(root: Path, mode: str, *, limit: int | float | str | None = 0, code: int = 302):
    visits: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            visits.append(self.path)
            if ((self.path == "/robots.txt" and mode in {"robots", "both"})
                    or (self.path == "/items" and mode in {"body", "both"})):
                self.send_response(code)
                self.send_header("Location", "/final" + self.path)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            robots = self.path in {"/robots.txt", "/final/robots.txt"}
            rules = b"Disallow: /items" if mode == "deny" else b"Allow: /"
            body = b"User-agent: *\n" + rules + b"\n" if robots else _BODY
            self.send_response(200)
            self.send_header("Content-Type", "text/plain" if robots else "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: object) -> None:
            pass

    with _site(Handler) as port:
        origin = f"http://127.0.0.1:{port}"
        task = root / "task.yaml"
        task.write_text(json.dumps({
            "project": {"name": "redirect-limit", "workspace": str(root / "work")},
            "source": {"kind": "rest", "seeds": [origin + "/items"]},
            "http": {"engine": "urllib", "auto_browser_fallback": False, "allow_private_network": True,
                     "respect_robots": True, "robots_fail_closed": True, "delay_seconds": 0, "retries": 0,
                     **({} if limit is None else {"max_redirects": limit})},
            "egress": {"enabled": True, "allowed_schemes": ["http"], "allowed_domains": ["127.0.0.1"],
                       "allowed_ports": [port], "maximum_requests": 1 if mode == "budget" else 4},
            "crawl": {"max_depth": 0, "max_pages": 1, "concurrency": 1, "allow_domains": ["127.0.0.1"],
                      "deny_patterns": ["/items$"] if mode == "scope" else []},
            "extract": {"mode": "json", "item_path": "$.items[*]", "fields": {"id": {"path": "id"}}},
            "incremental": {"archive_raw": True},
            "outputs": {"jsonl": True, "csv": False, "xlsx": False},
        }), encoding="utf-8")
        result = ApplicationService(task).run()
    database = root / "work" / "state.sqlite3"
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        rows = db.execute(
            "SELECT url,final_url,status_code,content_sha256,raw_path FROM responses WHERE run_id=?",
            (result["run_id"],),
        ).fetchall()
    return visits, result["status"], rows, origin


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("mode", ["robots", "body"])
def test_zero_stops_at_first_redirect(tmp_path, code, mode):
    visits, status, rows, _ = _run(tmp_path, mode, code=code)
    assert visits == (["/robots.txt"] if mode == "robots" else ["/robots.txt", "/items"])
    assert status != "succeeded"
    assert rows == []


@pytest.mark.parametrize("mode", ["scope", "deny", "budget"])
def test_zero_still_requires_scope_robots_and_request_budget(tmp_path, mode):
    visits, status, rows, _ = _run(tmp_path, mode)
    assert visits == ([] if mode == "scope" else ["/robots.txt"])
    assert status != "succeeded"
    assert rows == []


@pytest.mark.parametrize("limit", [0, None, 1])
def test_direct_zero_and_permitted_redirects_keep_original_receipts(tmp_path, limit):
    visits, status, rows, origin = _run(tmp_path, "direct" if limit == 0 else "both", limit=limit)
    assert visits == (["/robots.txt", "/items"] if limit == 0 else
                      ["/robots.txt", "/final/robots.txt", "/items", "/final/items"])
    assert status == "succeeded"
    (requested, final, code, digest, path), = rows
    assert requested == origin + "/items"
    assert final == origin + ("/items" if limit == 0 else "/final/items")
    assert code == 200 and digest == hashlib.sha256(_BODY).hexdigest()
    assert Path(path).parent == tmp_path / "work" / "raw"
    assert Path(path).read_bytes() == _BODY


@pytest.mark.parametrize("value", [False, "0", 0.0, 0.7, -0.8])
def test_legacy_noninteger_limits_do_not_select_literal_zero(tmp_path, value):
    # Compatibility only: these are not documented alternatives to an integer limit.
    visits, status, _, _ = _run(tmp_path, "both", limit=value)
    assert visits == ["/robots.txt", "/final/robots.txt", "/items", "/final/items"]
    assert status == "succeeded"
