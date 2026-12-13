"""Anonymous terminal HTML: real loopback HTTP, local Chromium and business truth."""
from __future__ import annotations

import json
import os
import threading
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import pytest

from omnicrawler.core.config import load_config, validate_config
from omnicrawler.pipeline import Pipeline

pytestmark = pytest.mark.skipif(os.environ.get("OMNICRAWL_BROWSER_TESTS") != "1", reason="requires local Chromium")


def _page(index, *, kind="full", price="12"):
    intro = "<p>An ordinary catalogue has useful descriptive text even when a required price is not yet visible.</p>"
    body = f'<!doctype html><html><body>{intro}<a href="/detail/{index}">detail</a>'
    if kind == "empty":
        return body + '<p class="empty">No products</p></body></html>'
    for row in range(1 + int(index % 10 == 0 or index in {91, 92, 93})):
        sku = f"{index}-{row}"
        values = f'<b class="price">{price}</b><em>yes</em>' if kind == "full" else ""
        body += f'<article><h2>{sku}</h2><span>retail</span>{values}</article>'
    if kind in {"gap", "changed", "conflict"}:
        body += """<script>
            for (const row of document.querySelectorAll("article")) {
                row.insertAdjacentHTML("beforeend",'<b class="price">12</b><em>yes</em>');
            }
            </script>"""
        if kind == "conflict":
            body += '<script>document.querySelector("h2").textContent="other"</script>'
    if kind == "insufficient":
        body += "<script>document.title='ready'</script>"
    return body + "</body></html>"


@pytest.fixture
def fixture_site(tmp_path):
    pages, hits, calls = {}, [], {}

    class Local(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            hits.append((self.path, self.headers.get("If-None-Match")))
            if self.path == "/robots.txt":
                body, mime = b"User-agent: *\nAllow: /\n", "text/plain"
            elif self.path in pages:
                if self.path in calls and calls[self.path](self):
                    return
                body, mime = pages[self.path].encode(), "text/html"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("ETag", '"catalog"')
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Local) as server:
        root = f"http://127.0.0.1:{server.server_port}"
        task = {
            "project": {"name": "catalog", "task_id": "field-gaps", "workspace": str(tmp_path / "work")},
            "source": {"kind": "crawl", "seeds": []},
            "crawl": {"max_depth": 0, "max_pages": 100, "max_requests": 100,
                      "allow_domains": ["127.0.0.1"], "concurrency": 1},
            "http": {"respect_robots": True, "robots_fail_closed": True, "allow_private_network": True,
                     "delay_seconds": 0, "retries": 0, "render_missing_fields": ["price", "stock"]},
            "egress": {"allowed_domains": ["127.0.0.1"], "allowed_ports": [server.server_port],
                       "maximum_requests": 111},
            "browser": {"engine": "playwright", "headless": True, "pool_size": 1,
                        "wait_until": "load", "capture_api_responses": False},
            "extract": {"mode": "html", "item_selector": "article",
                        "fields": {"sku": {"selector": "h2", "required": True},
                                   "category": {"selector": "span", "required": True},
                                   "price": {"selector": "b.price", "required": True},
                                   "stock": {"selector": "em", "required_if": {"field": "category", "equals": "retail"}}},
                        "processor_options": {"collection_contract": {"empty_selector": "p.empty"}}},
            "updates": {"identity_fields": ["sku"]},
            "outputs": {"jsonl": True, "verify_jsonl": True, "csv": False, "xlsx": False},
        }
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()

        def run(*, cancel=False, effects=None):
            task["source"]["seeds"] = [root + path for path in pages]
            path = tmp_path / "task.yaml"
            path.write_text(json.dumps(task), encoding="utf-8")
            cfg = load_config(path)
            with Pipeline(cfg) as pipe:
                if effects is not None:
                    from omnicrawler.extraction.extractors import HTMLProcessor

                    class Observer(HTMLProcessor):
                        def process(self, result):
                            effects.append(result.final_url)
                            return super().process(result)

                    pipe.registry.processors["html"] = Observer
                if cancel:
                    def stop(handler):
                        if hits.count((handler.path, None)) == 2:
                            pipe.run_control.request_stop()
                    calls["/1"] = stop
                database = pipe.state
                with (
                    patch.object(database, "save_discovery_edges", wraps=database.save_discovery_edges) as edges,
                    patch.object(database, "track_semantic_changes", wraps=database.track_semantic_changes) as notices,
                    patch.object(database, "save_record_observation", wraps=database.save_record_observation) as writes,
                ):
                    result = pipe.run()
                rid = (result["run_id"],)
                records = database.rows("SELECT data_json FROM records WHERE run_id=?", rid)
                checks = database.rows("SELECT stage, idempotency_key, payload_json FROM stage_checkpoints WHERE run_id=?", rid)
                responses = database.rows("SELECT status_code FROM responses WHERE run_id=?", rid)
                events = database.rows("SELECT event_id, status FROM target_deliveries")
                observed = Counter(row["stage"] for row in checks)
                observed.update(edge_writes=edges.call_count, notification_checks=notices.call_count,
                                observation_writes=writes.call_count)
                for row in checks:
                    if row["stage"] == "field_render":
                        payload = json.loads(row["payload_json"])
                        key = row["idempotency_key"].removeprefix("step:")
                        assert payload["parent_id"] == "fetch:" + key
                        assert payload["step_id"] == "field_render:" + key
                        assert payload["duration_seconds"] >= 0
                        assert any(p["stage"] == "fetch" and p["idempotency_key"] == "step:" + key for p in checks)
                empty = sum(json.loads(row["payload_json"]).get("collection_state") == "confirmed_empty"
                            for row in checks if row["stage"] == "extract")
                attempts = pipe.egress.snapshot().requests
                print(json.dumps({"status": result["status"], "processed": result["processed"],
                                  "rows": len(records), "responses": len(responses), "edges": observed["discovery_edge"],
                                  "field_steps": observed["field_render"], "edge_writes": observed["edge_writes"],
                                  "notice_checks": observed["notification_checks"], "events": len(events), "empty": empty, "errors": result["errors"], "egress": attempts,
                                  "requests": hits, "validation": validate_config(cfg, strict=True)[0]}))
                return (result, [json.loads(row["data_json"]) for row in records], observed, empty,
                        [r["status_code"] for r in responses], events, attempts, cfg)

        try:
            yield task, pages, hits, calls, run
        finally:
            server.shutdown()
            thread.join(5)


