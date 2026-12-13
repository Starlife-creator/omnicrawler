"""A seen cursor or detail is not a committed batch. All HTTP is synthetic loopback."""
from __future__ import annotations

import json
import sqlite3
import threading
from collections import Counter
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yaml

from omnicrawler.core.config import load_config
from omnicrawler.pipeline import Pipeline


@pytest.fixture
def pages():
    hits = []
    detail_started = threading.Event()
    later_page = threading.Event()
    changed = {"target": "obsolete", "overlap": False, "fault": ""}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path
            link = ""
            code = 200
            if path == "/robots.txt":
                body, kind = b"User-agent: *\nAllow: /\n", "text/plain"
            elif path.startswith("/api"):
                hits.append(path)
                token = changed["target"] if path == "/api" else None
                if not token and changed["fault"] == "expired":
                    code = 410
                key = "first-" + str(token) if token else path
                body = json.dumps({"items": [{"key": key}], "next": token}).encode()
                kind = "application/json"
            else:
                hits.append(path)
                group, section, page = path.strip("/").split("/")
                number = int(page)
                html = f"<article><b>{path}</b></article>"
                if section == "list":
                    html += f'<a href="/{group}/detail/{number}">Detail</a>' * 2
                    if number < 10:
                        link = f'</{group}/list/{number + 1}>; rel="next"'
                        if changed.get("same_href"):
                            html += f'<a href="/{group}/list/{number + 1}">More</a>'
                    if group == "a" and number == 2 and changed["overlap"]:
                        if detail_started.wait(4):
                            later_page.set()
                    if group == "a" and number == changed.get("fault_at", 10):
                        if changed["fault"] == "repeat":
                            link = '</a/list/5>; rel="next"'
                        elif changed["fault"] == "expired":
                            code = 410
                        elif changed["fault"] == "server":
                            code = 503
                elif path == "/a/detail/1" and changed["overlap"]:
                    detail_started.set()
                    later_page.wait(4)
                body, kind = html.encode(), "text/html; charset=utf-8"
            self.send_response(code)
            if link:
                self.send_header("Link", link)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", hits, changed, later_page
        finally:
            server.shutdown()
            thread.join(timeout=5)


def config(root, pages, *, api=True, concurrency=1):
    base = pages[0]
    source = ({"kind": "rest", "seeds": [base + "/api"],
               "pagination": {"next_path": "$.next", "parameter": "cursor"}} if api else
              {"kind": "crawl", "seeds": [base + "/a/list/1", base + "/b/list/1"],
               "pagination": {"type": "link-header"}})
    extract = ({"mode": "json", "item_path": "$.items[*]", "fields": {"key": {"path": "key"}}} if api else
               {"mode": "html", "item_selector": "article", "fields": {"key": {"selector": "b"}}})
    task = {"project": {"name": "chain", "workspace": str(root / "work")},
            "source": source, "extract": extract,
            "crawl": {"max_pages": 50, "max_depth": 12, "concurrency": concurrency,
                      "allow_domains": ["127.0.0.1"]},
            "http": {"respect_robots": True, "delay_seconds": 0, "allow_private_network": True, "retries": 0},
            "outputs": {"jsonl": True, "csv": False, "xlsx": False}}
    root.mkdir(parents=True, exist_ok=True)
    path = root / "task.yaml"
    path.write_text(yaml.safe_dump(task), encoding="utf-8")
    return load_config(path)


