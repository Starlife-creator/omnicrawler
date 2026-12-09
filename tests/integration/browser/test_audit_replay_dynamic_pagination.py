"""Real Chromium replays for T05/T08. Only a synthetic loopback server is contacted.

An HTML shell has no rows and no page links. A real fetch delivers each batch and
only then creates DOM rows and a next link (pagination) or arms the scroll trigger.
The independent server log distinguishes document navigation from data requests.
Set OMNICRAWL_BROWSER_TESTS=1 and use an already installed Playwright Chromium.
"""
from __future__ import annotations

import csv
import json
import os
import re
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

import pytest

from omnicrawler.core.config import load_config, validate_config
from omnicrawler.core.runtime_paths import configure_runtime_environment
from omnicrawler.pipeline import Pipeline
from omnicrawler.review.run_compare import compare_runs
from omnicrawler.runtime.live_concurrency import DomainAdmission
from omnicrawler.state import StateStore

pytestmark = pytest.mark.skipif(
    os.environ.get("OMNICRAWL_BROWSER_TESTS") != "1",
    reason="requires installed Playwright Chromium and OMNICRAWL_BROWSER_TESTS=1",
)

BATCHES, PER_BATCH = 10, 10
SCROLL_STEPS, PAUSE_MS = 12, 250


def _shell(batch, *, scrolling):
    # A batch adds more than a viewport of height. A single move to the old
    # bottom cannot load all remaining batches without further real scrolling.
    page = """<!doctype html><meta charset=utf-8><link rel=icon href="data:,">
<style>body{margin:0}article{min-height:170px}</style>
<main id="rows"></main><nav id="links"></nav><script>
const list=document.querySelector('#rows');
let cursor=FIRST, busy=false;
async function append(){
  if(!cursor || busy) return;
  busy=true;
  const response=await fetch('/data/'+cursor);
  if(!response.ok) throw new Error('fixture data not delivered');
  const payload=await response.json();
  for(const row of payload.rows){
    const item=document.createElement('article');
    const id=document.createElement('b'); id.className='key'; id.textContent=row.key;
    const label=document.createElement('span'); label.className='label'; label.textContent=row.label;
    item.append(id,label); list.append(item);
  }
  cursor=payload.next;
  if(!SCROLLING && cursor){
    const a=document.createElement('a'); a.rel='next'; a.textContent='Next page';
    a.href='/pages/'+cursor; document.querySelector('#links').append(a);
  }
  list.dataset.ready='yes';
  busy=false;
}
append();
if(SCROLLING){
  const maybeLoad=()=>{
    if(window.scrollY>0 && window.scrollY+innerHeight>=document.documentElement.scrollHeight-8) append();
  };
  addEventListener('scroll',maybeLoad,{passive:true});
  setInterval(maybeLoad,30);
}
</script>"""
    return page.replace("FIRST", str(batch)).replace("SCROLLING", "true" if scrolling else "false")


@pytest.fixture(scope="module")
def sample_server():
    requests = []
    failure: dict[str, Any] = {"page": None, "status": 503}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            path = urlsplit(self.path).path
            status, mime = 200, "text/html; charset=utf-8"
            match = re.fullmatch(r"/(data|pages)/(\d+)", path)
            if path == "/robots.txt":
                mime, body = "text/plain", "User-agent: *\nAllow: /\n"
            elif path == "/redirect":
                status, body = 302, ""
            elif path == "/healthy":
                body = """<!doctype html><link rel=icon href="data:,"><main id="rows"></main><script>
                fetch('/noncritical').then(r=>{
                  const list=document.querySelector('#rows');
                  list.innerHTML='<article><b class="key">OK</b><span class="label"></span></article>';
                  list.querySelector('.label').textContent='Main document saw '+r.status;
                  list.dataset.ready='yes';
                });
                </script>"""
            elif path == "/noncritical":
                status, mime, body = 503, "application/json", '{"error":"optional sample"}'
            elif path == "/scroll":
                body = _shell(1, scrolling=True)
            elif match and 1 <= (batch := int(match[2])) <= BATCHES:
                if match[1] == "data":
                    mime = "application/json"
                    start = (batch - 1) * PER_BATCH + 1
                    body = json.dumps({
                        "rows": [{"key": f"ID-{i:03}", "label": f"Value {i:03}"}
                                 for i in range(start, start + PER_BATCH)],
                        "next": batch + 1 if batch < BATCHES else None,
                    })
                elif batch == failure["page"]:
                    status, body = failure["status"], '<h1 id="unavailable">Fixture unavailable</h1>'
                else:
                    body = _shell(batch, scrolling=False)
            else:
                status, body = 404, "Not a fixture route"
            data = body.encode()
            requests.append((path, status))
            self.send_response(status)
            if path == "/redirect":
                self.send_header("Location", "/healthy")
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", requests, failure
        finally:
            server.shutdown()
            thread.join(timeout=5)


