"""Real local HTTP graph: unlabelled online ranking learns which visible branch yields new records."""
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
def learning_site():
    visits: list[str] = []
    links = "".join(f'<a href="/catalog/menu/{i}">Menu</a>' for i in range(4))
    links += "".join(f'<a href="/catalog/real/{i}">Entry</a>' for i in range(4))
    pages = {
        "/robots.txt": "User-agent: *\nAllow: /\nDisallow: /robots-denied/\n",
        "/": '<article><b>BASE</b><i>0</i></article>' + links,
        "/catalog/menu/0": '<article><b>BASE</b><i>0</i></article>',
        "/catalog/menu/1": '<article><b>BASE</b><i>0</i></article>',
        "/catalog/menu/2": '<article><b>BASE</b><i>99</i></article>',
        "/catalog/menu/3": '<article><b>BASE</b><i>0</i></article>',
        **{f"/catalog/real/{i}": f'<article><b>R{i}</b><i>{10 + i}</i></article>' for i in range(4)},
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            visits.append(self.path)
            body = pages.get(self.path, "missing").encode()
            self.send_response(200 if self.path in pages else 404)
            self.send_header("Content-Type", "text/plain" if self.path == "/robots.txt" else "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", visits, pages
        finally:
            server.shutdown()
            thread.join(timeout=5)


def _raw(base: str, workspace, **crawl):
    options = {
        "strategy": "priority", "max_pages": 6, "max_requests": 6, "max_depth": 1,
        "concurrency": 1, "same_host": True, "priority_learning": True,
    }
    options.update(crawl)
    return {
        "project": {"name": "learning", "workspace": str(workspace)},
        "source": {"kind": "crawl", "seeds": [base + "/"]},
        "crawl": options,
        "http": {"delay_seconds": 0, "respect_robots": True, "allow_private_network": True},
        "egress": {"allowed_domains": ["127.0.0.1"], "allowed_ports": [urlsplit(base).port]},
        "extract": {"mode": "html", "item_selector": "article", "deduplicate_by": ["sku"],
                    "fields": {"sku": {"selector": "b", "required": True},
                               "price": {"selector": "i", "required": True}}},
        "incremental": {"skip_unchanged": False},
    }


def _run(tmp_path, site, name: str, expect_learning=True, **crawl):
    base, visits, _pages = site
    visits.clear()
    root = tmp_path / name
    root.mkdir()
    path = root / "task.yaml"
    path.write_text(yaml.safe_dump(_raw(base, root / "work", **crawl)), encoding="utf8")
    config = load_config(path)
    assert validate_config(config, strict=True)[0] == []
    with Pipeline(config) as pipeline:
        result = pipeline.run(run_pdf=False)
        learning = getattr(pipeline, "priority_learning", None)
        assert (learning is not None) is expect_learning
        receipt = learning.receipt() if learning is not None else None
        if receipt is not None:
            saved_row, = pipeline.state.rows(
                "SELECT payload_json FROM stage_checkpoints WHERE stage='crawl' AND idempotency_key='crawl'")
            saved = json.loads(saved_row["payload_json"])["priority_learning"]
            assert saved["observations"] == receipt["observations"]
            assert saved["seen_entities"] == receipt["seen_entities"]
        records = [json.loads(row["data_json"]).get("sku", "") for row in pipeline.state.rows(
            "SELECT data_json FROM records ORDER BY rowid")]
        frontier = {row["url"].removeprefix(base): row["status"] for row in pipeline.state.rows(
            "SELECT url,status FROM frontier")}
    return result, visits[:], records, receipt, frontier


def test_learned_branch_beats_default_and_matches_known_hint(tmp_path, learning_site):
    default_result, default_visits, default_records, _, _ = _run(
        tmp_path, learning_site, "default", expect_learning=False, priority_learning=False, strategy="bfs")
    hint_result, hint_visits, hint_records, hint_receipt, _ = _run(
        tmp_path, learning_site, "hint", expect_learning=False, priority_learning=False,
        focus_keywords=["Entry"])
    learned_result, learned_visits, learned_records, receipt, frontier = _run(
        tmp_path, learning_site, "learned")
    assert all(result["status"] in {"succeeded", "partial_success"}
               for result in (default_result, hint_result, learned_result))
    assert len(default_visits) == len(hint_visits) == len(learned_visits) == 7
    assert set(default_records) == {"BASE", "R0"}
    assert set(hint_records) == {"BASE", "R0", "R1", "R2", "R3"}
    assert set(learned_records) == set(hint_records)
    assert learned_visits[:3] == ["/robots.txt", "/", "/catalog/menu/0"]
    assert learned_visits[3:].count("/catalog/real/0") == 1
    assert learned_visits[3:] == ["/catalog/real/0", "/catalog/real/1", "/catalog/real/2", "/catalog/real/3"]
    assert receipt is not None and receipt["observations"] >= 4
    assert receipt["scored_links"] >= 8 and receipt["decisions"] >= 4
    assert receipt["rescores"] >= 4 and receipt["rewrites"] > 0
    assert receipt["seen_entities"] == 5  # BASE + R0..R3; same-SKU price revision is not new
    assert receipt["observe_ms"] >= 0 and receipt["rescore_ms"] >= 0
    assert receipt["mean_absolute_error"] is not None
    # Same number of real HTTP pages and accepted records as an explicit hint arm.
    assert len([item for item in learned_visits if item != "/robots.txt"]) == 6


def test_learning_respects_next_page_fairness(tmp_path, learning_site):
    base, visits, pages = learning_site
    pages["/"] = '<article><b>BASE</b><i>0</i></article>' + ''.join(
        f'<a href="/catalog/menu/{i}">Menu</a>' for i in range(4)) + '<a rel="next" href="/catalog/real/0">More</a>'
    pages["/catalog/real/0"] = '<article><b>NEXT</b><i>50</i></article>'
    visits.clear()
    result, learned, records, receipt, _ = _run(
        tmp_path, learning_site, "fairnext", max_pages=3, max_requests=3,
        priority_pagination={"after": 1})
    assert result["status"] == "succeeded"
    assert learned == learned[:5]
    # Root then one high-scoring page, and the marked Next page is admitted on
    # its due turn without spending an extra request or skipping fairness.
    assert learned[:5] == ["/robots.txt", "/", "/catalog/menu/0", "/catalog/real/0"]
    assert "NEXT" in records


def test_same_sku_price_revision_is_not_new_entity_reward(tmp_path, learning_site):
    _base, _visits, pages = learning_site
    pages["/"] = ('<article><b>BASE</b><i>0</i></article>'
                  '<a href="/catalog/menu/0">Menu</a><a href="/catalog/menu/2">Menu</a>')
    result, visits, records, receipt, _frontier = _run(tmp_path, learning_site, "revision",
                                                       max_pages=3, max_requests=3)
    assert result["status"] == "succeeded"
    assert visits == ["/robots.txt", "/", "/catalog/menu/0", "/catalog/menu/2"]
    assert records.count("BASE") == 2  # raw rows include both price revisions
    assert receipt is not None and receipt["seen_entities"] == 1
    assert receipt["last_reward"] == 0
    assert receipt["observations"] == 2


def test_learning_never_admits_robots_denied_candidate(tmp_path, learning_site):
    _base, visits, pages = learning_site
    pages["/"] += '<a href="/robots-denied/real">Entry</a>'
    result, seen, records, _receipt, frontier = _run(tmp_path, learning_site, "robots", max_pages=3)
    assert result["status"] == "partial_success"
    assert "/robots-denied/real" not in seen
    assert "/robots-denied/real" not in visits
    assert frontier["/robots-denied/real"] == "blocked"
    assert "BASE" in records


@pytest.mark.parametrize("strategy", ["bfs", "dfs", "random"])
def test_learning_rejects_non_priority_strategy(tmp_path, strategy):
    task = tmp_path / "bad.yaml"
    task.write_text(yaml.safe_dump({"source": {"kind": "crawl", "seeds": ["https://example.invalid/"]},
                                    "crawl": {"strategy": strategy, "priority_learning": True}}), encoding="utf8")
    with pytest.raises(ConfigParseError, match="priority_learning"):
        load_config(task)


@pytest.mark.parametrize("value", [1, "true", [], {}])
def test_learning_requires_bool(tmp_path, value):
    task = tmp_path / "bad.yaml"
    task.write_text(yaml.safe_dump({"source": {"kind": "crawl", "seeds": ["https://example.invalid/"]},
                                    "crawl": {"strategy": "priority", "priority_learning": value}}), encoding="utf8")
    with pytest.raises(ConfigParseError, match="priority_learning"):
        load_config(task)


def test_learning_and_feedback_combination_is_rejected(tmp_path):
    task = tmp_path / "bad.yaml"
    task.write_text(yaml.safe_dump({
        "source": {"kind": "crawl", "seeds": ["https://example.invalid/"]},
        "crawl": {"strategy": "priority", "priority_learning": True, "priority_feedback": True,
                  "priority_detail_paths": ["/lot"]},
        "http": {"respect_robots": True, "robots_fail_closed": True},
    }), encoding="utf8")
    with pytest.raises(ConfigParseError, match="priority_learning"):
        load_config(task)


def test_resumed_run_does_not_mix_new_model_with_persisted_scores(tmp_path, learning_site):
    base, _visits, _pages = learning_site
    root = tmp_path / "resume"
    root.mkdir()
    path = root / "task.yaml"
    path.write_text(yaml.safe_dump(_raw(base, root / "work", max_pages=2, max_requests=2)), encoding="utf8")
    config = load_config(path)
    with Pipeline(config) as pipeline:
        assert pipeline.run(run_pdf=False)["status"] == "succeeded"
        assert pipeline.priority_learning is not None
        second = pipeline.run(resume=True, run_pdf=False)
        assert second["status"] == "succeeded"
        assert pipeline.priority_learning is None
        assert pipeline.source.priority_learning is None


def test_missing_declared_business_keys_do_not_earn_fallback_reward(tmp_path, learning_site):
    _base, _visits, pages = learning_site
    pages["/"] = ('<article><b>BASE</b><i>0</i><em>base</em></article>'
                  '<a href="/catalog/missing">Missing</a>')
    pages["/catalog/missing"] = "<article><em>cat</em></article>"
    result, visits, records, receipt, _frontier = _run(tmp_path, learning_site, "missing",
                                                       max_pages=2, max_requests=2)
    assert result["status"] == "succeeded"
    assert visits == ["/robots.txt", "/", "/catalog/missing"]
    assert records == ["BASE"]  # missing declared sku/price yields no accepted row at this entry
    assert receipt is not None
    assert receipt["observations"] == 1 and receipt["seen_entities"] == 1
    assert receipt["last_reward"] == 0 and receipt["last_error"] < 0
