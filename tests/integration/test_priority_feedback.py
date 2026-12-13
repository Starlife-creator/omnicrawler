"""#51: only favor an accepted detail's explicitly permitted neighbors, under fixed budgets."""
from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest
import yaml

from omnicrawler.core.config import load_config, validate_config
from omnicrawler.core.errors import ConfigParseError
from omnicrawler.pipeline import Pipeline

_ROOT = '<a href="/lot/a">A</a><a href="/docs/other">read first</a>'
_ITEM = '<article><b>A</b></article><a href="/lot/b">B</a>'
_ALLOW = "User-agent: *\nAllow: /\n"


@pytest.fixture
def site():
    visits = []
    pages = {"/robots.txt": _ALLOW, "/": _ROOT, "/lot/a": _ITEM,
             "/lot/b": "<article><b>B</b></article>", "/docs/other": "<p>notes</p>"}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            visits.append(self.path)
            body = pages.get(self.path, "not found").encode()
            self.send_response(200 if self.path in pages else 404)
            self.send_header("Content-Type", "text/plain" if self.path == "/robots.txt" else "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            yield server.server_port, pages, visits
        finally:
            server.shutdown()
            thread.join(5)


def _raw(root, port):
    return {
        "project": {"name": "tie", "workspace": str(root / "workspace")},
        "source": {"kind": "crawl", "seeds": [f"http://127.0.0.1:{port}/"]},
        "crawl": {"strategy": "priority", "max_pages": 3, "max_requests": 3, "max_depth": 2,
                  "concurrency": 1, "per_domain_concurrency": 1,
                  "priority_detail_paths": ["/lot", "/docs"], "priority_feedback": True},
        "http": {"respect_robots": True, "allow_private_network": True, "delay_seconds": 0},
        "egress": {"allowed_domains": ["127.0.0.1"], "allowed_ports": [port], "maximum_requests": 4},
        "extract": {"mode": "html", "item_selector": "article", "deduplicate_by": ["sku"],
                    "fields": {"sku": {"selector": "b", "required": True}}},
    }


def _run(root, site, *, crawl=None, expire=False, source=None, selection=None, extract=None,
         blocked=False, revoke=False, out_of_scope=False):
    port, pages, visits = site
    visits.clear()
    raw = _raw(root, port)
    raw["crawl"].update(crawl or {})
    raw["source"].update(source or {})
    if expire:
        raw["egress"]["maximum_requests"] = 5
    raw["extract"].update(extract or {})
    if selection:
        raw["selection"] = selection
    root.mkdir(exist_ok=True)
    path = root / "task.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    cfg = load_config(path)
    assert validate_config(cfg, strict=True)[0] == []
    with Pipeline(cfg) as pipe:
        def event(name, details):
            if expire and name == "crawl_progress" and details["processed"] == 2:
                # No third-party traffic: an ordinary fetch must revalidate once;
                # deciding the order itself must not consume that request.
                pipe.robots._cache[f"http://127.0.0.1:{port}"].expires_at = 0
                if revoke:
                    pages["/robots.txt"] = _ALLOW + "Disallow: /lot/b\n"

        result = pipe.run(run_pdf=False, callback=event)
        assert result["status"] == ("partial_success" if blocked else "succeeded")
        assert result["processed"] == min(raw["crawl"]["max_pages"], raw["crawl"]["max_requests"]) - int(blocked)
        if blocked:
            assert pipe.state.rows("SELECT 1 FROM frontier WHERE url LIKE '%/lot/b' AND status='blocked'")
        if out_of_scope:
            assert pipe.state.rows("SELECT 1 FROM stage_checkpoints WHERE stage='discovery_edge' "
                                   "AND status='scope_rejected' AND payload_json LIKE '%localhost:%'")
            assert not pipe.state.rows("SELECT 1 FROM frontier WHERE url LIKE '%localhost:%'")
        frontier = pipe.state.rows("SELECT priority, depth, url FROM frontier")
        assert all(r["priority"] == int(r["priority"]) for r in frontier)
        assert all(r["depth"] <= raw["crawl"]["max_depth"] for r in frontier)
        assert not pipe.state.rows("SELECT 1 FROM claim_heads h JOIN frontier f ON f.id=h.id "
                                   "WHERE h.priority<>f.priority OR h.depth<>f.depth")
        rows = (cfg.workspace / "output/records.jsonl").read_text(encoding="utf-8").splitlines()
        return list(visits), [json.loads(row)["data"]["sku"] for row in rows]


def test_one_verified_detail_wins_only_a_tie_with_no_extra_requests(tmp_path, site):
    baseline = _run(tmp_path / "off", site, crawl={"priority_feedback": False})
    on = _run(tmp_path / "on", site)
    assert baseline == (["/robots.txt", "/", "/lot/a", "/docs/other"], ["A"])
    assert on == (["/robots.txt", "/", "/lot/a", "/lot/b"], ["A", "B"])


@pytest.mark.parametrize("rules", [
    _ALLOW + "Disallow: /lot/b\n",
    "User-agent: *\nAllow: /lot/a\n",
    "User-agent: Other\nAllow: /\n",
])
def test_no_bonus_for_denied_or_implicitly_permitted_detail(tmp_path, site, rules):
    _, pages, _ = site
    pages["/robots.txt"] = rules
    assert _run(tmp_path, site) == (["/robots.txt", "/", "/lot/a", "/docs/other"], ["A"])


def test_focus_keyword_and_due_next_have_precedence(tmp_path, site):
    _, pages, _ = site
    pages["/"] = '<a href="/lot/a">chosen</a><a rel="next" href="/docs/other">chosen</a>'
    assert _run(tmp_path / "key", site, crawl={"focus_keywords": ["chosen"]})[0][-1] == "/docs/other"
    assert _run(tmp_path / "next", site, crawl={"priority_pagination": {"after": 1}})[0][-1] == "/docs/other"


@pytest.mark.parametrize("crawl", [
    {"deny_patterns": ["/lot/b"]}, {"max_depth": 1}, {"max_pages": 2}, {"max_requests": 2},
])
def test_order_does_not_expand_scope_or_spend_more(tmp_path, site, crawl):
    visits, records = _run(tmp_path, site, crawl=crawl)
    assert "/lot/b" not in visits and records == ["A"]
    assert len(visits) == (3 if set(crawl) & {"max_pages", "max_requests"} else 4)


def test_no_credit_for_missing_key_or_follow_filter(tmp_path, site):
    _, pages, _ = site
    pages["/lot/a"] = _ITEM.replace('<b>A</b>', '<i>unknown</i>')
    assert _run(tmp_path / "key", site)[0][-1] == "/docs/other"
    pages["/lot/a"] = _ITEM
    assert _run(tmp_path / "follow", site, source={"follow_xpath": "//a[not(@href='/lot/b')]/@href"})[0][-1] == "/docs/other"


@pytest.mark.parametrize("section,option,value", [
    ("crawl", "priority_feedback", 1), ("crawl", "strategy", "bfs"), ("crawl", "priority_detail_paths", []),
    ("http", "respect_robots", False), ("http", "robots_fail_closed", False),
    ("source", "kind", "focused"), ("crawl", "allow_write_patterns", ["allowed"]),
])
def test_no_feedback_in_relaxed_or_ambiguous_config(tmp_path, section, option, value):
    raw = _raw(tmp_path, 8801)
    raw[section][option] = value
    path = tmp_path / "task.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf8")
    with pytest.raises(ConfigParseError, match="priority_feedback"):
        load_config(path)


