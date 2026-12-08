"""Bounded real HTTP graph: focus scores can starve an eligible Next page."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest
import yaml

from omnicrawler.core.config import load_config, validate_config
from omnicrawler.core.errors import ConfigParseError
from omnicrawler.pipeline import Pipeline


@pytest.fixture
def site():
    visits = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path
            if path == "/robots.txt":
                body, kind = b"User-agent: *\nAllow: /\nDisallow: /robots-denied\n", "text/plain"
            else:
                visits.append(path)
                if path in {"/list/1", "/list/2"}:
                    n = int(path[-1])
                    # An early run of list/utility links, numerous details and a late Next.
                    html = "".join(f'<a href="/menu/{i}">Menu</a>' for i in range(6))
                    html += "".join(f'<a href="/detail/{n}{i}">Item</a>' for i in range(8))
                    html += f'<a href="/detail/{n}0?utm_source=dup">Same</a>'
                    html += '<a href="/blocked/detail/">Out of declared scope</a>'
                    html += '<a href="/robots-denied">Do not fetch</a>'
                    if n == 1:
                        html += '<div class="pager"><a rel="alternate NEXT" href="/list/2">More</a></div>'
                elif path.startswith("/detail/"):
                    html = f'<article>{path}</article><a href="/detail/deeper">More</a>'
                else:
                    html = "<p>Menu</p>"
                body, kind = html.encode(), "text/html; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", visits
        finally:
            server.shutdown()
            thread.join(timeout=3)


def crawl(tmp_path, site, options):
    base, visits = site
    visits.clear()
    raw = {"project": {"name": "bounded", "workspace": str(tmp_path / "work")},
           "source": {"kind": "crawl", "seeds": [base + "/list/1"]},
           "crawl": {"max_pages": 6, "max_depth": 1, "concurrency": 1, "deny_patterns": ["/blocked/"], **options},
           "http": {"delay_seconds": 0, "respect_robots": True, "allow_private_network": True},
           "egress": {"allowed_domains": ["127.0.0.1"], "allowed_ports": [urlsplit(base).port]},
           "extract": {"mode": "html", "item_selector": "article", "fields": {}},
           "incremental": {"skip_unchanged": False}}
    tmp_path.mkdir(exist_ok=True)
    config_path = tmp_path / "task.yaml"
    config_path.write_text(yaml.safe_dump(raw), encoding="utf8")
    cfg = load_config(config_path)
    assert validate_config(cfg, strict=True)[0] == []
    with Pipeline(cfg) as pipeline:
        result = pipeline.run(run_pdf=False)
        items = [r["source_url"].removeprefix(base) for r in pipeline.state.rows("select source_url from records order by rowid")]
        pending = pipeline.state.pending_count()
        assert not pipeline.state.rows("SELECT 1 FROM frontier WHERE depth > 1 OR url LIKE '%/blocked/%'")
    assert result["status"] == "succeeded" and result["processed"] == len(visits) == 6 and pending > 0
    assert len(set(visits)) == 6 and "/detail/deeper" not in visits and all("?" not in v for v in visits)
    assert not any("blocked" in v or "denied" in v for v in visits)
    on_disk = [json.loads(line)["source_url"].removeprefix(base) for line in
               (cfg.workspace / "output/records.jsonl").read_text(encoding="utf-8").splitlines()]
    assert on_disk == items
    return visits[:], items


def test_bounded_real_pipeline_focus_vs_starvation(tmp_path, site):
    bfs, ordinary = crawl(tmp_path / "bfs", site, {})
    focus = {"strategy": "priority", "focus_keywords": ["/detail/"]}
    biased, details = crawl(tmp_path / "focus", site, focus)
    assert bfs == ["/list/1", *(f"/menu/{i}" for i in range(5))] and not ordinary
    assert biased == ["/list/1", *(f"/detail/1{i}" for i in range(5))] and details == biased[1:]
    fair, kept = crawl(tmp_path / "fair", site, {**focus, "priority_pagination": {"after": 2}})
    assert fair == ["/list/1", "/detail/10", "/detail/11", "/list/2", "/detail/12", "/detail/13"]
    assert kept == ["/detail/10", "/detail/11", "/detail/12", "/detail/13"]


def test_selector_rank_does_not_expand_allowed_links(tmp_path, site):
    _, visits = site
    options = {"strategy": "priority", "focus_keywords": ["/detail/"],
               "priority_pagination": {"after": 1, "selector": ".pager a"}}
    fair, _ = crawl(tmp_path / "selector", site, options)
    assert fair[:3] == ["/list/1", "/detail/10", "/list/2"]
    # The selector identifies only links already accepted by follow_xpath.
    original = yaml.safe_load((tmp_path / "selector/task.yaml").read_text(encoding="utf8"))
    original["project"]["workspace"] = str(tmp_path / "filtered")
    original["source"]["follow_xpath"] = "//a[starts-with(@href,'/detail/')]/@href"
    task = tmp_path / "filtered.yaml"
    task.write_text(yaml.safe_dump(original), encoding="utf8")
    visits.clear()
    with Pipeline(load_config(task)) as pipeline:
        result = pipeline.run(run_pdf=False)
    assert result["processed"] == 6 and visits == ["/list/1", *(f"/detail/1{i}" for i in range(5))]


@pytest.mark.parametrize("strategy,spec", [
    ("priority", {"after": 0}), ("priority", {"after": True}), ("priority", {"after": 1, "selector": "["}),
    ("priority", {"ater": 1}), ("bfs", {"after": 2}), ("priority", []),
])
def test_reject_invalid_priority_pagination(tmp_path, strategy, spec):
    path = tmp_path / "invalid.yaml"
    path.write_text(yaml.safe_dump({"source": {"kind": "crawl", "seeds": ["https://example.invalid/"]},
                                    "crawl": {"strategy": strategy, "priority_pagination": spec}}), encoding="utf-8")
    with pytest.raises(ConfigParseError, match="priority_pagination"):
        load_config(path)


def test_robots_disallowed_next_never_reaches_server(tmp_path, site):
    base, visits = site
    task = {"project": {"name": "blocked", "workspace": str(tmp_path / "run")},
            "source": {"kind": "crawl", "seeds": [base + "/list/1"]},
            "crawl": {"strategy": "priority", "focus_keywords": ["/detail/"], "max_pages": 3,
                      "max_depth": 1, "concurrency": 1, "deny_patterns": ["/blocked/"],
                      "priority_pagination": {"after": 1, "selector": 'a[href="/robots-denied"]'}},
            "http": {"allow_private_network": True, "respect_robots": True, "delay_seconds": 0},
            "egress": {"allowed_domains": ["127.0.0.1"], "allowed_ports": [urlsplit(base).port]}}
    path = tmp_path / "blocked.yaml"
    path.write_text(yaml.safe_dump(task), encoding="utf8")
    with Pipeline(load_config(path)) as pipeline:
        result = pipeline.run(run_pdf=False)
        blocked, = pipeline.state.rows("SELECT status FROM frontier WHERE url=?", (base + "/robots-denied",))
        assert blocked["status"] == "blocked"
    assert result["status"] == "partial_success" and result["processed"] == 3
    assert visits == ["/list/1", "/detail/10", "/detail/11"]
