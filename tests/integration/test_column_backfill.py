"""Bulk one-column backfill: archive replay, scoped online fetch, forbidden pending."""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from omnicrawler.cli import main
from omnicrawler.core.config import load_config
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.column_backfill import column_backfill, column_backfill_plan


def _fixture(tmp_path: Path) -> dict[str, Any]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    hits: dict[str, int] = {}
    pages = {
        "a": {"items": [{"sku": "a1", "old": "x", "new": "n1"}, {"sku": "a2", "old": "y", "new": None}]},
        "b": {"items": [{"sku": "b1", "old": "x", "new": 10}, {"sku": "b2", "old": "y", "new": "10.0"}]},
        "c": {"items": [{"sku": "c1", "old": "x", "new": "n3"}, {"sku": "c2", "old": "y", "new": "n4"}]},
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?", 1)[0].lstrip("/")
            hits[path] = hits.get(path, 0) + 1
            if path == "robots.txt":
                body = b"User-agent: *\nAllow: /\n"
            else:
                body = json.dumps(pages[path]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_port
    workspace = tmp_path / "work"
    base: dict[str, Any] = {
        "project": {"name": "columns", "task_id": "columns", "workspace": str(workspace), "root": "."},
        "source": {"kind": "rest", "seeds": [f"http://127.0.0.1:{port}/a", f"http://127.0.0.1:{port}/b",
                                                f"http://localhost:{port}/c"]},
        "http": {"allow_private_network": True, "respect_robots": False, "delay_seconds": 0, "retries": 0,
                 "auto_browser_fallback": False},
        "egress": {"enabled": True, "allowed_schemes": ["http"], "allowed_ports": [port],
                   "allowed_domains": ["127.0.0.1", "localhost"], "maximum_requests": 20},
        "crawl": {"allow_domains": ["127.0.0.1", "localhost"], "same_host": False, "concurrency": 1,
                  "max_pages": 3, "max_depth": 0},
        "extract": {"mode": "json", "item_path": "$.items[*]", "fields": {"sku": {"path": "sku"}, "old": {"path": "old"}}},
        "updates": {"enabled": True, "identity_fields": ["sku"]},
        "incremental": {"archive_raw": True},
        "quality": {"normalize": {"enabled": False}},
        "outputs": {"jsonl": True, "csv": False, "xlsx": False},
    }
    config_path = tmp_path / "task.yaml"
    config_path.write_text(json.dumps(base), encoding="utf-8")
    result = ApplicationService(config_path).run()
    assert result["status"] == "succeeded", result
    run_id = result["run_id"]
    policy: dict[str, Any] = dict(base)
    policy["crawl"] = {**base["crawl"], "allow_domains": ["127.0.0.1"]}
    policy["egress"] = {**base["egress"], "allowed_domains": ["127.0.0.1"]}
    policy_path = tmp_path / "policy.yaml"
    policy_path.write_text(json.dumps(policy), encoding="utf-8")
    database = workspace / "state.sqlite3"
    with closing(sqlite3.connect(database)) as db:
        rows = db.execute("SELECT request_fingerprint, url FROM responses WHERE run_id=? AND status_code=200", (run_id,)).fetchall()
        for fingerprint, url in rows:
            if url.endswith("/b") or url.endswith("/c") or str(url).endswith("/b") or str(url).endswith("/c"):
                db.execute("UPDATE responses SET raw_path=NULL WHERE run_id=? AND request_fingerprint=?", (run_id, fingerprint))
        db.commit()
    return {"server": server, "hits": hits, "pages": pages, "config": config_path, "policy": policy_path, "run": run_id,
            "workspace": workspace, "database": database}


@pytest.mark.parametrize("damage", ["missing", "entries", "delivery", "manual", "summary", "during"])
def test_reuse_rechecks_patch_and_inputs(tmp_path, damage, monkeypatch):
    f = _fixture(tmp_path)
    try:
        config = load_config(f["config"])
        policy = load_config(f["policy"])

        def run():
            return column_backfill(config, run_id=f["run"], field="new", json_path="new", policy_config=policy)

        result = run()
        patch = f["workspace"] / result["patch"]
        hits = dict(f["hits"])
        reuse = run()
        if damage == "missing":
            (patch / "records.jsonl").unlink()
        elif damage == "during":
            from omnicrawler.services import column_backfill as module
            original = module._check_patch

            def change(*args):
                original(*args)
                (f["workspace"] / "output" / "records.jsonl").write_bytes(b"")

            monkeypatch.setattr(module, "_check_patch", change)
        elif damage == "summary":
            (patch / "summary.json").unlink()
        elif damage == "entries":
            (patch / "entries.jsonl").write_bytes(b"{}")
        elif damage == "delivery":
            with (f["workspace"] / "output" / "records.jsonl").open("ab") as stream:
                stream.write(b"\n")
        else:
            monkeypatch.setattr("omnicrawler.services.column_backfill._manual_records", lambda *_: {"changed"})
        with pytest.raises(ValueError, match="补列"):
            run()
        assert f["hits"] == hits and reuse["network_requests"] == 0
    finally:
        f["server"].shutdown()
        f["server"].server_close()


def test_snapshot_exit_failure_publishes_nothing(tmp_path, monkeypatch):
    from omnicrawler.services import column_backfill as module
    original = module._column_snapshot

    @contextmanager
    def invalidate(config):
        with original(config) as db:
            yield db
        raise ValueError("snapshot expired")

    f = _fixture(tmp_path)
    try:
        monkeypatch.setattr(module, "_column_snapshot", invalidate)
        with pytest.raises(ValueError, match="snapshot expired"):
            column_backfill(load_config(f["config"]), run_id=f["run"], field="new",
                            json_path="new", policy_config=load_config(f["policy"]))
        assert not list((f["workspace"] / "column_patches").glob("*/*/summary.json"))
    finally:
        f["server"].shutdown()
        f["server"].server_close()


def test_backfill_plan_replays_archive_fetches_only_allowed_and_keeps_old(tmp_path: Path, capsys) -> None:
    f = _fixture(tmp_path)
    try:
        config = load_config(f["config"])
        policy = load_config(f["policy"])
        before_hits = dict(f["hits"])
        before_delivery = (f["workspace"] / "output" / "records.jsonl").read_bytes()
        before_db = f["database"].read_bytes()
        plan = column_backfill_plan(config, run_id=f["run"], field="new", json_path="new", policy_config=policy)
        assert plan["sources"] == {"total": 3, "archive": 1, "fetch": 1, "forbidden": 1}, plan
        assert plan["records_by_class"] == {"archive": 2, "fetch": 2, "forbidden": 2}, plan
        assert f["hits"] == before_hits and f["database"].read_bytes() == before_db
        summary = column_backfill(config, run_id=f["run"], field="new", json_path="new", policy_config=policy)
        assert summary["reused"] is False and summary["status"] == "partial", summary
        assert summary["sources"] == {"total": 3, "archive": 1, "fetch": 1, "forbidden": 1}
        assert summary["fetch"] == {"sources": 1, "business_requests": 1}, summary["fetch"]
        assert summary["records"] == {"total": 6, "filled": 4, "pending": 2, "value_null": 1, "manual_override": 0}, summary["records"]
        assert summary["pending_reasons"] == {"source_not_authorized": 2}, summary["pending_reasons"]
        assert f["hits"] == {**before_hits, "b": before_hits["b"] + 1}, f["hits"]
        assert (f["workspace"] / "output" / "records.jsonl").read_bytes() == before_delivery
        assert f["database"].read_bytes() == before_db
        patch = f["workspace"] / summary["patch"]
        entries = [json.loads(line) for line in (patch / "entries.jsonl").read_text(encoding="utf-8").splitlines()]
        by_id = {item["record_id"]: item for item in entries}
        assert len(entries) == 6 and len(by_id) == 6
        # Validate through the public patch file and the derived snapshot, not by trusting counts.
        old_lines = {json.loads(line)["record_id"]: line for line in before_delivery.splitlines() if line.strip()}
        new_lines = {json.loads(line)["record_id"]: line for line in (patch / "records.jsonl").read_bytes().splitlines() if line.strip()}
        assert set(old_lines) == set(new_lines)
        originals = {json.loads(line)["record_id"]: json.loads(line) for line in before_delivery.splitlines() if line.strip()}
        new_records = {json.loads(line)["record_id"]: json.loads(line) for line in (patch / "records.jsonl").read_bytes().splitlines() if line.strip()}
        for record_id, payload in originals.items():
            entry = by_id[record_id]
            data = new_records[record_id]["data"]
            if entry["state"] == "filled":
                assert data["new"] == entry["value"]
                assert "new" in data and new_records[record_id]["evidence"]["new"]["matches"] == 1
            else:
                assert entry["reasons"] == ["source_not_authorized"] and "new" not in data
                assert new_lines[record_id] == old_lines[record_id]
            for key in ("sku", "old"):
                assert data[key] == payload["data"][key]
        ids = {payload["data"]["sku"]: record_id for record_id, payload in originals.items()}
        assert [by_id[ids[sku]]["value"] for sku in ("a1", "a2")] == ["n1", None]
        assert by_id[ids["a2"]]["value_state"] == "null" and by_id[ids["a2"]]["state"] == "filled"
        # Second call is idempotent and makes no further requests.
        again = column_backfill(config, run_id=f["run"], field="new", json_path="new", policy_config=policy)
        assert again["status"] == "reused" and again["reused"] is True and again["patch"] == summary["patch"]
        assert f["hits"] == {**before_hits, "b": before_hits["b"] + 1}
        # CLI plan only must be read-only and expose the same accounting.
        capsys.readouterr()
        main(["reprocess", "-c", str(f["config"]), "--run-id", f["run"], "--missing-column", "new", "--json-path", "new",
              "--column-policy-config", str(f["policy"]), "--plan-only"])
        cli_plan = json.loads(capsys.readouterr().out)
        assert cli_plan == plan
    finally:
        f["server"].shutdown()
        f["server"].server_close()


def _delete_archive_for(f, page: str) -> None:
    with closing(sqlite3.connect(f["database"])) as db:
        row = db.execute("SELECT raw_path FROM responses WHERE run_id=? AND url LIKE ? AND raw_path IS NOT NULL",
                         (f["run"], f"%/{page}")).fetchone()
    assert row is not None
    Path(row[0]).unlink()


def test_missing_archive_body_falls_back_to_scoped_fetch(tmp_path: Path) -> None:
    f = _fixture(tmp_path)
    try:
        config = load_config(f["config"])
        policy = load_config(f["policy"])
        before_delivery = (f["workspace"] / "output" / "records.jsonl").read_bytes()
        before_db = f["database"].read_bytes()
        before_hits = dict(f["hits"])
        _delete_archive_for(f, "a")
        plan = column_backfill_plan(config, run_id=f["run"], field="new", json_path="new", policy_config=policy)
        assert plan["sources"] == {"total": 3, "archive": 0, "fetch": 2, "forbidden": 1}, plan
        assert plan["records_by_class"] == {"archive": 0, "fetch": 4, "forbidden": 2}, plan
        assert f["hits"] == before_hits and f["database"].read_bytes() == before_db
        summary = column_backfill(config, run_id=f["run"], field="new", json_path="new", policy_config=policy)
        assert summary["sources"] == {"total": 3, "archive": 0, "fetch": 2, "forbidden": 1}, summary
        assert summary["fetch"] == {"sources": 2, "business_requests": 2}, summary["fetch"]
        assert summary["records"] == {"total": 6, "filled": 4, "pending": 2, "value_null": 1, "manual_override": 0}
        assert f["hits"] == {**before_hits, "a": before_hits["a"] + 1, "b": before_hits["b"] + 1}
        assert (f["workspace"] / "output" / "records.jsonl").read_bytes() == before_delivery
        assert f["database"].read_bytes() == before_db
        patch = f["workspace"] / summary["patch"]
        entries = [json.loads(line) for line in (patch / "entries.jsonl").read_text(encoding="utf-8").splitlines()]
        assert {item["origin"] for item in entries if item["state"] == "filled"} == {"online"}
    finally:
        f["server"].shutdown()
        f["server"].server_close()


def test_missing_archive_explains_invalidation_in_preview_accept_and_show(tmp_path: Path) -> None:
    from omnicrawler.services.column_preview import preview_column
    from omnicrawler.services.column_revisions import accept_column, show_column
    f = _fixture(tmp_path)
    try:
        config = load_config(f["config"])
        with closing(sqlite3.connect(f["database"])) as db:
            rows = db.execute("SELECT record_id FROM records WHERE run_id=? AND source_url LIKE '%/a' ORDER BY rowid",
                              (f["run"],)).fetchall()
        ids = [row[0] for row in rows]
        assert len(ids) == 2
        preview = preview_column(config, run_id=f["run"], record_id=ids[0], field="new", json_path="new")
        assert preview["status"] == "preview"
        token = next(row["confirm_token"] for row in preview["candidates"] if row["record_id"] == ids[0])
        accepted = accept_column(config, run_id=f["run"], record_id=ids[0], field="new", json_path="new",
                                 confirm=token, reason="核对映射")
        assert accepted["status"] == "accepted"
        second_token = next(row["confirm_token"] for row in preview["candidates"] if row["record_id"] == ids[1])
        _delete_archive_for(f, "a")
        blocked_preview = preview_column(config, run_id=f["run"], record_id=ids[1], field="new", json_path="new")
        assert blocked_preview["status"] == "blocked"
        assert "归档" in blocked_preview["reason"] and "无法核对原运行、归档路径、摘要或 JSON 字段" not in blocked_preview["reason"]
        blocked_accept = accept_column(config, run_id=f["run"], record_id=ids[1], field="new", json_path="new",
                                       confirm=second_token, reason="核对映射")
        assert blocked_accept["status"] == "blocked" and "归档" in blocked_accept["reason"]
        expired = show_column(config, run_id=f["run"], record_id=ids[0], revision=accepted["revision_id"])
        assert expired["status"] == "expired" and "归档" in expired.get("reason", "")
    finally:
        f["server"].shutdown()
        f["server"].server_close()



@pytest.mark.parametrize(("variant", "page", "filled", "pending", "reasons", "value"), [
    ("missing_zero_reordered",
     {"items": [{"sku": "b2", "old": "y"}, {"sku": "b1", "old": "x", "new": 0}]}, 3, 3,
     {"source_not_authorized": 2, "field_missing_or_unverified_in_online_page": 1}, 0),
    ("wrong_entity",
     {"items": [{"sku": "b1", "old": "x", "new": 0}, {"sku": "b3", "old": "z", "new": 5}]}, 3, 3,
     {"source_not_authorized": 2, "entity_missing_in_online_page": 1}, 0),
    ("duplicate_identity",
     {"items": [{"sku": "b1", "old": "x", "new": 0}, {"sku": "b1", "old": "y", "new": 1}]}, 2, 4,
     {"source_not_authorized": 2, "online_page_identity_ambiguous": 2}, None),
])
def test_online_page_variants_are_not_guessed(tmp_path: Path, variant, page, filled, pending, reasons, value) -> None:
    f = _fixture(tmp_path / variant)
    try:
        f["pages"]["b"] = page
        config = load_config(f["config"])
        policy = load_config(f["policy"])
        summary = column_backfill(config, run_id=f["run"], field="new", json_path="new", policy_config=policy)
        assert summary["records"]["filled"] == filled and summary["records"]["pending"] == pending, summary["records"]
        assert summary["pending_reasons"] == reasons, summary["pending_reasons"]
        patch = f["workspace"] / summary["patch"]
        entries = {json.loads(line)["record_id"]: json.loads(line) for line in (patch / "entries.jsonl").read_text(encoding="utf-8").splitlines()}
        new_records = {json.loads(line)["record_id"]: json.loads(line) for line in (patch / "records.jsonl").read_bytes().splitlines() if line.strip()}
        old_records = {json.loads(line)["record_id"]: json.loads(line) for line in (f["workspace"] / "output" / "records.jsonl").read_bytes().splitlines() if line.strip()}
        ids = {payload["data"]["sku"]: record_id for record_id, payload in old_records.items()}
        if value is not None:
            entry = entries[ids["b1"]]
            assert entry["state"] == "filled" and entry["value"] == value and entry["value_state"] == "value"
            assert new_records[ids["b1"]]["data"]["new"] == value
        for sku in ("b1", "b2"):
            assert set(new_records[ids[sku]]["data"]) <= {"sku", "old", "new"}
            assert new_records[ids[sku]]["data"]["old"] == old_records[ids[sku]]["data"]["old"]
        assert {entry["origin"] for entry in entries.values() if entry["state"] == "filled"} <= {"archive", "online"}
    finally:
        f["server"].shutdown()
        f["server"].server_close()


def test_manual_identity_edit_is_pending_and_old_columns_stay(tmp_path: Path) -> None:
    from datetime import UTC, datetime

    f = _fixture(tmp_path)
    try:
        config = load_config(f["config"])
        policy = load_config(f["policy"])
        old_delivery = (f["workspace"] / "output" / "records.jsonl").read_bytes()
        old_records = {json.loads(line)["record_id"]: json.loads(line) for line in old_delivery.splitlines() if line.strip()}
        ids = {payload["data"]["sku"]: record_id for record_id, payload in old_records.items()}
        now = datetime.now(UTC).isoformat()
        with closing(sqlite3.connect(f["database"])) as db:
            db.execute("INSERT INTO record_edits(record_id,field_name,old_value_json,new_value_json,actor,reason,created_at) VALUES(?,?,?,?,?,?,?)",
                       (ids["a1"], "old", json.dumps("x"), json.dumps("edited-old"), "user", "manual", now))
            db.execute("INSERT INTO record_edits(record_id,field_name,old_value_json,new_value_json,actor,reason,created_at) VALUES(?,?,?,?,?,?,?)",
                       (ids["b1"], "sku", json.dumps("b1"), json.dumps("b1-edited"), "user", "manual", now))
            db.commit()
        before_db = f["database"].read_bytes()
        summary = column_backfill(config, run_id=f["run"], field="new", json_path="new", policy_config=policy)
        assert summary["records"]["filled"] == 3 and summary["records"]["pending"] == 3, summary["records"]
        assert summary["pending_reasons"] == {"manual_override": 1, "source_not_authorized": 2}
        assert f["database"].read_bytes() == before_db
        assert (f["workspace"] / "output" / "records.jsonl").read_bytes() == old_delivery
        patch = f["workspace"] / summary["patch"]
        entries = {json.loads(line)["record_id"]: json.loads(line) for line in (patch / "entries.jsonl").read_text(encoding="utf-8").splitlines()}
        assert entries[ids["b1"]]["state"] == "pending" and entries[ids["b1"]]["reasons"] == ["manual_override"]
        assert entries[ids["a1"]]["state"] == "filled" and entries[ids["a1"]]["value"] == "n1"
        new_records = {json.loads(line)["record_id"]: json.loads(line) for line in (patch / "records.jsonl").read_bytes().splitlines() if line.strip()}
        assert new_records[ids["a1"]]["data"]["old"] == "x" and new_records[ids["b1"]]["data"]["old"] == old_records[ids["b1"]]["data"]["old"]
        with closing(sqlite3.connect(f["database"])) as db:
            assert db.execute("SELECT COUNT(*) FROM record_edits").fetchone()[0] == 2
    finally:
        f["server"].shutdown()
        f["server"].server_close()