def test_render_only_real_missing_fields_once_per_http_page(fixture_site):
    _task, pages, hits, _calls, run = fixture_site
    truth = {}
    for number in range(100):
        kind = "full" if number < 80 else "empty" if number < 90 else "gap"
        pages[f"/{number}"] = _page(number, kind=kind)
        if kind != "empty":
            for row in range(2 if number in {*range(0, 80, 10), 90, 91, 92, 93} else 1):
                key = f"{number}-{row}"
                truth[key] = {"sku": key, "category": "retail", "price": "12", "stock": "yes"}
    result, rows, observed, empty, statuses, events, attempts, cfg = run()
    assert result["status"] == "succeeded" and result["processed"] == 100 and not result["errors"]
    assert len(rows) == len(truth) and {r["sku"]: r for r in rows} == truth
    assert Counter(path for path, _ in hits) == {"/robots.txt": 1, **{f"/{i}": 1 + (i >= 90) for i in range(100)}}
    assert empty == 10 and statuses == [200] * 100 and not events
    assert observed["discovery_edge"] == observed["record_observation"] == 100
    assert observed["edge_writes"] == observed["observation_writes"] == 100 and observed["field_render"] == 10
    assert attempts == len(hits) == 111
    assert not validate_config(cfg, strict=True)[0]
    published = (cfg.workspace / "output/records.jsonl").read_bytes().splitlines()
    assert len(published) == len(truth) and {json.loads(row)["data"]["sku"]: json.loads(row)["data"]
                                           for row in published} == truth


@pytest.mark.parametrize("reason", ["off", "unspecified"])
def test_no_field_upgrade_without_explicit_permission(fixture_site, reason):
    task, pages, hits, _, run = fixture_site
    pages["/1"] = _page(1, kind="gap")
    if reason == "off":
        task["http"]["auto_browser_fallback"] = False
    else:
        del task["http"]["render_missing_fields"]
    _, rows, _, _, _, _, _, _ = run()
    assert [path for path, _ in hits] == ["/robots.txt", "/1"]
    assert len(rows) == 1 and "price" not in rows[0]


@pytest.mark.parametrize("reason", ["insufficient", "conflict", "changed", "cancel", "budget"])
def test_failed_or_cancelled_render_is_not_a_new_delivery(fixture_site, reason):
    task, pages, hits, calls, run = fixture_site
    pages["/1"] = _page(1, price="99")
    *_, cfg = run()
    output = cfg.workspace / "output"
    old = {path: path.read_bytes() for path in (output / "records.jsonl", output / "summary.json")}
    hits.clear()
    pages["/1"] = _page(1, kind="gap" if reason in {"cancel", "budget"} else reason)
    task["http"]["retries"] = 2
    if reason == "budget":
        # After robots exactly three physical requests remain: page 1, proof 1, page 2.
        pages["/2"] = _page(2, kind="gap")
        task["egress"]["maximum_requests"] = 4
    if reason == "changed":
        def drift(handler):
            if hits.count((handler.path, None)) == 2:
                pages["/1"] = _page(1, price="987")
        calls["/1"] = drift
    result, rows, observed, _, _, events, attempts, _ = run(cancel=reason == "cancel")
    if reason == "budget":
        assert result["status"] == "partial_success"
        assert [path for path, _ in hits] == ["/robots.txt", "/1", "/1", "/2"]
        assert len(rows) == observed["discovery_edge"] == 1
    else:
        assert result["status"] == ("cancelled" if reason == "cancel" else "failed")
        assert [path for path, _ in hits] == ["/robots.txt", "/1", "/1"]
        assert not rows and not observed["discovery_edge"]
    assert observed["field_render"] in {1, 2}
    assert attempts == len(hits) and not events
    assert all(path.read_bytes() == data for path, data in old.items())


