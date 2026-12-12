"""Partial observations are not field removals. Exercise the real HTTP, SQLite and CLI paths."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from omnicrawler.cli import main
from omnicrawler.services.application_service import ApplicationService


def _run_sequence(tmp_path, coverage, *, policy=None, repeat=False, invalidate=None):
    calls, notices = [], []
    rows = {
        "A": [{"sku": "001", "price": 0, "stock": False}, {"sku": "002", "price": 5, "stock": 0}],
        "C": [{"sku": "001", "price": 1}, {"sku": "002", "price": 5}],
        "E": [{"sku": "001", "price": 1, "stock": None}, {"sku": "002", "price": 5, "stock": 0}],
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            assert self.path == "/items"
            tag = f'"{_current}"'
            unchanged = self.headers.get("If-None-Match") == tag
            status = 304 if unchanged else 200
            calls.append(status)
            body = b"" if unchanged else json.dumps({"items": rows[_current]}).encode()
            self.send_response(status)
            self.send_header("ETag", tag)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            assert self.path == "/events"
            notices.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(204)
            self.end_headers()

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    base = f"http://127.0.0.1:{server.server_port}"
    task = tmp_path / "task.yaml"
    settings = {"enabled": True, "revisit_completed": True, "identity_fields": ["sku"], "coverage": coverage}
    if policy is not None:
        settings["notifications"] = {
            "enabled": True, "webhook_url": base + "/events",
            "policy": policy,
        }
    task.write_text(json.dumps({
        "project": {"name": "Stock", "task_id": "stock-probe", "workspace": str(tmp_path / "work")},
        "source": {"kind": "rest", "seeds": [base + "/items"]},
        "http": {"allow_private_network": True, "respect_robots": False, "delay_seconds": 0,
                 "retries": 0, "auto_browser_fallback": False},
        "crawl": {"allow_domains": ["127.0.0.1"], "concurrency": 1, "max_pages": 1, "max_depth": 0},
        "extract": {"mode": "json", "item_path": "$.items[*]",
                    "fields": {k: {"path": k} for k in ("sku", "price", "stock")}},
        "updates": settings,
        "incremental": {"archive_raw": True},
        "outputs": {"jsonl": True, "csv": True, "xlsx": False},
    }), encoding="utf-8")
    runs = {}
    body_required = False
    try:
        cycles = ("ABCDEF", "AACCEE") if repeat else ("ABCDE", "AACCE")
        for name, _current in zip(*cycles, strict=True):
            if name == "F" and invalidate:
                body_required = invalidate(runs["E"])
            collected = ApplicationService(task).run()
            assert collected["status"] == "succeeded"
            runs[name] = collected["run_id"]
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)
    assert calls == [200, 304, 200, 304, 200] + ([304] if repeat else []) + ([200] if body_required else [])
    return task, runs, notices


@pytest.mark.parametrize("coverage", ["snapshot", "observations"])
def test_missing_stock_then_explicit_null_and_same_zero(tmp_path, coverage, capsys):
    task, runs, _ = _run_sequence(tmp_path, coverage)
    database = tmp_path / "work" / "state.sqlite3"

    def compare(a, b):
        main(["compare-runs", "-c", str(task), runs[a], runs[b]])
        return json.loads(capsys.readouterr().out)

    comparisons = {key: compare(*key) for key in ("AB", "AC", "CD", "CE", "AE")}
    assert comparisons["AB"]["changes"] == comparisons["CD"]["changes"] == []
    direct, = comparisons["AE"]["changes"]
    assert direct["confirmed"] and direct["modified_fields"] == ["price", "stock"]
    assert direct["before"]["stock"] is False and direct["after"]["stock"] is None

    stored, observed, proofs = {}, {}, {}
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        for name, run_id in runs.items():
            digest, path, status, fp = db.execute(
                "SELECT content_sha256,raw_path,status_code,request_fingerprint FROM responses WHERE run_id=?", (run_id,),
            ).fetchone()
            checkpoint = json.loads(db.execute(
                "SELECT payload_json FROM stage_checkpoints WHERE run_id=? AND stage='record_observation' "
                "AND idempotency_key=? AND status='succeeded'", (run_id, fp),
            ).fetchone()[0])
            assert checkpoint["content_sha256"] == digest
            observed[name] = [row["data"] for row in checkpoint["records"]]
            if status == 200:
                assert hashlib.sha256(Path(path).read_bytes()).hexdigest() == digest
            proofs[name] = {json.loads(raw)["sku"]: json.loads(proof) for raw, proof in db.execute(
                "SELECT data_json,evidence_json FROM records WHERE run_id=?", (run_id,),
            )}
            stored[name] = [(json.loads(before), json.loads(after), json.loads(added),
                             json.loads(removed), json.loads(modified))
                            for before, after, added, removed, modified in db.execute(
                "SELECT before_json,after_json,added_json,removed_json,modified_json FROM semantic_changes "
                "WHERE run_id=? AND baseline=0", (run_id,),
            )]
    assert observed["A"] == observed["B"] and observed["C"] == observed["D"]
    assert all("stock" not in value for value in observed["C"])
    assert observed["E"][0]["stock"] is None and type(observed["E"][1]["stock"]) is int
    assert proofs["B"] == proofs["D"] == {}
    assert proofs["C"]["001"]["stock"]["matches"] == 0 and proofs["E"]["001"]["stock"]["matches"] == 1
    if coverage == "snapshot":
        assert all(c["confirmed"] and c["removed_fields"] == ["stock"] for c in comparisons["AC"]["changes"])
        assert all(c["confirmed"] and c["added_fields"] == ["stock"] for c in comparisons["CE"]["changes"])
        assert len(stored["C"]) == len(stored["E"]) == 2
        return

    assert len(comparisons["AC"]["changes"]) == 1, "Only one SKU had a genuine price change"
    assert len(comparisons["AC"]["field_observations"]) == 2
    assert len(comparisons["CE"]["field_observations"]) == 2
    change, = comparisons["AC"]["changes"]
    assert change["confirmed"] and change["modified_fields"] == ["price"]
    assert change["removed_fields"] == [] and change["unobserved_fields"] == ["stock"]
    assert "stock" not in change["after"]
    latest, = comparisons["CE"]["changes"]
    assert latest["confirmed"] and latest["modified_fields"] == ["stock"] and latest["added_fields"] == []
    assert "stock" not in latest["before"] and latest["after"]["stock"] is None
    assert latest["observed_again_after_gap"] == ["stock"]
    assert stored["C"] == [(observed["A"][0], observed["C"][0], [], [], ["price"])]
    assert stored["E"] == [(observed["C"][0], observed["E"][0], [], [], ["stock"])]
    for sku in ("001", "002"):
        assert proofs["C"][sku]["_semantic_change"]["unobserved_fields"] == ["stock"]
        assert proofs["E"][sku]["_semantic_change"]["observed_again_after_gap"] == ["stock"]


@pytest.mark.parametrize("coverage", ["snapshot", "observations"])
def test_field_removed_notification_not_inferred_from_partial_rows(tmp_path, coverage):
    policy = {"semantic_fields": {"stock": {"kind": "status"}}, "event_types": ["field_removed"]}
    _, _, notices = _run_sequence(tmp_path, coverage, policy=policy)
    if coverage == "observations":
        assert notices == []
    else:
        assert len(notices) == 2
        assert all(n["details"]["business_events"][0]["event_type"] == "field_removed" for n in notices)


@pytest.mark.parametrize("confirmations", [1, 2])
def test_observed_price_and_explicit_null_still_notify(tmp_path, confirmations):
    policy = {"semantic_fields": {"stock": {"kind": "status"}, "price": {"kind": "price"}},
              "event_types": ["amount_changed", "field_changed"], "confirmations": confirmations}
    _, _, notices = _run_sequence(tmp_path, "observations", policy=policy, repeat=True)
    assert [n["details"]["modified_fields"] for n in notices] == [["price"], ["stock"]]
    price, stock = (n["details"] for n in notices)
    assert price["unobserved_fields"] == ["stock"] and "stock" not in price["after"]
    assert stock["after"]["stock"] is None and "stock" not in stock["before"]
    assert all(e["event_type"] != "field_removed" for n in notices for e in n["details"]["business_events"])


@pytest.mark.parametrize("damage", ["archive", "receipt", "checkpoint"])
def test_unavailable_evidence_stops_recovery_and_pending_notification(tmp_path, capsys, damage):
    def invalidate(run):
        # Only this fixture's 200 body or receipt, after the first pending decision.
        with closing(sqlite3.connect(tmp_path / "work" / "state.sqlite3")) as db:
            if damage == "archive":
                path = Path(db.execute("SELECT raw_path FROM responses WHERE run_id=?", (run,)).fetchone()[0])
                assert path.parent == tmp_path / "work" / "raw"
                path.write_bytes(b"changed")
            elif damage == "checkpoint":
                db.execute("UPDATE stage_checkpoints SET payload_json=json_set(payload_json,'$.content_sha256',?) "
                           "WHERE run_id=? AND stage='record_observation'", ("0" * 64, run))
                db.commit()
            else:
                db.execute("UPDATE responses SET content_sha256=? WHERE run_id=?", ("0" * 64, run))
                db.commit()
        # A corrupt response receipt invalidates the 304 reuse and must cause a full body fetch.
        return damage in {"receipt", "checkpoint"}

    policy = {"semantic_fields": {"stock": {"kind": "status"}, "price": {"kind": "price"}},
              "event_types": ["amount_changed", "field_changed"], "confirmations": 2}
    task, runs, notices = _run_sequence(tmp_path, "observations", policy=policy, repeat=True, invalidate=invalidate)
    assert [n["details"]["modified_fields"] for n in notices] == [["price"]]
    main(["compare-runs", "-c", str(task), runs["C"], runs["E"]])
    report = json.loads(capsys.readouterr().out)
    assert report["changes"] == [] and report["notification_summary"]["requires_review"]
    assert [row["unknown_fields"] for row in report["field_observations"]] == [["stock"], ["stock"]]


@pytest.mark.parametrize("boundary", ["cross-source", "inferred", "missing-task-id"])
def test_unsafe_joins_do_not_silently_opt_into_field_history(tmp_path, boundary):
    from omnicrawler.core.models import CrawlRequest, ExtractedRecord, FetchResult
    from omnicrawler.review.run_compare import compare_runs
    from omnicrawler.state import StateStore

    keys = () if boundary == "inferred" else ("id",)
    task = "" if boundary == "missing-task-id" else "same-task"
    runs = []
    with StateStore(tmp_path / "synthetic.sqlite3") as state:
        for i, data in enumerate(({"id": 1, "stock": False}, {"id": 1})):
            url = "https://example.test/b" if i and boundary == "cross-source" else "https://example.test/a"
            req = CrawlRequest(url)
            response = FetchResult(req, url, 200, {"content-type": "application/json"}, json.dumps(data).encode(), 0)
            records = [ExtractedRecord(url, "item", data)]
            run = state.start_run("same-task", "task.yaml", task_id=task)
            state.save_checkpoint(run, "setup", "setup", {
                "comparison_scope": "scope", "revisit_completed": True,
                "semantic_settings": {"identity_fields": list(keys), "coverage": "observations"},
            })
            state.save_response(run, response, None)
            with state.record_stage_transaction():
                changes = state.track_semantic_changes(run, records, identity_fields=keys)
                state.save_records(run, req, records)
                state.save_record_observation(run, response, records)
            state.finish_run(run, "succeeded", state.stats(run))
            runs.append(run)
        comparison = compare_runs(state, *runs)
        assert "field_observations" not in comparison and "unobserved_fields" not in changes[0]
        assert changes[0]["removed_fields"] == comparison["changes"][0]["removed_fields"] == ("stock",)
