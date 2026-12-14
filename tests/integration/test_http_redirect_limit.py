"""Formal HTTP runs on the existing loopback fixture, no browser or external site."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

from omnicrawler.core.config import load_config, validate_config
from omnicrawler.core.errors import ConfigParseError
from omnicrawler.services.application_service import ApplicationService

from .browser.test_browser_capture_origins import _site

_BODY = b'{"items":[{"id":"ok"}]}'


def _run(root: Path, mode: str, *, limit: int | float | str | None = 0, code: int = 302,
         verified: bool | None = None, policy: bytes | None = None, mime: str = "text/plain",
         status: int = 200, extra: tuple[str, str] | None = None):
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
            if mode == "changed" and visits.count("/robots.txt") > 1:
                rules = b"Disallow: /"
            body = b"User-agent: *\n" + rules + b"\n" if robots else _BODY
            if robots and policy is not None:
                body = policy
            self.send_response(status if robots else 200)
            self.send_header("Content-Type", mime if robots else "application/json")
            if robots and extra:
                self.send_header(*extra)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: object) -> None:
            pass

    with _site(Handler) as port:
        origin = f"http://127.0.0.1:{port}"
        seeds = [origin + "/items"]
        if mode == "changed":
            seeds.append(origin + "/items-two")
        task = root / "task.yaml"
        task.write_text(json.dumps({
            "project": {"name": "redirect-limit", "workspace": str(root / "work")},
            "source": {"kind": "rest", "seeds": seeds},
            **({"session": {"bridge_to_http": False}} if verified else {}),
            "http": {"engine": "urllib", "auto_browser_fallback": False, "allow_private_network": True,
                     "respect_robots": True, "robots_fail_closed": True, "delay_seconds": 0, "retries": 0,
                     **({} if verified is None else {"robots_require_verified_response": verified}),
                     **({} if limit is None else {"max_redirects": limit})},
            "egress": {"enabled": True, "allowed_schemes": ["http"], "allowed_domains": ["127.0.0.1"],
                       "allowed_ports": [port], "maximum_requests": 1 if mode == "budget" else 4},
            "crawl": {"max_depth": 0, "max_pages": len(seeds), "concurrency": 1, "allow_domains": ["127.0.0.1"],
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


@pytest.mark.parametrize("case", [
    *[{"status": code} for code in (202, 204, 206, 304, 401, 403, 404, 410, 429, 503)],
    {"mime": "text/html"}, {"mime": "text/plain; charset=latin-1"},
    {"extra": ("Content-Length", "11")}, {"extra": ("Content-Type", "text/plain")}, {"extra": ("Content-Range", "bytes 0-20/50")},
    {"extra": ("WWW-Authenticate", "Basic")}, {"extra": ("Content-Encoding", "gzip")},
    {"policy": b""}, {"policy": b"Please verify your browser."}, {"policy": b"<html>Check</html>"},
    {"policy": b"User-agent: *\nAllow: /\n\xff"}, {"policy": b"User-agent: *\nAllow: /\nCheck"},
    {"policy": b"User-agent: *\nAllow: /\n\nDisallow: /items"},
    {"policy": b"User-agent: other\nAllow: /"}, {"policy": b"User-agent: *\nDisallow: /a*"},
    {"policy": b"User-agent: *\nAllow: /\nUser-agent: another\nDisallow: /"},
])
def test_verified_robots_stops_unverified_responses_before_body(tmp_path, case):
    visits, status, rows, _ = _run(tmp_path, "direct", verified=True, **case)
    assert visits == ["/robots.txt"]
    assert status != "succeeded" and not rows


@pytest.mark.parametrize("mode", ["robots", "deny", "budget", "scope"])
def test_verified_robots_does_not_grant_access(tmp_path, mode):
    visits, status, rows, _ = _run(tmp_path, mode, verified=True)
    assert visits == ([] if mode == "scope" else ["/robots.txt"])
    assert status != "succeeded" and not rows


@pytest.mark.parametrize("verified", [None, False, True])
def test_verified_robots_opt_in_preserves_successful_receipt(tmp_path, verified):
    visits, status, rows, _ = _run(tmp_path, "direct", verified=verified,
                                  policy=b"# public\r\nUser-agent: *\r\nDisallow: /other/\r\nAllow: /\r\n",
                                  mime="text/plain; charset=UTF-8", status=200 if verified else 404)
    assert visits == ["/robots.txt", "/items"] and status == "succeeded"
    assert rows[0][3] == hashlib.sha256(_BODY).hexdigest() and Path(rows[0][4]).read_bytes() == _BODY
    assert validate_config(load_config(tmp_path / "task.yaml"), strict=True)[0] == []


@pytest.mark.parametrize("override", [
    {"robots_require_verified_response": invalid} for invalid in (0, 1, "false", "true", None)
] + [{"max_redirects": 1}, {"max_redirects": False}, {"robots_fail_closed": False}, {"respect_robots": False},
     {"auto_browser_fallback": True}, {"engine": "httpx_async"}, {"headers": {"X-Test": "example"}},
     {"verify_tls": False}, {"resolve_dns": False}, {"dns_fail_closed": False}])
def test_verified_robots_incompatible_configuration_is_rejected(tmp_path, override):
    task = tmp_path / "bad.yaml"
    task.write_text(json.dumps({
        "source": {"kind": "rest", "seeds": ["https://example.invalid/items"]},
        "session": {"bridge_to_http": False},
        "http": {"robots_require_verified_response": True, "max_redirects": 0, "retries": 0,
                 "auto_browser_fallback": False, **override},
    }), encoding="utf-8")
    with pytest.raises(ConfigParseError, match="robots_require_verified_response"):
        load_config(task)


@pytest.mark.parametrize("section,overrides", [
    ("egress", {"enabled": False}), ("egress", {"enabled": 1}),
    ("egress", {"credential_domains": ["example.invalid"]}),
    ("session", {"persist_cookies": True}), ("session", {"bridge_to_http": True}),
    ("source", {"payload": {}}), ("source", {"payload": ""}), ("source", {"payload": False}),
    ("source", {"headers": {"Cookie": "test"}}), ("http", {"headers": {"Authorization": "test"}}),
    ("auth", {"options": {"example": True}}), ("auth", {"provider": "example"}),
    ("source", {"login": {"method": "POST"}}), ("source", {"params": {"example": "value"}}),
    ("source", {"seeds": ["https://example@example.invalid/items"]}),
    ("source", {"seeds": ["https://example.invalid/items?example=1"]}),
    ("browser", {"persist_profile": True}), ("http", {"keep_alive": True}),
    ("http", {"tls_insecure_domains": ["example.invalid"]}), ("http", {"retries": 2}),
])
def test_verified_robots_requires_plain_get_before_transport(tmp_path, section, overrides, monkeypatch):
    def unexpected(*_args, **_kwargs):
        pytest.fail("configuration may not contact any host")

    monkeypatch.setattr("socket.getaddrinfo", unexpected)
    monkeypatch.setattr("socket.create_connection", unexpected)
    task = tmp_path / "bad.yaml"
    config: dict[str, dict[str, object]] = {
        "source": {"kind": "rest", "seeds": ["https://example.invalid/items"]},
        "http": {"robots_require_verified_response": True, "max_redirects": 0,
                 "retries": 0, "auto_browser_fallback": False},
        "session": {"bridge_to_http": False},
    }
    task.write_text(json.dumps(config), encoding="utf-8")
    assert not validate_config(load_config(task), strict=True)[0]
    config.setdefault(section, {}).update(overrides)
    task.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(ConfigParseError, match="robots_require_verified_response"):
        load_config(task)


def test_verified_robots_checks_each_seed_without_reusing_a_permission(tmp_path):
    visits, status, rows, _ = _run(tmp_path, "changed", verified=True, extra=("Cache-Control", "no-store"))
    assert visits[::2] == ["/robots.txt", "/robots.txt"] and len(visits) == 3
    assert visits[1] in {"/items", "/items-two"} and status != "succeeded"
    assert len(rows) == 1 and rows[0][3] == hashlib.sha256(_BODY).hexdigest()
    assert Path(rows[0][4]).read_bytes() == _BODY
