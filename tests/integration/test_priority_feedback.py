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
            if (link := pages.get("Link:" + self.path)) is not None:
                self.send_header("Link", link)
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


@pytest.mark.parametrize("cap", [None, 1])
def test_only_current_invalid_template_withholds_a_tie_not_the_record(tmp_path, site, cap):
    port, pages, _ = site
    source = {"seeds": [f"http://127.0.0.1:{port}/lot/a"]}
    options = {"priority_feedback_max_batches": cap} if cap else {}
    # Fresh links on every visit to the same seed. All three pages still fit.
    orders = []
    for step, classes in enumerate(("", "old previous", "new one two three four", "new one two three four")):
        other, peer = f"/docs/other{step}", f"/lot/b{step}"
        pages["/lot/a"] = (f'<article class="{classes}"><b>A{step}</b></article>'
                           f'<a href="{other}">Other</a><a href="{peer}">Peer</a>')
        pages[other] = pages[peer] = "<p>notes</p>"
        visits, rows = _run(tmp_path, site, source=source, crawl=options)
        assert visits[:2] == ["/robots.txt", "/lot/a"] and sorted(visits[2:]) == [other, peer]
        assert rows == [f"A{step}"]
        orders.append(visits[2])
    history = tmp_path / "workspace/template_health/observations.jsonl"
    seen = [json.loads(line) for line in history.read_text(encoding="utf-8").splitlines()]
    statuses = [item["status"] for item in seen if item["source_url"] == source["seeds"][0]]
    assert statuses == ["healthy", "warning", "invalid", "healthy"]
    assert orders == ["/lot/b0", "/lot/b1", "/docs/other2", "/lot/b3"]


def test_invalid_template_cannot_nominate_a_peer_on_field_loss(tmp_path, site):
    fields = {"sku": {"selector": "b", "required": True}, "price": {"selector": "em"},
              "name": {"selector": "strong"}}
    extract = {"fields": fields, "review_policy": "contract", "review_low_confidence": False}
    visits, rows = _run(tmp_path, site, extract=extract)
    history = tmp_path / "workspace/template_health/observations.jsonl"
    seen = [json.loads(line) for line in history.read_text(encoding="utf-8").splitlines()]
    detail, = (item for item in seen if item["source_url"].endswith("/lot/a"))
    assert detail["invalidated"] and detail["field_success"] == 0.3333
    assert visits == ["/robots.txt", "/", "/lot/a", "/docs/other"]
    assert rows == ["A"]


def test_invalid_template_still_counts_seen_business_keys(tmp_path, site):
    port, pages, _ = site
    source = {"seeds": [f"http://127.0.0.1:{port}/lot/a"]}
    fields = {"sku": {"selector": "b", "required": True}, "price": {"selector": "em"}}
    pages["/lot/a"] = '<article class="old two three four five six"><b>old</b><em>0</em></article>'
    _run(tmp_path, site, source=source, extract={"fields": fields}, crawl={"max_pages": 1})
    pages["/lot/a"] = '<article><b>A</b><em>1</em></article><a href="/lot/b">Visit</a>'
    # The second page is healthy and has a new payload, but the key is not new.
    pages["/lot/b"] = ('<article><b>A</b><em>2</em></article>'
                       '<a href="/docs/other">Other</a><a href="/lot/c">Peer</a>')
    pages["/lot/c"] = "<article><b>C</b><em>3</em></article>"
    visits, _ = _run(tmp_path, site, source=source, extract={"fields": fields})
    assert visits == ["/robots.txt", "/lot/a", "/lot/b", "/docs/other"]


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