def records(cfg):
    return [json.loads(line) for line in (cfg.workspace / "output/records.jsonl").read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize("boundary", ["before_parent", "after_parent", "after_checkpoint"])
def test_interrupted_page_cannot_publish_obsolete_continuation(pages, tmp_path, monkeypatch, boundary):
    base, hits, changed, _ = pages
    cfg = config(tmp_path, pages, concurrency=3)
    with Pipeline(cfg) as pipeline:
        output = cfg.workspace / "output/records.jsonl"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"verified predecessor\n")
        state = pipeline.state
        original_done, original_checkpoint = state.mark_done, state.save_checkpoint
        seen = []

        def interrupt():
            # A second reader has no access to this writer's uncommitted transaction.
            with closing(sqlite3.connect(state.path)) as reader:
                seen.extend(reader.execute("SELECT url,status FROM frontier ORDER BY id").fetchall())
            raise KeyboardInterrupt

        def done(key, **kwargs):
            if boundary == "before_parent":
                interrupt()
            count = original_done(key, **kwargs)
            if boundary == "after_parent":
                interrupt()
            return count

        def checkpoint(run_id, stage, key, payload, **kwargs):
            original_checkpoint(run_id, stage, key, payload, **kwargs)
            if boundary == "after_checkpoint" and stage == "fetch" and not key.startswith("step:"):
                interrupt()

        monkeypatch.setattr(state, "mark_done", done)
        monkeypatch.setattr(state, "save_checkpoint", checkpoint)
        with pytest.raises(KeyboardInterrupt):
            pipeline.run()
        assert hits == ["/api"] and output.read_bytes() == b"verified predecessor\n"
        assert seen == [(base + "/api", "in_progress")]
        assert state.conn.execute(
            "SELECT json_extract(payload_json,'$.enqueued') FROM stage_checkpoints WHERE stage='discover'",
        ).fetchone()[0] == 0
        assert not state.conn.execute("SELECT 1 FROM stage_checkpoints WHERE stage='fetch' "
                                      "AND idempotency_key NOT LIKE 'step:%'").fetchall()
        assert not state.conn.execute("SELECT 1 FROM stage_checkpoints WHERE stage='discovery_edge'").fetchall()

    changed["target"] = "current"
    with Pipeline(cfg) as resumed:
        result = resumed.run(resume=True)
        assert result["status"] == "succeeded" and result["processed"] == 2
        assert hits == ["/api", "/api", "/api?cursor=current"]
        assert [row["data"]["key"] for row in records(cfg)] == ["first-current", "/api?cursor=current"]
        assert {row["run_id"] for row in records(cfg)} == {result["run_id"]}


@pytest.mark.parametrize("same_href", [False, True])
def test_two_ten_batch_chains_keep_details_parallel_and_advance_once(pages, tmp_path, same_href):
    _, hits, changed, overlap = pages
    expected = {f"/{chain}/{part}/{i}" for chain in "ab" for part in ("list", "detail") for i in range(1, 11)}
    for n in (1, 5):
        hits.clear()
        changed["overlap"] = n > 1
        changed["same_href"] = same_href
        cfg = config(tmp_path / str(n), pages, api=False, concurrency=n)
        with Pipeline(cfg) as pipeline:
            outcome = pipeline.run()
            assert outcome["status"] == "succeeded" and outcome["processed"] == 40
            assert Counter(hits) == Counter(expected)
            assert Counter(row["data"]["key"] for row in records(cfg)) == Counter(expected)
            for group in "ab":
                assert [url for url in hits if f"/{group}/list/" in url] == [
                    f"/{group}/list/{i}" for i in range(1, 11)
                ]
            if n > 1:
                assert overlap.is_set()
            # Identity comes from the claimed request, not a cursor string.
            db = pipeline.state.conn
            assert db.execute("SELECT COUNT(*) FROM stage_checkpoints WHERE run_id=? AND stage='discovery_edge' "
                              "AND status='enqueued'", (outcome["run_id"],)).fetchone()[0] == 38
            for g in "ab":
                rows = db.execute(
                    "SELECT f.fingerprint,c.payload_json FROM frontier f JOIN stage_checkpoints c "
                    "ON f.fingerprint=c.idempotency_key WHERE c.run_id=? AND c.stage='fetch' AND f.url LIKE ? "
                    "ORDER BY f.depth", (outcome["run_id"], pages[0] + "/" + g + "/list/%"),
                ).fetchall()
                assert len(rows) == 10
                for i, (_, payload) in enumerate(rows):
                    note = json.loads(payload)
                    assert note["chain_id"] == rows[0][0] and note["sequence"] == i + 1
                    assert note.get("prerequisite") == (rows[i - 1][0] if i else None)


