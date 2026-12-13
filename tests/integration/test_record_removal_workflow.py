"""Actual HTTP completion confirms removals; a return restores entity presence."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yaml

from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest, ExtractedRecord, FetchResult
from omnicrawler.pipeline import Pipeline


@pytest.mark.parametrize("include_removed, fail_export_once", [(True, False), (False, False), (True, True)])
def test_complete_removal_and_reappearance_share_durable_notices(tmp_path, include_removed, fail_export_once):
    items, received = [{"id": 1, "price": 100}], []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = json.dumps({"items": items}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):  # noqa: N802
            received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(204)
            self.end_headers()

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    raw = {
        "project": {"name": "Removals", "task_id": "removal-fixture", "workspace": str(tmp_path / "work")},
        "source": {"kind": "rest", "seeds": [base + "/items"]},
        "http": {"allow_private_network": True, "respect_robots": False, "delay_seconds": 0, "retries": 0},
        "crawl": {"max_pages": 4, "allow_domains": ["127.0.0.1"], "concurrency": 1},
        "extract": {"mode": "json", "item_path": "$.items[*]", "fields": {"id": {"path": "id"}, "price": {"path": "price"}}},
        "updates": {"enabled": True, "use_conditional_requests": False, "identity_fields": ["id"],
                    "notifications": {"enabled": True, "include_removed": include_removed, "webhook_url": base + "/events"}},
        "outputs": {"jsonl": True, "csv": False, "xlsx": False},
    }
    path = tmp_path / "task.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    config = load_config(path)
    try:
        with Pipeline(config) as pipeline:
            assert pipeline.run()["status"] == "succeeded"
        assert received == []
        items.clear()
        failed_run_id = None
        if fail_export_once:
            with Pipeline(config) as pipeline:
                def failed_export(_config, state, run_id, _options):
                    assert state.rows("SELECT status FROM runs WHERE run_id=?", (run_id,)) == [{"status": "running"}]
                    assert state.stats(run_id)["semantic_changes"] == 1
                    assert state.checkpoint(run_id, "record_removal", "finalize")["payload"]["collection_complete"]
                    assert received == []
                    raise OSError("fixture exporter write failed")

                pipeline.registry.exporters["default"] = failed_export
                with pytest.raises(OSError, match="fixture exporter write failed"):
                    pipeline.run()
                failed_run = pipeline.state.latest_run()
                assert failed_run["status"] == "failed"
                failed_run_id = failed_run["run_id"]
                assert not pipeline.state.rows(
                    "SELECT 1 FROM run_state_events WHERE run_id=? AND to_state='succeeded'", (failed_run_id,),
                )
                assert pipeline.state.export_commit(f"{failed_run_id}:export:default")["status"] == "failed"
                assert len(pipeline.state.rows("SELECT 1 FROM target_deliveries")) == 1
            assert received == []

        with Pipeline(config) as pipeline:
            removed = pipeline.run()
            run_id = removed["run_id"]
            committed = pipeline.state.export_commit(f"{run_id}:export:default")
            assert committed["status"] == "succeeded"
        assert removed["status"] == "succeeded"
        expected_removed = int(include_removed and not fail_export_once)
        assert removed["semantic_changes"] == expected_removed
        persisted = json.loads((config.workspace / "output/pipeline_summary.json").read_text(encoding="utf8"))
        assert persisted["semantic_changes"] == removed["semantic_changes"]
        report = json.loads((config.workspace / "output/quality_report.json").read_text(encoding="utf8"))
        export_summary = json.loads((config.workspace / "output/summary.json").read_text(encoding="utf8"))
        assert report["semantic_changes"].get("removed", 0) == expected_removed
        assert removed["export"]["quality"]["semantic_changes"] == report["semantic_changes"]
        committed_quality = committed["result"]["quality"]
        assert committed_quality == export_summary["quality"] == removed["export"]["quality"]
        assert {key: value for key, value in committed_quality.items() if key != "files"} == report
        html = (config.workspace / "output/quality_report.html").read_text(encoding="utf8")
        assert ("&quot;removed&quot;: 1" in html) == bool(expected_removed)
        assert len(received) == int(include_removed)
        if include_removed:
            assert received[0]["details"]["change_type"] == "removed"
            assert received[0]["details"]["confirmed"] is True
            assert received[0]["details"]["before"] == {"id": 1, "price": 100}
            assert received[0]["details"]["after"] is None
            assert received[0]["run_id"] == (failed_run_id or run_id)
        with Pipeline(config) as pipeline:
            assert pipeline.run()["status"] == "succeeded"
        assert len(received) == int(include_removed)
        items.append({"id": 1, "price": 100})
        with Pipeline(config) as pipeline:
            assert pipeline.run()["status"] == "succeeded"
        if include_removed:
            assert len(received) == 2 and received[1]["details"]["change_type"] == "added"
            assert received[1]["details"]["before"] is None
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_pending_frontier_blocks_provisional_removal_before_export(tmp_path, monkeypatch):
    url = "http://127.0.0.1:1/items"
    path = tmp_path / "task.yaml"
    path.write_text(yaml.safe_dump({
        "project": {"name": "Removals", "task_id": "pending-fixture", "workspace": str(tmp_path / "work")},
        "source": {"kind": "rest", "seeds": [url]},
        "updates": {"enabled": True, "identity_fields": ["id"], "notifications": {
            "enabled": True, "include_removed": True, "webhook_url": "http://127.0.0.1:1/events",
        }},
        "outputs": {"jsonl": True, "csv": False, "xlsx": False},
    }), encoding="utf-8")
    from omnicrawler.services import record_notifications

    monkeypatch.setattr(record_notifications, "dispatch", lambda *_args, **_kwargs: {"deliveries": []})
    with Pipeline(load_config(path)) as pipeline:
        state = pipeline.state

        def observe(records):
            run_id = state.start_run("Removals", str(path), task_id="pending-fixture")
            state.save_checkpoint(run_id, "setup", "setup", {
                "comparison_scope": "same-scope", "semantic_settings": {"identity_fields": ["id"]},
            })
            response = FetchResult(CrawlRequest(url), url, 200, {}, b"fixture", 0)
            state.save_response(run_id, response, None)
            state.save_record_observation(run_id, response, records)
            return run_id

        before = observe([ExtractedRecord(url, "item", {"id": 1})])
        state.finish_run(before, "succeeded", {})
        after = observe([])
        state.enqueue(CrawlRequest(url + "?page=2"))
        result = pipeline._stage_exports(after, "succeeded", 1, None, None)
        assert result["notifications"]["removals"]["removed"] == 0
        assert "collection_incomplete" in result["notifications"]["removals"]["reasons"]
        assert result["export"]["delivery"]["frontier_pending"] == 1
        assert not state.rows("SELECT 1 FROM target_deliveries")


def test_removal_after_partial_cycle_uses_last_positive_evidence(tmp_path, monkeypatch):
    """Two real list pages, a budget gap, then an empty but exhaustive pass."""
    from omnicrawler.review.run_compare import compare_runs
    from omnicrawler.services import record_notifications

    items = {"/one": [{"id": 1}], "/two": [{"id": 2}]}
    hits = []
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            hits.append(self.path)
            body = json.dumps({"items": items[self.path]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        path = tmp_path / "task.yaml"
        path.write_text(json.dumps({
            "project": {"name": "removal-gap", "task_id": "removal-gap", "workspace": str(tmp_path / "work")},
            "source": {"kind": "rest", "seeds": [base + "/one", base + "/two"]},
            "http": {"allow_private_network": True, "respect_robots": False, "delay_seconds": 0, "retries": 0},
            "crawl": {"max_pages": 4, "concurrency": 1, "allow_domains": ["127.0.0.1"]},
            "extract": {"mode": "json", "item_path": "$.items[*]", "fields": {"id": {"path": "id"}}},
            "updates": {"enabled": True, "revisit_completed": True, "use_conditional_requests": False,
                        "identity_fields": ["id"], "notifications": {"enabled": True, "include_removed": True,
                                                                     "webhook_url": base + "/not-sent"}},
            "outputs": {"jsonl": True, "csv": False, "xlsx": False},
        }), encoding="utf-8")
        config = load_config(path)
        monkeypatch.setattr(record_notifications, "dispatch", lambda *_args, **_kwargs: {})
        try:
            with Pipeline(config) as p:
                full = p.run()
                assert full["records"] == 2
            # Only one of the two pages is covered. It has a new positive observation;
            # neither earlier record may be declared deleted yet.
            items.update({"/one": [{"id": 3}], "/two": [{"id": 3}]})
            with Pipeline(config) as p:
                partial = p.run(max_pages=1)
                assert partial["status"] == "succeeded" and partial["coverage"]["workspace_unfinished_requests"] == 1
                assert partial["notifications"]["removals"]["removed"] == 0
                assert not p.state.rows("SELECT 1 FROM semantic_changes WHERE change_type='removed'")
                assert not p.state.rows("SELECT 1 FROM stage_checkpoints WHERE stage='record_deletion'")
                assert compare_runs(p.state, full["run_id"], partial["run_id"])["possibly_removed"] == 2

            items.update({"/one": [], "/two": []})
            with Pipeline(config) as p:
                final = p.run()
                assert final["coverage"]["workspace_unfinished_requests"] == 0
                assert compare_runs(p.state, full["run_id"], final["run_id"])["removed"] == 2
                removed = p.state.rows("SELECT before_json FROM semantic_changes WHERE run_id=? AND change_type='removed'",
                                       (final["run_id"],))
                assert sorted(json.loads(row["before_json"])["id"] for row in removed) == [1, 2, 3]
                assert final["notifications"]["removals"]["removed"] == 3
                assert len(p.state.rows("SELECT 1 FROM stage_checkpoints WHERE stage='record_deletion'")) == 3
                deliveries = len(p.state.rows("SELECT 1 FROM target_deliveries"))
            with Pipeline(config) as p:
                assert p.run()["notifications"]["removals"]["removed"] == 0
                assert len(p.state.rows("SELECT 1 FROM target_deliveries")) == deliveries
            assert set(hits) == {"/one", "/two"}
        finally:
            server.shutdown()
            thread.join(timeout=3)


@pytest.mark.parametrize("mode", ["cursor", "link"])
def test_declared_next_page_is_not_a_confirmed_deletion_until_end(tmp_path, monkeypatch, mode):
    """Same scope, same number of rows, but the second pass explicitly declares another page."""
    from omnicrawler.review.run_compare import compare_runs
    from omnicrawler.services import record_notifications

    monkeypatch.setattr(record_notifications, "dispatch", lambda *_args, **_kwargs: {})
    page = {"items": [{"id": i, "price": i + 10} for i in range(100)]}
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path == "/robots.txt":
                body = b"User-agent: *\nAllow: /\n"
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            hits.append(self.path)
            body = json.dumps(page).encode()
            self.send_response(200)
            if mode == "link" and len(hits) == 2:
                self.send_header("Link", '</items?page=2>; rel="next"')
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            pagination = {"parameter": "cursor", "next_path": "$.next"} if mode == "cursor" else {"type": "link-header"}
            raw = {
                "project": {"name": "Feed", "task_id": "coverage", "workspace": str(tmp_path / "work")},
                "source": {"kind": "rest", "seeds": [base + "/items"], "pagination": pagination},
                "http": {"allow_private_network": True, "delay_seconds": 0, "retries": 0},
                "crawl": {"max_depth": 0, "max_pages": 4, "allow_domains": ["127.0.0.1"], "concurrency": 1},
                "extract": {"mode": "json", "item_path": "$.items[*]",
                            "fields": {"id": {"path": "id"}, "price": {"path": "price"}}},
                "updates": {"enabled": True, "use_conditional_requests": False, "identity_fields": ["id"],
                            "notifications": {"enabled": True, "include_removed": True, "webhook_url": base + "/events"}},
                "outputs": {"jsonl": True, "csv": False, "xlsx": False},
            }
            path = tmp_path / "task.yaml"
            path.write_text(yaml.safe_dump(raw), encoding="utf-8")
            config = load_config(path)
            with Pipeline(config) as pipe:
                first = pipe.run()
                assert first["records"] == 100
            del page["items"][60:]
            if mode == "cursor":
                page["next"] = "more"
            with Pipeline(config) as pipe:
                stalled = pipe.run()
                assert stalled["status"] == "succeeded" and stalled["records"] == 60
                assert stalled["coverage"]["known_discovery_gaps"] == 1
                assert stalled["coverage"]["workspace_unfinished_requests"] == 0
                notice = stalled["notifications"]["removals"]
                assert notice["removed"] == 0 and "pagination_target_unobserved" in notice["reasons"]
                step, = pipe.state.rows(
                    "SELECT payload_json FROM stage_checkpoints WHERE run_id=? AND stage='discover'",
                    (stalled["run_id"],),
                )
                target = stalled["coverage"]["gap_paths"][0]["fingerprint"]
                assert json.loads(step["payload_json"])["next_request_sha256"] == target
                assert base not in step["payload_json"]
                assert not pipe.state.rows("SELECT 1 FROM semantic_changes WHERE change_type='removed'")
                assert not pipe.state.rows("SELECT 1 FROM stage_checkpoints WHERE stage='record_deletion'")
                assert not pipe.state.rows("SELECT 1 FROM target_deliveries")
            page.pop("next", None)
            with Pipeline(config) as pipe:
                last = pipe.run()
                assert last["notifications"]["removals"]["removed"] == 40
                assert len(pipe.state.rows("SELECT 1 FROM target_deliveries")) == 40
                delayed = compare_runs(pipe.state, first["run_id"], stalled["run_id"])
                assert (delayed["removed"], delayed["possibly_removed"]) == (0, 40)
                assert "pagination_target_unobserved" in delayed["deletion_confirmation_reasons"]
                terminal = compare_runs(pipe.state, first["run_id"], last["run_id"])
                assert (terminal["removed"], terminal["possibly_removed"]) == (40, 0)
            with Pipeline(config) as pipe:
                assert pipe.run()["notifications"]["removals"]["removed"] == 0
                assert len(pipe.state.rows("SELECT 1 FROM target_deliveries")) == 40
            assert hits == ["/items"] * 4
        finally:
            server.shutdown()
            thread.join(timeout=3)