@pytest.mark.parametrize("strategy,strict,kind,filtering", [
    ("priority", True, "focused", True), ("dfs", True, "focused", True),
    ("random", True, "focused", True), ("bfs", True, "focused", True),
    ("priority", False, "focused", False), ("priority", True, "crawl", False),
])
def test_strict_topic_needs_a_keyword_not_a_ranking_bonus(tmp_path, site, strategy, strict, kind, filtering):
    port, pages, visits = site
    pages["/"] = ('<a href="/lot/other" rel="next">Unrelated</a>'
                  '<a href="/lot/a">WaNtEd</a><a href="/docs/wanted">Document</a>')
    pages["/lot/a"] = "<article><b>A</b></article>"
    pages["/lot/other"] = "<article><b>irrelevant</b></article>"
    pages["/docs/wanted"] = "<article><b>B</b></article>"
    raw = _raw(tmp_path, port)
    raw["source"]["kind"] = kind
    raw["crawl"].pop("priority_feedback")
    raw["crawl"].update(strategy=strategy, focus_keywords=["wanted"], max_requests=4, max_pages=4,
                        priority_detail_paths=["/lot"] if strategy == "priority" else [])
    if strategy == "priority":
        raw["crawl"]["priority_pagination"] = {"after": 1}
    raw["egress"]["maximum_requests"] = 5
    raw["selection"] = {"topic": {"enabled": True, "strict_link_prefilter": strict,
                                   "filter_records": False, "include_any": ["wanted"]}}
    path = tmp_path / "task.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    cfg = load_config(path)
    assert validate_config(cfg, strict=True)[0] == []
    with Pipeline(cfg) as pipe:
        result = pipe.run(run_pdf=False)
        assert result["status"] == "succeeded"
        eligible = {"/robots.txt", "/", "/lot/a", "/docs/wanted"}
        assert set(visits) == (eligible if filtering else eligible | {"/lot/other"})
        assert len(visits) == result["processed"] + 1 == (4 if filtering else 5)
        other = pipe.state.rows("SELECT status FROM frontier WHERE url LIKE '%/lot/other'")
        assert bool(other) is not filtering
        edge = pipe.state.rows("SELECT status, payload_json FROM stage_checkpoints WHERE stage='discovery_edge' "
                               "AND payload_json LIKE '%/lot/other%'")
        assert len(edge) == 1
        assert edge[0]["status"] == ("topic_prefilter" if filtering else "enqueued")
        if filtering:
            assert json.loads(edge[0]["payload_json"])["reason"] == "selection.topic.strict_link_prefilter"
        if strategy == "priority":
            scores = {r["url"].rsplit("/", 1)[1]: r["priority"] for r in pipe.state.rows("SELECT url,priority FROM frontier")}
            assert scores["a"] == 3 and scores["wanted"] == 1
        rows = (cfg.workspace / "output/records.jsonl").read_text(encoding="utf-8").splitlines()
        delivered = {json.loads(row)["data"]["sku"] for row in rows}
        assert delivered == ({"A", "B"} if filtering else {"A", "B", "irrelevant"})


@pytest.mark.parametrize("keywords", [[], [""], [" "], [None], ["absent"]])
def test_blank_or_unmatched_keywords_do_not_gain_topic_evidence(tmp_path, site, keywords):
    port, pages, visits = site
    pages["/"] = '<a href="/lot/other">none</a>'
    pages["/lot/other"] = "<article><b>irrelevant</b></article>"
    raw = _raw(tmp_path, port)
    raw["source"]["kind"] = "focused"
    raw["crawl"].pop("priority_feedback")
    raw["crawl"]["focus_keywords"] = keywords
    raw["selection"] = {"topic": {"enabled": True, "strict_link_prefilter": True, "filter_records": False}}
    path = tmp_path / "task.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    with Pipeline(load_config(path)) as pipe:
        result = pipe.run(run_pdf=False)
        assert visits == ["/robots.txt", "/"]
        assert result["processed"] == 1
        assert not pipe.state.rows("SELECT 1 FROM frontier WHERE url LIKE '%/lot/other'")