@pytest.mark.parametrize("fault", ["repeat", "expired", "server"])
def test_failed_batch_never_releases_its_detail(pages, tmp_path, fault):
    _, hits, changed, _ = pages
    changed["fault"] = fault
    cfg = config(tmp_path, pages, api=False, concurrency=4)
    with Pipeline(cfg) as pipeline:
        outcome = pipeline.run()
        assert outcome["status"] != "succeeded" and outcome["errors"] > 0
        assert "/a/detail/10" not in hits and hits.count("/b/detail/10") == 1
        assert not pipeline.state.conn.execute(
            "SELECT 1 FROM frontier WHERE url LIKE '%/a/detail/10'",
        ).fetchone()
        assert len(hits) == len(set(hits))


def test_cancel_resumes_only_published_successor_and_keeps_prior_artifact(pages, tmp_path):
    _, hits, _, _ = pages
    cfg = config(tmp_path, pages)
    output = cfg.workspace / "output/records.jsonl"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(b"previous delivery\n")
    with Pipeline(cfg) as pipeline:
        first = pipeline.run(should_stop=lambda: bool(hits))
        assert first["status"] == "cancelled"
        assert output.read_bytes() == b"previous delivery\n"
        assert hits == ["/api"]
    with Pipeline(cfg) as pipeline:
        second = pipeline.run(resume=True)
        assert second["status"] == "succeeded" and second["processed"] == 1
        assert hits == ["/api", "/api?cursor=obsolete"]
        # A resume remains an incremental delivery, not a merger of old runs.
        assert [row["run_id"] for row in records(cfg)] == [second["run_id"]]
        assert [row["data"]["key"] for row in records(cfg)] == ["/api?cursor=obsolete"]


def test_processor_child_waits_for_parent_acceptance_and_same_body_retry(pages, tmp_path, monkeypatch):
    from omnicrawler.core.models import CrawlRequest
    from omnicrawler.extraction.extractors import JSONProcessor

    base, hits, _, _ = pages
    cfg = config(tmp_path, pages)
    detail = base + "/api-detail"

    # Inject a local ProcessResult payload at the built-in extraction seam.
    # No arbitrary extension or external side effect is in the replay scope.
    process = JSONProcessor.process

    def with_detail(self, result):
        outcome = process(self, result)
        if result.request.url == base + "/api":
            item = CrawlRequest(detail, depth=1, parent_url=result.final_url, meta={"root_url": result.final_url})
            outcome.requests.extend([item, item])
        return outcome

    monkeypatch.setattr(JSONProcessor, "process", with_detail)
    with Pipeline(cfg) as pipeline:
        state = pipeline.state
        accept = state.save_records
        seen = []

        def inspect(*args, **kwargs):
            with closing(sqlite3.connect(state.path)) as reader:
                seen.append(reader.execute("SELECT COUNT(*) FROM frontier WHERE url=?", (detail,)).fetchone()[0])
            return accept(*args, **kwargs)

        def abort(*args, **kwargs):
            raise KeyboardInterrupt

        monkeypatch.setattr(state, "save_records", inspect)
        monkeypatch.setattr(state, "mark_done", abort)
        with pytest.raises(KeyboardInterrupt):
            pipeline.run()
        assert seen == [0]
        assert hits == ["/api"]
        assert state.conn.execute("SELECT COUNT(*) FROM frontier").fetchone()[0] == 1
    with Pipeline(cfg) as pipeline:
        outcome = pipeline.run(resume=True)
        assert outcome["status"] == "succeeded" and outcome["processed"] == 3
        db = pipeline.state.conn
        assert db.execute("SELECT SUM(json_extract(payload_json,'$.observed_edges')) FROM stage_checkpoints "
                          "WHERE run_id=? AND stage='discovery_inventory'", (outcome["run_id"],)).fetchone()[0] == 3
        assert db.execute("SELECT COUNT(*) FROM stage_checkpoints WHERE run_id=? AND stage='discovery_edge' "
                          "AND status='enqueued'", (outcome["run_id"],)).fetchone()[0] == 2
        assert hits == ["/api", "/api", "/api-detail", "/api?cursor=obsolete"]
        assert [r["data"]["key"] for r in records(cfg)] == [
            "first-obsolete", "/api-detail", "/api?cursor=obsolete",
        ]
        assert {r["run_id"] for r in records(cfg)} == {outcome["run_id"]}


