"""Connection-local heads of the pending frontier. Only frontier owns work.

Index raw hosts, not mutable aliases or capacities. Re-evaluate both on the
current heads before each admission. Local triggers follow rollbacks and
PRAGMA data_version invalidates the index after writes by other connections.
"""
from __future__ import annotations

import sqlite3
from urllib.parse import urlsplit


def _host(url: str) -> str:
    return urlsplit(url).hostname or ""


_KEYS = """
    id, json_array(claim_host(url), json_extract(meta_json, '$._priority_route')),
    priority, depth, (json_extract(meta_json, '$._priority_next')=1 OR
                     json_extract(meta_json, '$._api_pagination_generated')=1)
"""
_ORDERS = {
    "bfs": "priority DESC, depth, id",
    "dfs": "depth DESC, priority DESC, id DESC",
    "next": "id",
}


def prepare_heads(conn: sqlite3.Connection, *, dfs: bool) -> None:
    """Called inside claim's transaction. No persistent schema changes."""
    if not conn.execute("SELECT 1 FROM sqlite_temp_master WHERE name='claim_heads'").fetchone():
        conn.create_function("claim_host", 1, _host, deterministic=True)
        conn.execute("CREATE TEMP TABLE claim_heads(id INTEGER PRIMARY KEY, bucket TEXT NOT NULL, "
                     "priority REAL, depth INTEGER, turn INTEGER)")
        conn.execute("CREATE INDEX temp.claim_first ON claim_heads(bucket, priority DESC, depth, id)")
        conn.execute("CREATE INDEX temp.claim_next ON claim_heads(bucket, id) WHERE turn=1")
        conn.execute("CREATE TEMP TABLE claim_version(version INTEGER)")
        # Copy only sorting keys. Avoid including URLs, bodies and headers in the index.
        add = f"INSERT INTO claim_heads SELECT {_KEYS} FROM frontier WHERE id=NEW.id AND status='pending';"
        remove = "DELETE FROM claim_heads WHERE id=OLD.id;"
        conn.execute("CREATE TEMP TRIGGER claim_insert AFTER INSERT ON main.frontier "
                     f"WHEN NEW.status='pending' BEGIN {add} END")
        conn.execute("CREATE TEMP TRIGGER claim_update AFTER UPDATE OF status,url,priority,depth,meta_json "
                     "ON main.frontier WHEN OLD.status='pending' OR NEW.status='pending' "
                     f"BEGIN {remove} {add} END")
        conn.execute("CREATE TEMP TRIGGER claim_delete AFTER DELETE ON main.frontier "
                     f"WHEN OLD.status='pending' BEGIN {remove} END")
    if dfs:
        conn.execute("CREATE INDEX IF NOT EXISTS temp.claim_deep ON claim_heads(bucket, depth DESC, priority DESC, id DESC)")
    version = conn.execute("PRAGMA main.data_version").fetchone()[0]
    if not conn.execute("SELECT 1 FROM claim_version WHERE version=?", (version,)).fetchone():
        conn.execute("DELETE FROM claim_heads")
        conn.execute(f"INSERT INTO claim_heads SELECT {_KEYS} FROM frontier WHERE status='pending'")
        conn.execute("DELETE FROM claim_version")
        conn.execute("INSERT INTO claim_version VALUES(?)", (version,))


def head_query(*, dfs: bool, due: bool) -> str:
    """Seek to the next bucket via its index, without scanning all pending rows."""
    order = _ORDERS["next" if due else "dfs" if dfs else "bfs"]
    turn = "AND turn=1" if due else ""
    return f"""
        WITH RECURSIVE active(bucket) AS (
            SELECT min(bucket) FROM claim_heads
            UNION ALL
            SELECT (SELECT min(bucket) FROM claim_heads WHERE bucket > active.bucket)
            FROM active WHERE active.bucket IS NOT NULL
        )
        SELECT f.id, f.url, f.priority, f.depth, f.fingerprint, f.meta_json
        FROM active CROSS JOIN frontier f
        WHERE active.bucket IS NOT NULL AND f.id=(
            SELECT id FROM claim_heads WHERE bucket=active.bucket {turn} ORDER BY {order} LIMIT 1
        ) AND f.status='pending'
    """
