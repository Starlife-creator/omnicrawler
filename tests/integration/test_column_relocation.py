"""A relocated project keeps archive column evidence but still rejects real configuration changes."""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from omnicrawler.core.config import load_config
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.column_preview import preview_column
from omnicrawler.services.column_revisions import accept_column, show_column
from omnicrawler.services.workspace import WorkspaceManager
from omnicrawler.services.workspace_import import import_package


def test_relocated_project_keeps_archive_cell_evidence_and_fails_closed_without_original(tmp_path: Path) -> None:
    pages = {
        "a": [{"sku": "a-r1", "old": "old", "new": "N1"}, {"sku": "a-r2", "old": "old", "new": None}],
        "b": [{"sku": "b-r1", "old": "old", "new": "N2"}, {"sku": "b-r2", "old": "old", "new": None}],
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            name = self.path.rsplit("/", 1)[-1]
            body = json.dumps({"items": pages[name]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_port
    try:
        cfg = tmp_path / "task.yaml"
        cfg.write_text(json.dumps({
            "project": {"name": "relocate", "task_id": "relocate", "workspace": "work", "root": "."},
            "source": {"kind": "rest", "seeds": [f"http://127.0.0.1:{port}/a", f"http://127.0.0.1:{port}/b"]},
            "http": {"allow_private_network": True, "respect_robots": False, "delay_seconds": 0, "retries": 0,
                     "auto_browser_fallback": False},
            "egress": {"enabled": True, "allowed_schemes": ["http"], "allowed_ports": [port],
                       "allowed_domains": ["127.0.0.1"], "maximum_requests": 10},
            "crawl": {"allow_domains": ["127.0.0.1"], "same_host": False, "concurrency": 1, "max_pages": 2, "max_depth": 0},
            "extract": {"mode": "json", "item_path": "$.items[*]",
                        "fields": {"sku": {"path": "sku"}, "old": {"path": "old"}}},
            "updates": {"enabled": True, "identity_fields": ["sku"]},
            "incremental": {"archive_raw": True},
            "outputs": {"jsonl": True, "csv": False, "xlsx": False},
        }), encoding="utf-8")
        run = ApplicationService(cfg).run()
        assert run["status"] == "succeeded"
        run_id = run["run_id"]
        with closing(sqlite3.connect(tmp_path / "work" / "state.sqlite3")) as db:
            rid, = db.execute("SELECT record_id FROM records WHERE run_id=? ORDER BY record_id LIMIT 1", (run_id,)).fetchone()
        original = preview_column(load_config(cfg), run_id=run_id, record_id=rid, field="new", json_path="new")
        original_row = next(row for row in original["candidates"] if row["after"] in {"N1", "N2"})
        rid = original_row["record_id"]
        assert original["status"] == "preview" and original_row["after"] in {"N1", "N2"}
        package = tmp_path / "relocated.zip"
        WorkspaceManager(load_config(cfg)).package(package, kind="complete")
        moved = tmp_path / "moved"
        import_package(package, moved)
        moved_cfg = moved / "config.yaml"
        moved_preview = preview_column(load_config(moved_cfg), run_id=run_id, record_id=rid, field="new", json_path="new")
        moved_row = next(row for row in moved_preview["candidates"] if row["record_id"] == rid)
        assert moved_preview["status"] == "preview"
        assert moved_row["after"] == original_row["after"]
        assert moved_row["confirm_token"] == original_row["confirm_token"]
        accepted = accept_column(load_config(moved_cfg), run_id=run_id, record_id=rid, field="new", json_path="new",
                                 confirm=moved_row["confirm_token"], reason="搬迁后确认")
        assert accepted["status"] == "accepted"
        shown = show_column(load_config(moved_cfg), run_id=run_id, record_id=rid, revision=accepted["revision_id"])
        assert shown["after"] == original_row["after"]
        with closing(sqlite3.connect(moved / "workspace" / "state.sqlite3")) as db:
            fp, = db.execute("SELECT request_fingerprint FROM records WHERE run_id=? AND record_id=?", (run_id, rid)).fetchone()
            raw_path, = db.execute(
                "SELECT raw_path FROM responses WHERE run_id=? AND request_fingerprint=? AND raw_path IS NOT NULL",
                (run_id, fp),
            ).fetchone()
        Path(raw_path).unlink()
        blocked = preview_column(load_config(moved_cfg), run_id=run_id, record_id=rid, field="new", json_path="new")
        assert blocked["status"] == "blocked" and blocked["reason"] and not blocked["candidates"]
    finally:
        server.shutdown()
        server.server_close()