def test_completion_callback_failure_does_not_reopen_a_confirmed_parent(pages, tmp_path):
    _, hits, _, _ = pages
    cfg = config(tmp_path, pages)

    def fail_progress(event, _details):
        if event == "crawl_progress":
            raise RuntimeError("client closed")

    with Pipeline(cfg) as pipeline:
        with pytest.raises(RuntimeError, match="client closed"):
            pipeline.run(callback=fail_progress)
        statuses = pipeline.state.conn.execute("SELECT status FROM frontier ORDER BY id").fetchall()
        assert [row[0] for row in statuses] == ["done", "pending"]
    with Pipeline(cfg) as pipeline:
        assert pipeline.run(resume=True)["processed"] == 1
        assert hits == ["/api", "/api?cursor=obsolete"]


def test_failed_checkpoint_does_not_replace_a_previous_file(pages, tmp_path, monkeypatch):
    _, hits, _, _ = pages
    cfg = config(tmp_path, pages)
    output = cfg.workspace / "output/records.jsonl"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(b"previous delivery\n")
    with Pipeline(cfg) as pipeline:
        state = pipeline.state
        original = state.save_checkpoint

        def checkpoint(run_id, stage, key, payload, **kwargs):
            if stage == "fetch" and not key.startswith("step:"):
                raise sqlite3.OperationalError("checkpoint unavailable")
            original(run_id, stage, key, payload, **kwargs)

        monkeypatch.setattr(state, "save_checkpoint", checkpoint)
        with pytest.raises(RuntimeError, match="page acknowledgement"):
            pipeline.run()
        assert output.read_bytes() == b"previous delivery\n"
        assert hits == ["/api"]
        assert state.conn.execute("SELECT COUNT(*) FROM frontier").fetchone()[0] == 1
    with Pipeline(cfg) as pipeline:
        assert pipeline.run(resume=True)["processed"] == 2
        assert hits == ["/api", "/api", "/api?cursor=obsolete"]


def test_midchain_expiry_stops_until_explicit_retry_and_never_guesses_pages(pages, tmp_path):
    from omnicrawler.runtime.recovery import RecoveryCenter
    from omnicrawler.services.application_service import ApplicationService

    _, hits, changed, _ = pages
    changed.update(fault="expired", fault_at=5)
    cfg = config(tmp_path, pages, api=False, concurrency=4)
    client = ApplicationService(cfg.path)
    first = client.run()
    assert first["status"] == "partial_success"
    first_rows = records(cfg)
    assert {row["run_id"] for row in first_rows} == {first["run_id"]}
    assert "/a/detail/5" not in hits and "/a/list/6" not in hits
    assert hits.count("/a/list/5") == 1 and len(hits) == 29
    center = RecoveryCenter(cfg)
    failed = center.failed_requests()["failures"]
    assert len(failed) == 1 and failed[0]["url"].endswith("/a/list/5")
    # The test server explicitly restores the same issued continuation.
    # This does not invent or claim to refresh a permanently expired token.
    changed["fault"] = ""
    assert center.retry_failed(fingerprints=[failed[0]["fingerprint"]])["retried"] == 1
    recovered = client.run(resume=True)
    assert recovered["status"] == "succeeded" and recovered["processed"] == 12
    last_rows = records(cfg)
    assert {row["run_id"] for row in last_rows} == {recovered["run_id"]}
    expected = {f"/{g}/{part}/{i}" for g in "ab" for part in ("list", "detail") for i in range(1, 11)}
    assert Counter(hits) == Counter(expected) + Counter({"/a/list/5": 1})
    assert Counter(row["data"]["key"] for row in first_rows + last_rows) == Counter(expected)


