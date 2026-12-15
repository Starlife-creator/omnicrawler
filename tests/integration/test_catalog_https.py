"""Anonymous catalog price refresh against a controlled HTTP origin."""
from __future__ import annotations

import json
import socket
from datetime import timedelta
from http.server import BaseHTTPRequestHandler
from typing import Any

import pytest

from omnicrawler.cli import main
from omnicrawler.services import catalog_facts as facts
from omnicrawler.services.catalog_refresh import refresh

from .browser.test_browser_capture_origins import _site
from .test_catalog_facts import _grant, task


@pytest.mark.parametrize("url", [
    "http://catalog.example/p.json", "https://127.0.0.1/p.json", "https://localhost/p.json",
    "https://user@catalog.example/p.json", "https://catalog.example/p.json?sku=1",
    "https://catalog.example/p.json#fragment", "https://catalog.example:444/p.json",
    "https://catalog.example/../p.json", "https://catalog.example/%2f.json",
])
def test_quote_profile_requires_literal_anonymous_url(url):
    with pytest.raises(ValueError):
        facts._https_profile(url)


def test_https_cli_preview_binds_url_and_forbids_overrides(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_: pytest.fail("unexpected resolution"))
    monkeypatch.setattr(socket.socket, "connect", lambda *_: pytest.fail("unexpected connection"))
    a, b, gid, c = _tasks(tmp_path, monkeypatch)
    base = json.loads(c.read_bytes())
    url = "https://catalog.example/prices/sku-58.json"
    profile = facts._https_profile(url)
    config = {**base, **profile}
    c.write_text(json.dumps(config), encoding="utf8")
    (c.parent / "catalog.json").unlink()

    def cli(*extra):
        main(["delivery", "fact-refresh", "-c", str(a), "--target", str(b), "--grant", gid,
              "--quote", str(c), "--price-ttl", "300", *extra])
        return json.loads(capsys.readouterr().out)

    assert cli() == {"status": "unavailable"}
    preview = cli("--public-https")
    assert preview["url"] == url and preview["maximum_requests"] == 2
    overrides: list[tuple[str, dict[str, Any]]] = [
        ("http", {"allow_private_network": True}), ("http", {"verify_tls": False}),
        ("http", {"robots_require_verified_response": False}), ("http", {"max_redirects": 1}),
        ("source", {"headers": {"Authorization": "test"}}), ("session", {"bridge_to_http": True}),
        ("egress", {"maximum_requests": 3}), ("source", {"seeds": [url, url]}),
    ]
    for section, changes in overrides:
        c.write_text(json.dumps({**config, section: {**profile[section], **changes}}), encoding="utf8")
        assert cli("--public-https") == {"status": "unavailable"}
    config.update(facts._https_profile("https://catalog.example/other.json"))
    c.write_text(json.dumps(config), encoding="utf8")
    assert cli("--public-https", "--confirm-public", preview["confirm_sha256"]) == {"status": "unavailable"}
    assert not (c.parent / "work").exists()


def _tasks(tmp_path, monkeypatch):
    a = task(tmp_path / "source", "catalog", {"maker": "Arc", "model": "E3", "price": "100"})
    b = task(tmp_path / "target", "comparison", {})
    gid = _grant(a, b)
    c = task(tmp_path / "quote", "new", {"price": "125"}, run=False)
    now = facts._now()
    monkeypatch.setattr(facts, "_now", lambda: now + timedelta(seconds=61))
    return a, b, gid, c


@pytest.mark.parametrize("mode", ["ok", "denied", "wrong_item", "redirect", "extra_row", "missing_policy"])
def test_public_refresh_loopback(tmp_path, monkeypatch, mode):
    a, b, gid, c = _tasks(tmp_path, monkeypatch)
    item = c.parent / "catalog.json"
    row = json.loads(item.read_bytes())[0]
    item.unlink()
    visits = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            visits.append(self.path)
            assert not self.headers.get("Authorization") and not self.headers.get("Cookie")
            robots = self.path == "/robots.txt"
            code = 200
            if robots:
                body = b"User-agent: *\n" + (b"Disallow: /\n" if mode == "denied" else b"Allow: /\n")
                if mode == "missing_policy":
                    code = 404
            else:
                if mode == "wrong_item":
                    row["sku"] = "other"
                body = json.dumps([row, row] if mode == "extra_row" else [row]).encode()
                if mode == "redirect":
                    code = 302
            self.send_response(code)
            if code == 302:
                self.send_header("Location", "/another")
            self.send_header("Content-Type", "text/plain" if robots else "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with _site(Handler) as port:
        url = f"http://127.0.0.1:{port}/price.json"
        profile = facts._https_profile("https://catalog.example/price.json")
        profile["source"]["seeds"] = [url]
        profile["http"]["allow_private_network"] = True
        profile["egress"].update(allowed_schemes=["http"], allowed_ports=[port], allowed_domains=["127.0.0.1"])
        profile["crawl"]["allow_domains"] = ["127.0.0.1"]
        c.write_text(json.dumps({**json.loads(c.read_bytes()), **profile}), encoding="utf8")
        assert refresh(a, b, gid, c, 300, public_https=True) == {"status": "unavailable"}
        monkeypatch.setattr(facts, "_https_profile", lambda seed: profile if seed == url else {})
        assert refresh(a, b, gid, c, 300) == {"status": "unavailable"}
        preview = refresh(a, b, gid, c, 300, public_https=True)
        assert not visits and preview["url"] == url and not (c.parent / "work").exists()
        result = refresh(a, b, gid, c, 300, public_https=True, confirm=preview["confirm_sha256"])
        assert visits == (["/robots.txt"] if mode in {"denied", "missing_policy"} else ["/robots.txt", "/price.json"])
        if mode == "ok":
            assert result["values"] == {"maker": "Arc", "model": "E3", "price": "125"}
            receipt = json.loads((b.parent / "work" / result["receipt"]).read_bytes())
            assert receipt["approval"]["url"] == url and "values" not in receipt
        else:
            assert result == {"status": "unavailable"}
            assert not list((b.parent / "work").glob("fact-reference-*"))
