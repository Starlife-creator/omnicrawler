"""Single-run semantic replays of the synthetic T2/T3/T6/T9/T11 workloads.

These are local output checks, not throughput comparisons, competitor runs, or
proof that an unconfigured spider or an installed-only plug-in extracts the data.
"""

from __future__ import annotations

import csv
import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

import pytest

from omnicrawler.services.application_service import ApplicationService
from omnicrawler.state import StateStore
from omnicrawler.templates.template_catalog import bundled_template_catalog


def _run(root, config):
    config["project"] = {"name": "audit-replay", "root": ".", "workspace": "work"}
    config["crawl"] = {"max_pages": 1, "max_depth": 0, "concurrency": 1}
    config["outputs"] = {"jsonl": True, "csv": True, "xlsx": False}
    task = root / "task.json"
    task.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
    result = ApplicationService(task).run()
    assert result["status"] == "succeeded" and result["errors"] == 0
    files = result["export"]["files"]
    with StateStore(root / "work/state.sqlite3") as state:
        rows = state.rows("SELECT data_json FROM records WHERE run_id=? ORDER BY rowid", (result["run_id"],))
        stored = [json.loads(row["data_json"]) for row in rows]
    output = [json.loads(line)["data"] for line in Path(files["jsonl"]).read_text("utf-8").splitlines()]
    with Path(files["csv"]).open(encoding="utf-8-sig", newline="") as stream:
        tabular = list(csv.DictReader(stream))
    assert result["records"] == len(stored) == len(output) == len(tabular)
    return stored, output, tabular


@pytest.mark.parametrize(("kind", "count"), [("T02-quotes", 10), ("T06-news", 30)])
def test_fixed_html_list_delivers_every_row_in_source_order(tmp_path, kind, count):
    expected = [(f"{kind} — 引文 {i:02}", f"Author {i % 7}") for i in range(1, count + 1)]
    cards = "".join(f'<article class="card"><h2>{q}</h2><span class="by">{a}</span></article>' for q, a in expected)
    (tmp_path / "list.html").write_text('<!doctype html><meta charset="utf-8">' + cards, encoding="utf-8")
    rows = _run(tmp_path, {
        "source": {"kind": "file", "local_files": ["list.html"]},
        "extract": {"mode": "html", "item_selector": "article.card", "fields": {
            "title": {"selector": "h2", "type": "text"}, "author": {"selector": ".by", "type": "text"},
        }},
    })
    for delivery in rows:
        assert [(r["title"], r["author"]) for r in delivery] == expected


def test_twenty_product_cards_preserve_display_currency_and_normalized_price(tmp_path):
    expected = []
    cards = []
    for i in range(20):
        name = f"Café 台灯 {i:02}"
        number = f"{51 + i}.77"
        display = ("£", "$", "€")[i % 3] + (number.replace(".", ",") if i % 3 == 2 else number)
        cards.append(f'<div class="product-card"><h2 class="product-name">{name}</h2>'
                     f'<span class="price">{display}</span></div>')
        expected.append((name, display, number))
    (tmp_path / "goods.html").write_text('<!doctype html><meta charset="utf-8">' + "".join(cards), encoding="utf-8")
    config = bundled_template_catalog().render("recipes/ecommerce-price-tracker", {"seed_url": "https://example.invalid/"})
    config["source"] = {"kind": "file", "local_files": ["goods.html"]}
    # This fixture is a listing, not one detail record for the entire document.
    config["extract"]["item_selector"] = ".product-card"
    for delivery in _run(tmp_path, config):
        assert [(r["name"], r["price_raw"], r["price"]) for r in delivery] == expected


@contextmanager
def _origin():
    events = []
    items = [{"id": f"sku-{i:02}", "title": f"API 项 {i:02}"} for i in range(10)]
    items[0]["note"] = None
    items[2]["note"] = "明示"

    class Site(BaseHTTPRequestHandler):
        def send_body(self, code, mime, body, *, cookie=False):
            self.send_response(code)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            if cookie:
                self.send_header("Set-Cookie", "replay=fixture-only; Path=/; HttpOnly")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):  # noqa: N802
            data = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            ok = self.path == "/login" and parse_qs(data.decode()) == {"user": ["synthetic"]}
            events.append(("POST", self.path, ok))
            self.send_body(200 if ok else 403, "text/plain", b"fixture", cookie=ok)

        def do_GET(self):  # noqa: N802
            if self.path == "/robots.txt":
                self.send_body(200, "text/plain", b"User-agent: *\nAllow: /\n")
                return
            has_session = self.headers.get("Cookie") == "replay=fixture-only"
            events.append(("GET", self.path, has_session))
            if self.path == "/data" or (self.path == "/protected" and has_session):
                body = json.dumps({"items": items}, ensure_ascii=False).encode()
                self.send_body(200, "application/json; charset=utf-8", body)
            else:
                self.send_body(403, "text/plain", b"denied")

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Site) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", server.server_port, items, events
        finally:
            server.shutdown()
            thread.join(timeout=5)


@pytest.mark.parametrize("signed_in", [False, True], ids=["T11-structured-api", "T09-login-cookie"])
def test_loopback_api_with_optional_protected_session(tmp_path, signed_in):
    with _origin() as (base, port, items, events):
        endpoint = "/protected" if signed_in else "/data"
        source = {"kind": "rest", "seeds": [base + endpoint]}
        if signed_in:
            source["login"] = {"url": base + "/login", "method": "POST", "fields": {"user": "synthetic"}}
        stored, json_rows, table = _run(tmp_path, {
            "source": source,
            "http": {"engine": "urllib", "allow_private_network": True, "respect_robots": True,
                     "delay_seconds": 0, "keep_alive": False, "retries": 0},
            "egress": {"enabled": True, "allowed_schemes": ["http"], "allowed_domains": ["127.0.0.1"],
                       "allowed_ports": [port]},
            "extract": {"mode": "json", "item_path": "$.items[*]",
                        "fields": {"id": "$.id", "title": "$.title", "note": "$.note"}},
        })
    assert events == ([("POST", "/login", True), ("GET", endpoint, True)] if signed_in
                      else [("GET", endpoint, False)])
    for rows in (stored, json_rows):
        assert [(r["id"], r["title"], "note" in r, r.get("note")) for r in rows] == [
            (r["id"], r["title"], "note" in r, r.get("note")) for r in items
        ]
    assert [(r["id"], r["title"], r["note"]) for r in table] == [
        (r["id"], r["title"], r.get("note") or "") for r in items
    ]
