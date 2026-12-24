"""Connection-local heads of the pending frontier. Only frontier owns work.

Index raw hosts, not mutable aliases or capacities. Re-evaluate both on the
current heads before each claim window. Local triggers follow rollbacks and
PRAGMA data_version invalidates the index after writes by other connections.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from heapq import heappop, heappush, nsmallest
from urllib.parse import urlsplit


def _host(url: str) -> str:
    return urlsplit(url).hostname or ""


ROLE_SQL = ("CASE WHEN kind='asset' THEN 'asset' WHEN depth=0 THEN 'seed' "
            "WHEN (json_extract(meta_json,'$._priority_next')=1 OR "
            "json_extract(meta_json,'$._api_pagination_generated')=1) THEN 'pagination' "
            "WHEN kind='page' THEN 'page' ELSE 'other' END")
_KEYS = f"""
    id, json_array(claim_host(url), json_extract(meta_json, '$._priority_route')),
    priority, depth, (json_extract(meta_json, '$._priority_next')=1 OR
                     json_extract(meta_json, '$._api_pagination_generated')=1),
    ({ROLE_SQL})
"""


def _role_clause(roles: frozenset[str] | None, *, column: str = "role") -> str:
    if roles is None:
        return "1"
    allowed = sorted(roles & {"seed", "pagination", "asset", "page", "other"})
    if not allowed:
        return "0"
    return f"{column} IN (" + ",".join("'" + item + "'" for item in allowed) + ")"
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
                     "priority REAL, depth INTEGER, turn INTEGER, role TEXT NOT NULL)")
        conn.execute("CREATE INDEX temp.claim_role_idx ON claim_heads(role)")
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


@contextmanager
def temporary_ties(conn: sqlite3.Connection, links: Sequence[tuple[str, str]]) -> Iterator[None]:
    """Break exact score ties in the connection-local index, never in frontier.

    The secondary sort key d >= 0 becomes -1/(1+d) in [-1,0), retaining
    order among nominees. No score increment can overtake a fractional score.
    """
    target = (" WHERE id=(SELECT id FROM frontier WHERE fingerprint=? AND url=? AND status='pending')"
              " AND COALESCE(turn,0)=0")
    try:
        conn.executemany("UPDATE temp.claim_heads SET depth=-1.0/(1+depth)" + target + " AND depth>=0", links)
        yield
    finally:
        conn.executemany("UPDATE temp.claim_heads SET depth=(SELECT depth FROM frontier WHERE id=claim_heads.id)"
                         + target, links)


def head_query(*, dfs: bool, due: bool, live: bool = False,
               roles: frozenset[str] | None = None) -> str:
    """Seek to the next bucket via its index, without scanning all pending rows."""
    order = _ORDERS["next" if due else "dfs" if dfs else "bfs"]
    turn = "AND turn=1" if due else ""
    depth = "(SELECT depth FROM claim_heads WHERE id=f.id) AS depth" if live else "f.depth"
    role = _role_clause(roles)
    return f"""
        WITH RECURSIVE active(bucket) AS (
            SELECT min(bucket) FROM claim_heads WHERE {role}
            UNION ALL
            SELECT (SELECT min(bucket) FROM claim_heads WHERE bucket > active.bucket AND {role})
            FROM active WHERE active.bucket IS NOT NULL
        )
        SELECT f.id, f.url, f.priority, {depth}, active.bucket
        FROM active CROSS JOIN frontier f
        WHERE active.bucket IS NOT NULL AND f.id=(
            SELECT id FROM claim_heads WHERE bucket=active.bucket {turn} AND {role} ORDER BY {order} LIMIT 1
        ) AND f.status='pending'
    """


def _sort_key(row: sqlite3.Row, *, dfs: bool, due: bool) -> tuple[float, float, int]:
    if due:
        return (0, 0, row["id"])
    if dfs:
        return (-row["depth"], -row["priority"], -row["id"])
    return (-row["priority"], row["depth"], row["id"])


def claim_batch(
    conn: sqlite3.Connection, *, dfs: bool, due: bool, wanted: int,
    domain_scope: Callable[[str], str], domain_capacity: Callable[[str], int],
    recent: Mapping[str, int], claimed_by_domain: Mapping[str, int], live: bool = False,
    roles: frozenset[str] | None = None,
) -> list[sqlite3.Row]:
    """Match SQL's (domain_rank, recent, pick_order) for one pagination window.

    The scheduler's capacity is per resolved scope. Aliases and routes share
    that quota, but their raw buckets each supply an independently sorted stream.
    Re-resolve on the next window, after accounting for all admitted rows.
    """
    groups: dict[str, list[tuple[tuple[float, float, int], int, str, int]]] = {}
    for head in conn.execute(head_query(dfs=dfs, due=due, live=live, roles=roles)):
        scope = domain_scope(head["url"])
        quota = domain_capacity(head["url"]) - claimed_by_domain.get(scope, 0)
        if quota > 0:
            key = _sort_key(head, dfs=dfs, due=due)
            heappush(groups.setdefault(scope, []), (key, head["id"], head["bucket"], quota))

    # Visit every raw bucket once, not once per requested row. Only if there
    # are fewer eligible scopes than slots do we need a second rank. Refill
    # just the winning streams, skipping the head already consumed.
    order = _ORDERS["next" if due else "dfs" if dfs else "bfs"]
    turn = "AND turn=1" if due else ""
    refill = (f"SELECT id, priority, depth FROM claim_heads WHERE bucket=? {turn} "
              f"AND {_role_clause(roles)} ORDER BY {order} LIMIT ? OFFSET 1")
    streams: dict[str, sqlite3.Cursor] = {}
    ids: list[int] = []
    try:
        for rank in range(1, wanted + 1):
            if not groups:
                break
            slots = wanted - len(ids)
            scopes = nsmallest(slots, groups, key=lambda s: (recent.get(s, 0), groups[s][0][0]))
            if len(scopes) == slots:
                ids.extend(groups[s][0][1] for s in scopes)
                break
            for scope in scopes:
                heap = groups[scope]
                _, row_id, bucket, quota = heappop(heap)
                ids.append(row_id)
                if rank >= quota:
                    del groups[scope]
                    continue
                if bucket not in streams:
                    streams[bucket] = conn.execute(refill, (bucket, wanted - rank))
                item = streams[bucket].fetchone()
                if item is not None:
                    key = _sort_key(item, dfs=dfs, due=due)
                    heappush(heap, (key, item["id"], bucket, quota))
                if not heap:
                    del groups[scope]
    finally:
        for stream in streams.values():
            stream.close()
    # Load the expensive payload only for winners, in admission order. Close
    # all index cursors before the caller's status updates fire the triggers.
    rows: list[sqlite3.Row] = []
    for row_id in ids:
        rows.extend(conn.execute("SELECT * FROM frontier WHERE id=? AND status='pending'", (row_id,)))
    return rows