@pytest.mark.parametrize("from_match", [True, False])
def test_configured_link_continuation_keeps_the_existing_parent_gate(tmp_path, site, from_match):
    port, pages, visits = site
    raw = _raw(tmp_path, port)
    raw["source"].update(kind="focused", pagination={"type": "link-header"})
    raw["crawl"].pop("priority_feedback")
    raw["crawl"].update(focus_keywords=["wanted"], priority_detail_paths=[], priority_pagination={"after": 1})
    raw["selection"] = {"topic": {"enabled": True, "strict_link_prefilter": True, "filter_records": False}}
    if from_match:
        # Matched the parent URL, not its anchor. The continuation has no visible keyword of its own.
        pages["/"] = '<a href="/wanted">Start</a>'
        pages["/wanted"] = "<article><b>A</b></article>"
        pages["Link:/wanted"] = '</page/2>; rel="next"'
        pages["/page/2"] = "<article><b>B</b></article>"
    else:
        # A seed with no qualifying parent cannot gain eligibility from a header target alone.
        pages["/"] = "<p>Index</p>"
        pages["Link:/"] = '</wanted>; rel="next"'
        pages["/wanted"] = "<article><b>unrelated</b></article>"
    path = tmp_path / "task.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    with Pipeline(load_config(path)) as pipe:
        result = pipe.run(run_pdf=False)
        assert visits == (["/robots.txt", "/", "/wanted", "/page/2"] if from_match else ["/robots.txt", "/"])
        assert result["processed"] == len(visits) - 1
        assert result["status"] == "succeeded"


@pytest.mark.parametrize("pages_max,submissions_max,pending,page_cut,submit_cut", [
    (5, 2, 1, False, True), (5, 3, 0, False, False), (2, 4, 1, True, False),
    (2, 2, 1, True, True), (3, 3, 0, False, False),
])
def test_submission_budget_needs_real_unfinished_work(
    tmp_path, site, pages_max, submissions_max, pending, page_cut, submit_cut,
):
    from omnicrawler.pipeline.exporters import export_all

    port, pages, visits = site
    pages["/"] = '<a href="/lot/a">A</a><a href="/lot/a">duplicate</a><a rel="next" href="/lot/b">B</a>'
    pages["/lot/a"] = "<article><b>A</b></article>"
    raw = _raw(tmp_path, port)
    raw["crawl"].update(max_pages=pages_max, max_requests=submissions_max, priority_pagination={"after": 1})
    cfg_path = tmp_path / "task.yaml"
    cfg_path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    cfg = load_config(cfg_path)
    with Pipeline(cfg) as pipe:
        run = pipe.run(run_pdf=False)
        submitted = min(3, pages_max, submissions_max)
        assert run["processed"] == submitted and run["status"] == "succeeded"
        assert visits == ["/robots.txt", "/", "/lot/a", "/lot/b"][:submitted + 1]
        for job in pipe.state.claim(10):
            pipe.state.mark_done(job.fingerprint)
        cfg.raw["crawl"].update(max_pages=99, max_requests=99)
        repeat = export_all(cfg, pipe.state, run["run_id"])
        for receipt in (run["export"], repeat):
            delivery = receipt["delivery"]
            assert delivery["frontier_pending"] == pending
            assert delivery["budget_exhausted"] is (page_cut or submit_cut)
            assert delivery["page_budget_exhausted"] is page_cut
            budget = delivery["submission_budget"]
            assert budget == {"maximum": submissions_max, "submitted": submitted, "interrupted": False,
                              "by_role": {"seed": 1, "page": 1, **({"pagination": 1} if submitted == 3 else {})},
                              "truncated": submit_cut}
            warnings = " ".join(receipt["warnings"])
            assert ("crawl.max_requests" in warnings) == submit_cut
            assert ("页数预算截断" in warnings) == page_cut
        assert export_all(cfg, pipe.state)["delivery"]["submission_budget"] is None