def test_fresh_grant_required_at_claim_without_a_prefetch(tmp_path, site):
    expected = (["/robots.txt", "/", "/lot/a", "/robots.txt", "/docs/other"], ["A"])
    assert _run(tmp_path / "old", site, expire=True, crawl={"priority_feedback": False}) == expected
    assert _run(tmp_path / "new", site, expire=True) == expected


def test_duplicate_record_and_topic_filter_never_give_credit(tmp_path, site):
    _, pages, _ = site
    pages["/"] = "<article><b>A</b></article>" + _ROOT
    assert _run(tmp_path / "repeat", site) == (["/robots.txt", "/", "/lot/a", "/docs/other"], ["A"])
    pages["/"] = _ROOT
    topic = {"enabled": True, "include_any": ["A"], "keep_uncertain": True, "filter_records": False}
    assert _run(tmp_path / "topic", site, selection={"topic": topic})[0][-1] == "/docs/other"


@pytest.mark.parametrize("other", ["/docs/b", "/lot/b/c", "/lot/", "/lot/b?x=1"])
def test_only_literal_siblings_can_break_a_tie(tmp_path, site, other):
    _, pages, _ = site
    pages["/lot/a"] = _ITEM.replace("/lot/b", other)
    pages[other] = pages["/lot/b"]
    assert _run(tmp_path, site) == (["/robots.txt", "/", "/lot/a", "/docs/other"], ["A"])


def test_only_plain_required_html_keys_can_give_credit(tmp_path, site):
    _, pages, _ = site
    pages["/lot/a"] = _ITEM.replace("<b>A</b>", "<i>unknown</i>")
    raw = {"fields": {"sku": {"selector": "b", "default": "A", "required": True}}}
    assert _run(tmp_path / "fill", site, extract=raw)[0][-1] == "/docs/other"
    pages["/lot/a"] = _ITEM
    assert _run(tmp_path / "no_key", site, extract={"deduplicate_by": []})[0][-1] == "/docs/other"
    assert _run(tmp_path / "not_required", site, extract={"fields": {"sku": {"selector": "b"}}})[0][-1] == "/docs/other"


@pytest.mark.parametrize("revoke", [False, True])
def test_real_robots_refusal_at_dispatch_never_reaches_the_server(tmp_path, site, revoke):
    _, pages, _ = site
    if not revoke:
        pages["/robots.txt"] = _ALLOW + "Disallow: /lot/b\n"
    visits, rows = _run(tmp_path, site, crawl={"max_pages": 4, "max_requests": 4},
                        expire=revoke, revoke=revoke, blocked=True)
    assert visits == ["/robots.txt", "/", "/lot/a"] + (["/robots.txt"] if revoke else []) + ["/docs/other"]
    assert rows == ["A"]


def test_domain_rejection_precedes_nomination(tmp_path, site):
    port, pages, _ = site
    pages["/lot/a"] = _ITEM.replace("/lot/b", f"http://localhost:{port}/lot/b")
    assert _run(tmp_path, site, out_of_scope=True) == (["/robots.txt", "/", "/lot/a", "/docs/other"], ["A"])


def test_new_payload_with_same_business_key_is_not_a_new_entity(tmp_path, site):
    _, pages, _ = site
    pages["/"] = "<article><b>A</b><em>before</em></article>" + _ROOT
    pages["/lot/a"] = _ITEM.replace("</article>", "<em>after</em></article>")
    fields = {"sku": {"selector": "b", "required": True}, "note": {"selector": "em"}}
    assert _run(tmp_path, site, extract={"fields": fields})[0][-1] == "/docs/other"