@pytest.fixture
def sample(sample_server):
    # Identical origin/URL serves the control and treatment, even though their
    # workspaces, browser instances, and persisted records are fresh.
    _, requests, failure = sample_server
    requests.clear()
    failure.update(page=None, status=503)
    return sample_server


def _run(directory, site, route, budget, actions, *, revisit=False, retries=0):
    base, requests, _ = site
    directory.mkdir(exist_ok=True)
    workspace = directory / "work"
    task = {
        "project": {"name": "audit-browser", "workspace": str(workspace)},
        "source": {"kind": "browser", "seeds": [base + route], "follow_xpath": "//a[@rel='next']/@href"},
        "crawl": {"max_depth": BATCHES, "max_pages": budget, "max_requests": budget,
                  "same_host": True, "concurrency": 1},
        "http": {"respect_robots": True, "allow_private_network": True, "delay_seconds": 0, "retries": retries},
        "egress": {"allowed_domains": ["127.0.0.1"], "allowed_ports": [urlsplit(base).port]},
        "browser": {"engine": "playwright", "headless": True, "pool_size": 1, "wait_until": "load",
                    "actions": actions},
        "extract": {"mode": "html", "item_selector": "article", "fields": {
            "key": {"selector": ".key", "type": "text", "required": True},
            "label": {"selector": ".label", "type": "text", "required": True}}},
        "outputs": {"jsonl": True, "csv": True, "xlsx": False, "parquet": False},
    }
    if revisit:
        task["updates"] = {"enabled": True, "revisit_completed": True, "use_conditional_requests": False,
                           "identity_fields": ["key"]}
        task["incremental"] = {"skip_unchanged": False}
    cfg_path = directory / "task.yaml"
    cfg_path.write_text(json.dumps(task), encoding="utf-8")
    cfg = load_config(cfg_path)
    assert not validate_config(cfg, strict=True)[0]
    configure_runtime_environment()
    started = time.perf_counter()
    with Pipeline(cfg) as pipeline:
        result = pipeline.run(run_pdf=False)
        run_id = result["run_id"]
        rows = pipeline.state.rows("select source_url, data_json from records where run_id=?", (run_id,))
        errors = [dict(r) for r in pipeline.state.rows("select * from errors where run_id=?", (run_id,))]
        frontier = {urlsplit(r["url"]).path: r["status"]
                    for r in pipeline.state.rows("select url, status from frontier")}
        checkpoints = {
            urlsplit(r["url"]).path: {"status": r["status"], **json.loads(r["payload_json"])}
            for r in pipeline.state.rows(
                "select f.url,c.status,c.payload_json from frontier f join stage_checkpoints c "
                "on c.idempotency_key='step:' || f.fingerprint where c.run_id=? and c.stage='fetch'", (run_id,),
            )
        }
    elapsed = time.perf_counter() - started
    emitted = [json.loads(line) for line in (workspace / "output/records.jsonl").read_text("utf-8").splitlines()]
    with (workspace / "output/records.csv").open(encoding="utf-8-sig", newline="") as stream:
        table = list(csv.DictReader(stream))
    observed = {
        "status": result["status"], "processed": result["processed"], "seconds": round(elapsed, 4),
        "run_id": run_id, "budget": budget, "frontier": frontier, "requests": requests[:],
        "fetch_steps": checkpoints,
        "errors": errors, "sqlite_rows": len(rows), "jsonl_rows": len(emitted), "csv_rows": len(table),
    }
    (directory / "receipt.json").write_text(json.dumps(observed, ensure_ascii=False, indent=2), encoding="utf-8")
    return observed, rows, emitted, table