def test_submission_is_not_a_page_or_network_request(tmp_path, site):
    port, pages, visits = site
    pages["/robots.txt"] = _ALLOW + "Disallow: /lot/a\n"
    raw = _raw(tmp_path, port)
    raw["crawl"].update(max_pages=5, max_requests=2)
    cfg_path = tmp_path / "task.yaml"
    cfg_path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    with Pipeline(load_config(cfg_path)) as pipe:
        run = pipe.run(run_pdf=False)
        assert run["status"] == "partial_success" and run["processed"] == 1
        assert visits == ["/robots.txt", "/"]
        delivery = run["export"]["delivery"]
        assert delivery["frontier_pending"] == 1 and delivery["budget_exhausted"] is True
        assert delivery["submission_budget"]["submitted"] == 2
        assert delivery["submission_budget"]["by_role"] == {"seed": 1, "page": 1}
        assert "crawl.max_requests" in " ".join(run["export"]["warnings"])


def _feedback_chain(root, site, *, budget=4, settings=None, other=2, due=False, strong=False, resume=False):
    port, pages, visits = site
    visits.clear()
    pages["/"] = _ROOT
    if due:
        pages["/"] += '<a rel="next" href="/next">Next</a>'
        pages["/next"] = "<p>Next</p>"
    pages["/docs/other"] = "<p>catalogue</p>" + "".join(f"<article><b>X{i}</b></article>" for i in range(other))
    for name, child in zip("abcde", "bcdef", strict=True):
        label = "important" if strong and name == "b" else child
        pages[f"/lot/{name}"] = f'<article><b>{name}</b></article><a href="/lot/{child}">{label}</a>'
    raw = _raw(root, port)
    raw["crawl"].update(max_requests=budget, max_pages=budget, max_depth=6)
    if due:
        raw["crawl"]["priority_pagination"] = {"after": 2}
    if strong:
        raw["crawl"]["focus_keywords"] = ["important"]
    raw["crawl"].update(settings or {})
    raw["egress"]["maximum_requests"] = budget + 1
    root.mkdir(exist_ok=True)
    path = root / "task.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    cfg = load_config(path)
    with Pipeline(cfg) as pipe:
        if resume:  # A resumed run does not create its own seeds.
            pipe.state.enqueue(next(iter(pipe.source.seed())))
        result = pipe.run(run_pdf=False, resume=resume)
        assert result["status"] == "succeeded" and result["processed"] == budget
        assert visits[:2] == ["/robots.txt", "/"] and len(visits) == len(set(visits)) == budget + 1
        assert not pipe.state.rows("SELECT 1 FROM claim_heads h JOIN frontier f ON f.id=h.id "
                                   "WHERE h.priority<>f.priority OR h.depth<>f.depth")
        saved = pipe.state.checkpoint(result["run_id"], "crawl", "crawl")["payload"]
        assert saved["submission_budget"]["submitted"] == budget
        return list(visits[2:]), result["export"]["delivery"]["records_delivered"], saved.get("feedback_rotation")


@pytest.mark.parametrize("cap", [1, 2])
def test_feedback_rotation_restores_ordinary_order_only_after_selected_peers(tmp_path, site, cap):
    chain = [f"/lot/{c}" for c in "abcd"[:cap + 2]]
    old = _feedback_chain(tmp_path / "old", site, budget=cap + 3)
    assert old == (chain, cap + 2, None)
    visits, count, receipt = _feedback_chain(tmp_path / "new", site, budget=cap + 3,
                                            settings={"priority_feedback_max_batches": cap})
    assert visits == [*chain[:-1], "/docs/other"]
    assert count == cap + 3
    assert receipt == {"policy": "bounded_ties_v1", "maximum": cap, "peer_batches": cap, "ordinary_turns": 1}


@pytest.mark.parametrize("other", [0, 1])
def test_feedback_rotation_can_trade_yield_for_an_earlier_other_route(tmp_path, site, other):
    old = _feedback_chain(tmp_path / "old", site, other=other)
    new = _feedback_chain(tmp_path / "new", site, other=other, settings={"priority_feedback_max_batches": 1})
    assert old[0][-1] == "/lot/c" and old[1] == 3
    assert new[0][-1] == "/docs/other" and new[1] == 2 + other