def test_gap_notification_is_queued_once_and_not_sent(fixture_site, monkeypatch):
    from omnicrawler.services import record_notifications

    monkeypatch.setattr(record_notifications, "dispatch", lambda *_a, **_k: {"status": "test_no_send"})
    task, pages, hits, _, run = fixture_site
    task["updates"]["notifications"] = {"enabled": True, "webhook_url": "http://127.0.0.1:1/unused"}
    pages["/1"] = _page(1, price="98")
    assert not run()[5]
    hits.clear()
    pages["/1"] = _page(1, kind="gap")
    result, rows, observed, _, _, events, _, _ = run()
    assert result["status"] == "succeeded" and rows[0]["price"] == "12"
    assert len(events) == 1 and events[0]["status"] == "pending"
    assert observed["record_observation"] == observed["discovery_edge"] == 1
    assert observed["notification_checks"] == observed["edge_writes"] == observed["field_render"] == 1
    assert [path for path, _ in hits] == ["/robots.txt", "/1", "/1"]


@pytest.mark.parametrize("variant", ["fresh", "new-extractor", "new-document", "unbound", "mismatch"])
def test_conditional_reuse_requires_fresh_binding(fixture_site, variant):
    task, pages, hits, calls, run = fixture_site
    task["source"]["kind"] = "static_html"
    task["updates"].update(enabled=True, revisit_completed=True)
    html = _page(1, price="99").replace("</body>", """
        <script>document.querySelector('article').insertAdjacentHTML('beforeend',
            '<b class="new-price">12</b>')</script></body>""")
    pages["/1"] = html
    if variant != "unbound":
        assert run()[1][0]["price"] == "99"
        hits.clear()
    if variant == "new-extractor":
        task["extract"]["fields"]["price"]["selector"] = "b.new-price"
    if variant == "new-document":
        pages["/1"] = _page(1, kind="gap")

    def conditional(handler):
        if variant != "new-document" and (variant == "unbound" or handler.headers.get("If-None-Match")):
            handler.send_response(304)
            handler.send_header("ETag", '"stale"' if variant == "mismatch" else '"catalog"')
            handler.end_headers()
            return True
        return False

    calls["/1"] = conditional
    result, rows, observed, _, statuses, events, attempts, _ = run()
    expected = [("/robots.txt", None), ("/1", None if variant == "unbound" else '"catalog"')]
    if variant in {"unbound", "mismatch"}:
        assert result["status"] == "failed" and not rows and not observed["record_observation"]
    else:
        assert result["status"] == "succeeded" and observed["record_observation"] == 1
        if variant == "fresh":
            assert not rows and statuses == [304]
        else:
            assert len(rows) == 1 and rows[0]["price"] == "12"
            assert statuses == ([304, 200] if variant == "new-extractor" else [200])
            expected += [("/1", None)] * (2 if variant == "new-extractor" else 1)
    assert hits == expected and attempts == len(hits) and not events


def test_no_duplicate_processing_or_new_network_targets(fixture_site):
    _task, pages, hits, _, run = fixture_site
    pages["/1"] = _page(1, kind="gap").replace("</body>", '<img src="/unrelated"></body>')
    effects = []
    result, _, _, _, _, _, _, _ = run(effects=effects)
    assert result["status"] == "succeeded" and len(effects) == 1
    assert hits == [("/robots.txt", None), ("/1", None)]
    hits.clear()
    result, rows, _, _, _, _, _, _ = run()
    assert result["status"] == "succeeded" and rows[0]["stock"] == "yes"
    assert hits == [("/robots.txt", None), ("/1", None), ("/1", None)]


def test_optional_field_and_non_executable_payload_never_gain_a_render(fixture_site):
    _task, pages, hits, _, run = fixture_site
    pages["/1"] = _page(1).replace("retail", "unavailable").replace("<em>yes</em>", "")
    result, rows, _, _, _, _, _, _ = run()
    assert result["status"] == "succeeded" and rows[0]["category"] == "unavailable"
    assert hits == [("/robots.txt", None), ("/1", None)]
    hits.clear()
    pages["/1"] = _page(1, kind="absent").replace("</body>", '<script type="application/json">{}</script></body>')
    result, rows, _, _, _, _, _, _ = run()
    assert result["status"] == "failed" and not rows
    assert hits == [("/robots.txt", None), ("/1", None)]
