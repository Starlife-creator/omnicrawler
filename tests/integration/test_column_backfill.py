"""Bulk one-column backfill: archive replay, scoped online fetch, forbidden pending."""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from omnicrawler.cli import main
from omnicrawler.core.config import load_config
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.column_backfill import column_backfill, column_backfill_plan


def _fixture(tmp_path: Path):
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
    base = {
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
    policy = dict(base)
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
    return {"server": server, "hits": hits, "config": config_path, "policy": policy_path, "run": run_id,
            "workspace": workspace, "database": database}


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