@pytest.mark.parametrize("mode,expected", [("due", "/next"), ("strong", "/lot/c")])
def test_feedback_rotation_cannot_outrank_page_turns_or_higher_scores(tmp_path, site, mode, expected):
    old = _feedback_chain(tmp_path / "old", site, **{mode: True})
    new = _feedback_chain(tmp_path / "new", site, settings={"priority_feedback_max_batches": 1}, **{mode: True})
    assert new[:2] == old[:2] and new[0][-1] == expected
    assert new[2]["ordinary_turns"] == int(mode != "due")


def test_feedback_rotation_does_not_start_early_or_enable_on_resume(tmp_path, site):
    options = {"priority_feedback_max_batches": 1}
    short = _feedback_chain(tmp_path / "short", site, budget=3, settings=options)
    assert short[:2] == (["/lot/a", "/lot/b"], 2) and short[2]["ordinary_turns"] == 0
    # A workspace with only an imported frontier and no prior run cannot prove queue ownership;
    # resume is refused instead of enabling rotation on an unknown queue.
    with pytest.raises(ValueError, match="无法确认旧队列归属"):
        _feedback_chain(tmp_path / "resume", site, budget=3, settings=options, resume=True)


def test_feedback_rotation_restored_order_still_checks_robots_at_dispatch(tmp_path, site):
    port, pages, visits = site
    pages["/robots.txt"] = _ALLOW + "Disallow: /docs/other\n"
    pages["/lot/b"] = '<article><b>B</b></article><a href="/lot/c">C</a>'
    raw = _raw(tmp_path, port)
    raw["crawl"].update(max_pages=4, max_requests=4, max_depth=4, priority_feedback_max_batches=1)
    raw["egress"]["maximum_requests"] = 5
    path = tmp_path / "task.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf8")
    cfg = load_config(path)
    assert validate_config(cfg, strict=True)[0] == []
    with Pipeline(cfg) as pipe:
        result = pipe.run(run_pdf=False)
        assert result["status"] == "partial_success" and result["processed"] == 3
        assert visits == ["/robots.txt", "/", "/lot/a", "/lot/b"]
        assert pipe.state.rows("SELECT 1 FROM frontier WHERE url LIKE '%/docs/other' AND status='blocked'")
        saved = pipe.state.checkpoint(result["run_id"], "crawl", "crawl")["payload"]
        assert saved["feedback_rotation"]["ordinary_turns"] == 1
        assert saved["submission_budget"]["submitted"] == 4


def test_feedback_rotation_does_not_reward_denied_or_stale_peers(tmp_path, site):
    _, pages, _ = site
    options = {"priority_feedback_max_batches": 1}
    pages["/robots.txt"] = _ALLOW + "Disallow: /lot/b\n"
    denied = _feedback_chain(tmp_path / "denied", site, budget=3, settings=options)
    assert denied[0] == ["/lot/a", "/docs/other"] and denied[2]["peer_batches"] == 0
    pages.update({"/robots.txt": _ALLOW, "/lot/a": _ITEM, "/docs/other": "<p>notes</p>"})
    stale = _run(tmp_path / "stale", site, expire=True, crawl=options)
    assert stale == (["/robots.txt", "/", "/lot/a", "/robots.txt", "/docs/other"], ["A"])


@pytest.mark.parametrize("cap,enabled", [(None, True), (False, True), (True, True), (0, True), (-1, True),
                                         (1001, True), ("1", True), (1.5, True), (2, False)])
def test_feedback_rotation_requires_explicit_feedback_and_a_positive_limit(tmp_path, cap, enabled):
    raw = _raw(tmp_path, 8801)
    raw["crawl"].update(priority_feedback=enabled, priority_feedback_max_batches=cap)
    path = tmp_path / "task.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf8")
    with pytest.raises(ConfigParseError, match="priority_feedback_max_batches"):
        load_config(path)