def _assert_delivery(run, base, count, *, scrolling):
    outcome, rows, emitted, table = run
    # Construct truth independently of parsed responses, compare every cell,
    # duplicate count, and the row's provenance, not just the reported UI total.
    truth: Counter[tuple[str, str, str]] = Counter()
    for i in range(1, count + 1):
        source = base + ("/scroll" if scrolling else f"/pages/{(i - 1) // PER_BATCH + 1}")
        truth[(f"ID-{i:03}", f"Value {i:03}", source)] += 1
    stored = Counter((data["key"], data["label"], r["source_url"])
                     for r in rows for data in (json.loads(r["data_json"]),))
    exported = Counter((r["data"]["key"], r["data"]["label"], r["source_url"]) for r in emitted)
    assert stored == exported == truth
    assert Counter((r["key"], r["label"]) for r in table) == Counter((k, v) for k, v, _ in truth)
    return outcome


_READY = {"action": "wait_for", "selector": "#rows[data-ready=yes]", "timeout_ms": 8000}


@pytest.mark.parametrize("scroll", [False, True], ids=["no-scroll", "with-scroll"])
def test_single_document_fetches_ten_batches_only_after_scrolling(tmp_path, sample, scroll):
    base, requests, _ = sample
    # Same page/request ceiling and observation duration; only the positive arm
    # moves the viewport. Cursor endpoints are never seeds or page navigations.
    action = ({"action": "scroll_bottom", "times": SCROLL_STEPS, "pause_ms": PAUSE_MS} if scroll else
              {"action": "wait_ms", "value": str(SCROLL_STEPS * PAUSE_MS)})
    count = (BATCHES if scroll else 1) * PER_BATCH
    run = _run(tmp_path, sample, "/scroll", 1, [_READY, action])
    result = _assert_delivery(run, base, count, scrolling=True)
    assert result["status"] == "succeeded" and not result["errors"]
    assert result["processed"] == 1 and result["frontier"] == {"/scroll": "done"}
    assert [(p, s) for p, s in requests if p != "/robots.txt"] == [
        ("/scroll", 200), *((f"/data/{i}", 200) for i in range(1, count // PER_BATCH + 1))]


@pytest.mark.parametrize(("mode", "budget", "documents", "count"), [
    ("natural-end", BATCHES + 2, 10, 100),
    ("budget-cap", 3, 3, 30),
    ("last-page-error", BATCHES + 2, 10, 90),
])
def test_rendered_next_pagination_end_cap_and_partial_error(tmp_path, sample, mode, budget, documents, count):
    base, requests, fault = sample
    if mode == "last-page-error":
        fault["page"] = BATCHES
    # The HTTP error page has no success selector. Its main-document status
    # must take precedence without a second navigation to wait for a missing row.
    run = _run(tmp_path, sample, "/pages/1", budget, [_READY])
    result = _assert_delivery(run, base, count, scrolling=False)
    expected_docs = [(f"/pages/{i}", 503 if i == fault["page"] else 200) for i in range(1, documents + 1)]
    assert [(p, s) for p, s in requests if p.startswith("/pages/")] == expected_docs
    assert [(p, s) for p, s in requests if p.startswith("/data/")] == [
        (f"/data/{i}", 200) for i in range(1, count // PER_BATCH + 1)]
    frontier = result["frontier"]
    assert {p for p, state in frontier.items() if state == "done"} == {f"/pages/{i}" for i in range(1, count // PER_BATCH + 1)}
    if mode == "last-page-error":
        assert result["status"] == "partial_success" and result["errors"], result
        assert frontier["/pages/10"] == "failed"
        assert result["processed"] == 9
        assert [(e["url"], e["stage"]) for e in result["errors"]] == [(base + "/pages/10", "fetch")]
        assert "HTTP 503" in result["errors"][0]["message"]
        step = result["fetch_steps"]["/pages/10"]
        assert (step["status"], step["http_status"]) == ("failed", 503) and step["response_bytes"] > 0
    else:
        assert result["status"] == "succeeded" and not result["errors"]
        assert {p for p, state in frontier.items() if state == "pending"} == ({"/pages/4"} if mode == "budget-cap" else set())


def test_redirected_healthy_document_is_not_failed_by_an_optional_xhr(tmp_path, sample):
    base, requests, _ = sample
    result, rows, emitted, table = _run(tmp_path, sample, "/redirect", 1, [_READY])
    assert result["status"] == "succeeded" and not result["errors"]
    assert [(p, s) for p, s in requests if p != "/robots.txt"] == [
        ("/redirect", 302), ("/healthy", 200), ("/noncritical", 503)]
    step = result["fetch_steps"]["/redirect"]
    assert (step["status"], step["http_status"]) == ("succeeded", 200)
    assert len(rows) == len(emitted) == len(table) == 1
    expected = {"key": "OK", "label": "Main document saw 503"}
    assert json.loads(rows[0]["data_json"]) == emitted[0]["data"] == expected
    assert table[0]["label"] == expected["label"] and emitted[0]["source_url"] == base + "/healthy"


def test_failed_last_page_does_not_confirm_ten_previous_rows_deleted(tmp_path, sample):
    base, requests, fault = sample
    before = _run(tmp_path, sample, "/pages/1", BATCHES + 2, [_READY], revisit=True)
    first = _assert_delivery(before, base, 100, scrolling=False)
    assert first["status"] == "succeeded"
    (tmp_path / "receipt.json").rename(tmp_path / "before-error.json")
    requests.clear()
    fault["page"] = BATCHES
    after = _run(tmp_path, sample, "/pages/1", BATCHES + 2, [_READY], revisit=True)
    last = _assert_delivery(after, base, 90, scrolling=False)
    assert last["status"] == "partial_success"
    with StateStore(tmp_path / "work/state.sqlite3") as state:
        diff = compare_runs(state, first["run_id"], last["run_id"])
        assert (diff["removed"], diff["possibly_removed"]) == (0, 10)
        assert not state.rows("select 1 from stage_checkpoints where stage='record_deletion'")
        assert not state.rows("select 1 from semantic_changes where change_type='removed'")


def test_rate_limited_document_obeys_one_navigation_and_signals_admission(tmp_path, sample, monkeypatch):
    base, requests, fault = sample
    fault.update(page=BATCHES, status=429)
    observations = []
    original = DomainAdmission.observe

    def observe(self, latency, **kwargs):
        answer = original(self, latency, **kwargs)  # Keep the real admission controller in the path.
        if kwargs.get("domain"):
            observations.append((kwargs["domain"], kwargs.get("failed", False), kwargs.get("rate_limited", False)))
        return answer

    monkeypatch.setattr(DomainAdmission, "observe", observe)
    run = _run(tmp_path, sample, "/pages/1", BATCHES + 2, [_READY], retries=3)
    result = _assert_delivery(run, base, 90, scrolling=False)
    # Rendering cannot yet honor the origin's Retry-After clock. Do not turn
    # the configured max attempts into immediate extra navigations.
    assert [status for path, status in requests if path == "/pages/10"] == [429]
    assert result["status"] == "partial_success" and result["frontier"]["/pages/10"] == "failed"
    assert len(result["errors"]) == 1 and not result["errors"][0]["retryable"]
    assert result["fetch_steps"]["/pages/10"]["http_status"] == 429
    assert len(observations) == BATCHES
    assert observations[:-1] == [(observations[-1][0], False, False)] * (BATCHES - 1)
    assert observations[-1][1:] == (True, True)