@pytest.mark.parametrize("mode", ["injected", "configured", "after_extract"])
def test_restarting_cannot_repeat_external_record_or_hook_writes(pages, tmp_path, monkeypatch, mode):
    """Only an in-memory counter, no actual plugin, service or storage target."""
    from omnicrawler.pipeline import core
    from omnicrawler.services.record_sinks import RecordSinkManager

    _, hits, _, _ = pages
    cfg = config(tmp_path, pages)
    calls = []

    class LocalCounter:
        def write(self, _run, request, rows):
            calls.append(request.url)
            return len(rows)

        def close(self):
            pass

    def sink():
        return RecordSinkManager(sinks=[("local-counter", LocalCounter())])

    def create():
        deps = core.PipelineDependencies()
        if mode == "injected":
            deps.record_sinks = sink()
        elif mode == "configured":
            cfg.raw["storage"]["records"]["backends"] = ["local-counter"]
            monkeypatch.setattr(core, "build_record_sink_manager", lambda *_: sink())
        pipeline = Pipeline(cfg, dependencies=deps)
        if mode == "after_extract":
            pipeline.registry.register_hook("after_extract", lambda **ctx: calls.append(ctx["result"].final_url))
        return pipeline

    def interrupt(*_args, **_kwargs):
        raise KeyboardInterrupt

    with create() as pipeline:
        monkeypatch.setattr(pipeline.state, "mark_done", interrupt)
        with pytest.raises(KeyboardInterrupt):
            pipeline.run()
        assert hits == ["/api"] and calls == [pages[0] + "/api"]
    with create() as pipeline:
        result = pipeline.run(resume=True)
        assert result["status"] == "succeeded"
        assert calls == [pages[0] + "/api", pages[0] + "/api?cursor=obsolete"]
        assert not pipeline.state.checkpoint(result["run_id"], "setup", "setup")["payload"].get("page_commit")


def _failures(cfg, capsys, *args):
    from omnicrawler import cli

    capsys.readouterr()
    cli.main(["--json", "recovery", "failures", "-c", str(cfg.path), *args])
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("api", [False, True])
def test_failed_continuation_locates_only_its_confirmed_parent(pages, tmp_path, capsys, api):
    from omnicrawler.runtime.recovery import RecoveryCenter

    _, hits, changed, _ = pages
    changed.update(fault="expired", fault_at=5, target="private-cursor-321")
    cfg = config(tmp_path, pages, api=api, concurrency=2)
    with Pipeline(cfg) as pipeline:
        result = pipeline.run()
        assert result["status"] == "partial_success"
        db = pipeline.state.conn
        (key, meta), = db.execute("SELECT fingerprint,meta_json FROM frontier WHERE status='failed'")
        trail = json.loads(meta)["_api_pagination_seen"]
        assert len(trail) == (1 if api else 4)
        before = list(hits)
        original = (cfg.workspace / "output/records.jsonl").read_bytes()
        queue = [tuple(row) for row in db.execute("SELECT * FROM frontier ORDER BY id")]
        report = _failures(cfg, capsys, "--limit", "1")
        assert "private-cursor-321" not in json.dumps(report)
        item, = report["failures"]
        assert item["fingerprint"] == key and item["reason"] == "HTTP_410"
        assert item["next_action"] == "review_then_select_retry"
        assert item["pagination_position"] == {
            "status": "confirmed_parent", "run_id": result["run_id"], "chain_id": trail[0],
            "parent_fingerprint": trail[-1], "confirmed_sequence": len(trail),
            "failed_sequence": len(trail) + 1,
        }
        assert RecoveryCenter(cfg).failed_requests()["failures"] == [item]
        assert not _failures(cfg, capsys, "--offset", "1")["failures"]
        assert hits == before and [tuple(row) for row in db.execute("SELECT * FROM frontier ORDER BY id")] == queue
        assert (cfg.workspace / "output/records.jsonl").read_bytes() == original


