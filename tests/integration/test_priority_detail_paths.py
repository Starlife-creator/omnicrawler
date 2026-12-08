"""A fixed local graph: compare useful business output, not just pages processed."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import yaml

from omnicrawler.core.config import load_config, validate_config
from omnicrawler.core.errors import ConfigParseError
from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.pipeline import Pipeline
from omnicrawler.sources.sources import GenericSource

GRAPH = json.loads((Path(__file__).resolve().parents[1] / "fixtures/priority_detail_paths.json").read_text(encoding="utf8"))


def _html(path):
    if path in {"/catalog/1", "/catalog/2"}:
        listing = GRAPH["list_" + path[-1]]
        links = [f'<a class="eligible" href="/guide/{n}">Book</a>' for n in range(listing["utility_links"])]
        lo, hi = listing["distinct_skus"]
        links += [f'<a class="eligible" href="/books/{n}">Book</a>' for n in range(lo, hi + 1)]
        if "next" in listing:
            links.append(f'<a class="eligible" href="{listing["next"]}" rel="next">Book</a>')
        # A policy filter and a user follow filter both reject an apparent detail.
        links += ['<a class="eligible" href="/books/out-of-scope">Book</a>',
                  '<a href="/books/not-followed">Book</a>']
        return "".join(links)
    if path == "/robot-check":
        return '<a class="eligible" href="/books/robots-denied">Book</a>'
    if path.startswith("/books/") and path.split("/")[-1].isdecimal():
        return f'<article><span class="sku">SKU-{int(path.split("/")[-1]):03d}</span></article>'
    return "<p>Utility page, no business record.</p>"


@pytest.fixture
def catalogue():
    visits = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            visits.append(self.path)
            if self.path == "/robots.txt":
                data = b"User-agent: *\nAllow: /\nDisallow: /books/robots-denied\n"
                kind = "text/plain"
            else:
                data = _html(self.path).encode()
                kind = "text/html; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", visits
        finally:
            server.shutdown()
            thread.join(timeout=5)


def _task(directory, base, options, *, entry="/catalog/1"):
    raw = {
        "project": {"name": "detail-path-budget", "workspace": str(directory / "workspace")},
        "source": {"kind": "crawl", "seeds": [base + entry], "follow_xpath": "//a[@class='eligible']/@href"},
        "crawl": {"max_pages": GRAPH["page_budget"], "max_requests": GRAPH["request_budget"],
                  "max_depth": 2, "concurrency": 1, "same_host": True, "focus_keywords": ["book"],
                  "deny_patterns": ["/books/out-of-scope"], **options},
        "http": {"delay_seconds": 0, "respect_robots": True, "allow_private_network": True},
        "egress": {"allowed_domains": ["127.0.0.1"], "allowed_ports": [urlsplit(base).port]},
        "extract": {"mode": "html", "item_selector": "article", "fields": {"sku": {"selector": ".sku"}}},
        "incremental": {"skip_unchanged": False},
    }
    directory.mkdir(exist_ok=True)
    task = directory / "task.yaml"
    task.write_text(yaml.safe_dump(raw), encoding="utf8")
    cfg = load_config(task)
    assert validate_config(cfg, strict=True)[0] == []
    return cfg


def test_three_runs_same_60_page_and_request_budgets(tmp_path, catalogue):
    base, visits = catalogue
    rotation = {"after": GRAPH["next_after"]}
    modes = {
        "bfs": {"strategy": "bfs"},
        "legacy_fair": {"strategy": "priority", "priority_pagination": rotation},
        "detail_fair": {"strategy": "priority", "priority_pagination": rotation,
                        "priority_detail_paths": [GRAPH["detail_path"]]},
    }
    outcomes = {}
    for name, opts in modes.items():
        cfg = _task(tmp_path / name, base, opts)
        visits.clear()
        with Pipeline(cfg) as pipeline:
            # Identical *real* robots preflight for all arms. One infrastructure
            # GET is outside the measured 60; no permission checks are disabled.
            assert not pipeline.robots.allowed(base + "/books/robots-denied")
            assert visits == ["/robots.txt"]
            result = pipeline.run(run_pdf=False)
            fetched = visits[1:]
            assert result["status"] == "succeeded" and result["processed"] == len(fetched) == len(set(fetched)) == 60
            states = pipeline.state.stats()["frontier"]
            assert states["done"] == 60 and states.get("in_progress", 0) == 0
            assert not {"/books/out-of-scope", "/books/not-followed", "/books/robots-denied"}.intersection(fetched)
            assert not pipeline.state.rows("SELECT 1 FROM frontier WHERE depth > 2 OR url LIKE '%/out-of-scope' OR url LIKE '%/not-followed'")
            visited_skus = {f"SKU-{int(path.rsplit('/', 1)[1]):03d}" for path in fetched if path.startswith("/books/")}
            rows = [json.loads(line) for line in (cfg.workspace / "output/records.jsonl").read_text(encoding="utf8").splitlines()]
            exported = {row["data"]["sku"] for row in rows}
            assert len(rows) == len(exported) and exported == visited_skus
            outcomes[name] = (len(exported), pipeline.state.pending_count(), "/catalog/2" in fetched)
    # Synthetic fixture results only, not throughput or a real site forecast.
    assert outcomes == {"bfs": (7, 1, False), "legacy_fair": (6, 71, True), "detail_fair": (58, 71, True)}


def test_hint_does_not_admit_robots_denied_detail(tmp_path, catalogue):
    base, visits = catalogue
    cfg = _task(tmp_path, base, {"strategy": "priority", "priority_detail_paths": ["/books/"]}, entry="/robot-check")
    with Pipeline(cfg) as pipeline:
        pipeline.run(run_pdf=False)
        row = pipeline.state.rows("SELECT status FROM frontier WHERE url=?", (base + "/books/robots-denied",))
        assert row[0]["status"] == "blocked"
    assert "/robots.txt" in visits and "/books/robots-denied" not in visits


@pytest.mark.parametrize("strategy,hints", [
    ("priority", "/books"), ("bfs", ["/books"]), ("priority", ["/"]),
    ("priority", ["https://example.invalid/books"]), ("priority", ["//host/path"]),
    ("priority", ["/books?x=1"]), ("priority", ["/books/*"]), ("priority", ["/books/../index"]),
    ("priority", [False]), ("priority", ["/" + "a" * 256]), ("priority", ["/ok"] * 33),
])
def test_detail_path_rejects_ambiguous_or_inapplicable_configuration(tmp_path, strategy, hints):
    task = tmp_path / "task.yaml"
    task.write_text(yaml.safe_dump({"source": {"seeds": ["https://example.invalid/"]},
                                    "crawl": {"strategy": strategy, "priority_detail_paths": hints}}), encoding="utf8")
    with pytest.raises(ConfigParseError, match="priority_detail_paths"):
        load_config(task)


def test_priority_matches_exact_literal_segment_not_query_host_case_or_asset(tmp_path, catalogue):
    base, _ = catalogue
    cfg = _task(tmp_path, base, {"strategy": "priority", "priority_detail_paths": ["/books/", "/books/series"]})
    source = GenericSource(cfg)
    parent = CrawlRequest(base + "/catalog/1")
    result = FetchResult(parent, parent.url, 200, {}, b"", 0.0)
    def rank(url, *, html_page=True, kind="page"):
        return source._child(result, url, kind, "Book", html_page=html_page).priority
    assert rank(base + "/books") == rank(base + "/books/series/7") == 3
    assert rank(base + "/bookstore") == rank(base + "/BOOKS/7") == rank(base + "/index?next=/books/7") == 1
    assert rank("https://books.example.invalid/index") == rank(base + "/books/spec.pdf", kind="asset", html_page=False) == 1