def test_unproven_pagination_position_is_never_inferred_from_http_text(pages, tmp_path):
    from omnicrawler.runtime.recovery import RecoveryCenter

    _, hits, changed, _ = pages
    changed.update(fault="expired", fault_at=5)
    cfg = config(tmp_path, pages, api=False, concurrency=3)
    with Pipeline(cfg) as pipeline:
        rid = pipeline.run()["run_id"]
        db = pipeline.state.conn
        (key, meta), = db.execute("SELECT fingerprint,meta_json FROM frontier WHERE status='failed'")
        parent = json.loads(meta)["_api_pagination_seen"][-1]
        before = list(hits)
        center = RecoveryCenter(cfg)

        def read():
            item, = center.failed_requests()["failures"]
            return item.get("pagination_position")

        def change(sql, params):
            with db:
                assert db.execute(sql, params).rowcount == 1

        assert read()["confirmed_sequence"] == 4
        for stage, ident, field, value in [
            ("setup", "setup", "page_commit", True), ("setup", "setup", "config_sha256", "other"),
            ("fetch", parent, "sequence", 3), ("fetch", parent, "status", 304), ("fetch", parent, "status", 200.0),
            ("fetch", parent, "prerequisite", "0" * 64), ("fetch", parent, "chain_id", key),
            ("discover", "step:" + parent, "next_request_sha256", "0" * 64),
            ("discover", "step:" + parent, "pages_seen", 3),
            ("discover", "step:" + parent, "stop_reason", "no_next_value"),
            ("discovery_edge", parent + ":" + key, "decision", "duplicate"),
            ("fetch", "step:" + key, "error_type", "ValueError"),
            ("fetch", "step:" + key, "http_status", 410.0),
        ]:
            where = " WHERE run_id=? AND stage=? AND idempotency_key=?"
            identity = (rid, stage, ident)
            old = db.execute("SELECT payload_json FROM stage_checkpoints" + where, identity).fetchone()[0]
            for invalid in (json.dumps({**json.loads(old), field: value}), "{", "[]"):
                change("UPDATE stage_checkpoints SET payload_json=?" + where, (invalid, *identity))
                assert read() == {"status": "unknown"}, (stage, field)
            change("UPDATE stage_checkpoints SET payload_json=?" + where, (old, *identity))
        for field, invalid, fingerprint in [
            ("worker", "other", parent), ("worker", "other", key), ("status", "pending", parent),
            ("render", 1, key), ("depth", 3, key), ("method", "POST", parent),
            ("url", pages[0] + "/b/list/5", key), ("parent_url", pages[0] + "/b/list/4", key),
        ]:
            old = db.execute(f"SELECT {field} FROM frontier WHERE fingerprint=?", (fingerprint,)).fetchone()[0]
            statement = f"UPDATE frontier SET {field}=? WHERE fingerprint=?"
            change(statement, (invalid, fingerprint))
            assert read() == {"status": "unknown"}, field
            change(statement, (old, fingerprint))
        original = json.loads(meta)
        original["_api_pagination_seen"][1] = "f" * 64
        restore = "UPDATE frontier SET meta_json=? WHERE fingerprint=?"
        change(restore, (json.dumps(original), key))
        assert read() == {"status": "unknown"}
        change(restore, (meta, key))
        assert read()["confirmed_sequence"] == 4
        change("INSERT INTO errors(run_id, request_fingerprint, url, stage, error_type, message, retryable, created_at) "
               "SELECT run_id,request_fingerprint,url,stage,error_type,'HTTP 410: unrelated',retryable,created_at "
               "FROM errors WHERE run_id=? AND request_fingerprint=?", (rid, key))
        assert read() == {"status": "unknown"}
        change("DELETE FROM errors WHERE id=(SELECT MAX(id) FROM errors)", ())
        assert read()["confirmed_sequence"] == 4
        pipeline.state.start_run(cfg.project_name, str(cfg.path))
        assert read() == {"status": "unknown"}
        assert hits == before


@pytest.mark.parametrize("fault", ["server", "ordinary"])
def test_503_and_ordinary_410_are_not_proof_of_expired_pagination(pages, tmp_path, capsys, fault):
    _, hits, changed, _ = pages
    changed.update(fault="expired" if fault == "ordinary" else fault, fault_at=1 if fault == "ordinary" else 5)
    cfg = config(tmp_path, pages, api=False, concurrency=2)
    with Pipeline(cfg) as pipeline:
        pipeline.run()
    before = list(hits)
    item, = _failures(cfg, capsys)["failures"]
    assert "pagination_position" not in item and hits == before


@pytest.mark.parametrize("case", [
    "task_key", "wrong_code", "duplicate_setup", "duplicate_parent", "broken_meta", "old_error", "missing_edge",
])
def test_conflicting_history_cannot_confirm_a_410_position(case, pages, tmp_path, capsys):
    _, hits, changed, _ = pages
    changed.update(fault="expired", target="private-cursor-321")
    cfg = config(tmp_path, pages)
    with Pipeline(cfg) as pipeline:
        rid = pipeline.run()["run_id"]
        db = pipeline.state.conn
        (key, meta), = db.execute("SELECT fingerprint,meta_json FROM frontier WHERE status='failed'")
        parent = json.loads(meta)["_api_pagination_seen"][-1]
        before = list(hits)
        with db:
            if case == "task_key":
                db.execute("UPDATE run_identities SET task_key='id:other' WHERE run_id=?", (rid,))
            elif case == "wrong_code":
                db.execute("UPDATE stage_checkpoints SET payload_json=json_set(payload_json,'$.http_status',503) "
                           "WHERE run_id=? AND stage='fetch' AND idempotency_key=?", (rid, "step:" + key))
            elif case in {"duplicate_setup", "duplicate_parent"}:
                stage, ident, pair = (("setup", "setup", ', "page_commit":0}') if case == "duplicate_setup"
                                      else ("fetch", parent, ', "sequence":1}'))
                db.execute("UPDATE stage_checkpoints SET payload_json=substr(payload_json,1,length(payload_json)-1)||? "
                           "WHERE run_id=? AND stage=? AND idempotency_key=?", (pair, rid, stage, ident))
            elif case == "broken_meta":
                db.execute("UPDATE frontier SET meta_json='{' WHERE fingerprint=?", (key,))
            elif case == "old_error":
                db.executemany("INSERT INTO errors(run_id,request_fingerprint,stage,error_type,message,created_at) "
                               "VALUES(?,?,'fetch','ValueError','bad','')", [(rid, str(i)) for i in range(1000)])
            elif case == "missing_edge":
                db.execute("DELETE FROM stage_checkpoints WHERE run_id=? AND stage='discovery_edge'", (rid,))
        report = _failures(cfg, capsys)
        item, = report["failures"]
        assert item["reason"] == "HTTP_410" and "private-cursor-321" not in json.dumps(report)
        assert item.get("pagination_position", {"status": "unknown"}) == {"status": "unknown"}
        assert hits == before


def test_pagination_checks_never_relax_existing_login_recovery(pages, tmp_path, capsys):
    _, hits, changed, _ = pages
    changed.update(fault="expired")
    cfg = config(tmp_path, pages)
    with Pipeline(cfg) as pipeline:
        pipeline.run()
        db = pipeline.state.conn
        before = list(hits)
        with db:
            db.execute("UPDATE frontier SET meta_json=? WHERE status='failed'",
                       ('{"x":1,"x":2,"_auth_failure":{"code":"session_expired"}}',))
        item, = _failures(cfg, capsys)["failures"]
        assert item["reason"] == "session_expired" and item["next_action"] == "verified_login_recovery"
        assert "pagination_position" not in item and hits == before
