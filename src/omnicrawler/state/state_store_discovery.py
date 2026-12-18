"""Observed discovery paths and bounded, explicit omission reports."""
from __future__ import annotations

import json
import sqlite3
from typing import TYPE_CHECKING, Any

from ..core.utils import json_text, utcnow
from .browser_selection import BROWSER_SELECTION_KEY

# Recovery must not trust receipts that our own coverage report rejects.
_RECORDED_INVENTORY = (
    "i.status='recorded' AND CASE WHEN json_valid(i.payload_json) THEN "
    "json_type(i.payload_json, '$.observed_edges')='integer' "
    "AND json_extract(i.payload_json, '$.observed_edges')>=0 ELSE 0 END"
)
_KNOWN_INCOMPLETE_COUNTERS = (
    "known_discovery_gaps", "workspace_unfinished_requests", "historical_gap_paths", "failed_discovery_steps",
)


def run_end_coverage(summary: dict[str, Any], run_id: str) -> dict[str, Any]:
    """Project recorded facts only: the live workspace frontier may have changed."""
    facts: dict[str, Any] = {"observed_traversal": "unknown", "site_coverage": "unknown"}
    snapshot = summary.get("coverage")
    if not isinstance(snapshot, dict) or snapshot.get("run_id") != run_id:
        return facts
    traversal = snapshot.get("observed_traversal")
    if traversal not in ("partial", "observed_paths_exhausted", "unknown"):
        return facts
    facts["observed_traversal"] = traversal
    for key in (*_KNOWN_INCOMPLETE_COUNTERS, "unrecorded_discovery_steps"):
        count = snapshot.get(key)
        if type(count) is int and count >= 0:
            facts[key] = count
    if traversal == "observed_paths_exhausted":
        # Match the writer's precedence without filling historical gaps from the live frontier.
        if any(facts.get(key, 0) > 0 for key in _KNOWN_INCOMPLETE_COUNTERS):
            facts["observed_traversal"] = "partial"
        elif facts.get("unrecorded_discovery_steps", 0) > 0:
            facts["observed_traversal"] = "unknown"
    return facts


class DiscoveryMixin:
    conn: Any
    _lock: Any

    if TYPE_CHECKING:
        _browser_selection: str | None

        @staticmethod
        def _require_run_id(run_id: str | None) -> str | None: ...

    def save_discovery_edges(self, run_id: str, parent: str, edges: list[dict[str, Any]]) -> None:
        self._require_run_id(run_id)
        now = utcnow()
        with self._lock, self.conn:
            self.conn.executemany(
                "INSERT INTO stage_checkpoints(run_id, stage, idempotency_key, status, payload_json, updated_at) "
                "VALUES(?, 'discovery_edge', ?, ?, ?, ?) ON CONFLICT(run_id, stage, idempotency_key) "
                "DO UPDATE SET status=excluded.status, payload_json=excluded.payload_json, updated_at=excluded.updated_at",
                [(run_id, parent + ':' + edge['fingerprint'], edge['decision'], json_text(edge), now) for edge in edges],
            )

            # Only the private parent inventory owns historical selection evidence.
            # A later fresh seed can replace the frontier binding at the same fingerprint.
            inventory: dict[str, Any] = {"observed_edges": len(edges)}
            if self._browser_selection is not None and self.conn.execute(
                "SELECT 1 FROM frontier WHERE fingerprint=? AND render<>0", (parent,),
            ).fetchone():
                inventory[BROWSER_SELECTION_KEY] = self._browser_selection
            # Processor and source can both report this parent. Refresh only the count.
            self.conn.execute(
                "INSERT INTO stage_checkpoints(run_id, stage, idempotency_key, status, payload_json, updated_at) "
                "VALUES(?, 'discovery_inventory', ?, 'recorded', ?, ?) ON CONFLICT(run_id, stage, idempotency_key) "
                "DO UPDATE SET payload_json=json_set(stage_checkpoints.payload_json, '$.observed_edges', ?), "
                "updated_at=excluded.updated_at",
                (run_id, parent, json_text(inventory), now, len(edges)),
            )

    def _discovery_gap_receipt(self, run_id: str, parent: str) -> sqlite3.Row | None:
        """Missing legacy evidence is not equivalent to a damaged receipt."""
        self._require_run_id(run_id)
        with self._lock:
            receipt: sqlite3.Row | None = self.conn.execute(
                "SELECT CASE WHEN i.idempotency_key IS NULL THEN '{}' "
                f"WHEN {_RECORDED_INVENTORY} THEN i.payload_json ELSE 'null' END AS meta_json "
                "FROM stage_checkpoints e LEFT JOIN stage_checkpoints i "
                "ON i.run_id=e.run_id AND i.stage='discovery_inventory' AND i.idempotency_key=? "
                "WHERE e.run_id=? AND e.stage='discovery_edge' "
                "AND json_extract(e.payload_json,'$.parent_fingerprint')=? "
                "AND e.status IN ('depth_limit','scope_rejected','topic_prefilter','follow_filter') LIMIT 1",
                (parent, run_id, parent),
            ).fetchone()
            return receipt

    def clear_discovery_retry(self, fingerprint: str) -> None:
        with self._lock, self.conn:
            self.conn.execute("UPDATE frontier SET meta_json=json_remove(meta_json, '$.rediscover') WHERE fingerprint=?",
                              (fingerprint,))

    def discovery_coverage(self, run_id: str, *, limit: int = 100, offset: int = 0) -> dict[str, Any]:
        self._require_run_id(run_id)
        if type(limit) is not int or not 1 <= limit <= 1000 or type(offset) is not int or offset < 0:
            raise ValueError('coverage limit must be 1..1000 and offset must be nonnegative')
        with self._lock:
            run = self.conn.execute(
                "SELECT finished_at, CASE WHEN finished_at IS NOT NULL AND json_valid(summary_json) "
                "THEN json_object('coverage', json_extract(summary_json, '$.coverage')) END AS end_summary "
                "FROM runs WHERE run_id=?", (run_id,),
            ).fetchone()
            if run is None:
                raise ValueError('coverage run does not exist')
            decisions = {row['status']: row['n'] for row in self.conn.execute(
                "SELECT status, COUNT(*) n FROM stage_checkpoints WHERE run_id=? AND stage='discovery_edge' GROUP BY status",
                (run_id,),
            )}
            gap_sql = (
                " FROM stage_checkpoints e LEFT JOIN frontier f "
                "ON f.fingerprint=json_extract(e.payload_json, '$.fingerprint') "
                "WHERE e.run_id=? AND e.stage='discovery_edge' "
                "AND e.status IN ('depth_limit','topic_prefilter','scope_rejected','follow_filter') "
                "AND (f.status IS NULL OR f.status!='done')"
            )
            total = self.conn.execute('SELECT COUNT(*)' + gap_sql, (run_id,)).fetchone()[0]
            unique = self.conn.execute("SELECT COUNT(DISTINCT json_extract(e.payload_json, '$.fingerprint'))" + gap_sql,
                                       (run_id,)).fetchone()[0]
            rows = self.conn.execute('SELECT e.payload_json, f.status frontier_status' + gap_sql +
                                     ' ORDER BY e.idempotency_key LIMIT ? OFFSET ?', (run_id, limit, offset)).fetchall()
            gaps = [{**json.loads(row['payload_json']), 'frontier_status': row['frontier_status']} for row in rows]
            queue = {row['status']: row['n'] for row in self.conn.execute('SELECT status, COUNT(*) n FROM frontier GROUP BY status')}
            # Extra inventories (e.g. processor-discovered links) cannot stand
            # in for the missing receipt of a different parent or another run.
            # A positive inventory needs at least one durable edge, not an
            # equal distinct count (several observations can share one edge).
            steps = self.conn.execute(
                "SELECT COUNT(*), SUM(s.status!='succeeded'), COUNT(*) - COUNT(i.idempotency_key) "
                "FROM stage_checkpoints s LEFT JOIN stage_checkpoints i ON i.run_id=s.run_id "
                "AND i.stage='discovery_inventory' "
                "AND s.idempotency_key GLOB 'step:?*' AND i.idempotency_key=substr(s.idempotency_key, 6) "
                f"AND {_RECORDED_INVENTORY} "
                "AND CASE WHEN json_valid(i.payload_json) THEN CASE "
                "WHEN json_extract(i.payload_json, '$.observed_edges')=0 THEN 1 "
                "ELSE EXISTS (SELECT 1 FROM stage_checkpoints witness "
                "WHERE witness.run_id=i.run_id AND witness.stage='discovery_edge' "
                "AND witness.idempotency_key>(i.idempotency_key||':') "
                "AND witness.idempotency_key<(i.idempotency_key||';') "
                "AND CASE WHEN json_valid(witness.payload_json) THEN "
                "json_type(witness.payload_json,'$.parent_fingerprint')='text' "
                "AND json_extract(witness.payload_json,'$.parent_fingerprint')=i.idempotency_key "
                "AND json_type(witness.payload_json,'$.fingerprint')='text' "
                "AND witness.idempotency_key=i.idempotency_key||':'||json_extract(witness.payload_json,'$.fingerprint') "
                "ELSE 0 END) END ELSE 0 END "
                "WHERE s.run_id=? AND s.stage='discover'", (run_id,),
            ).fetchone()
            pending = sum(queue.get(key, 0) for key in ('pending', 'in_progress', 'failed', 'blocked'))
            historical_sql = gap_sql.replace('e.run_id=?', 'e.run_id!=?')
            historical = self.conn.execute('SELECT COUNT(*)' + historical_sql, (run_id,)).fetchone()[0]
            history_runs = self.conn.execute('SELECT e.run_id, COUNT(*) n' + historical_sql +
                                            ' GROUP BY e.run_id ORDER BY e.run_id LIMIT 20', (run_id,)).fetchall()
            history_total = self.conn.execute('SELECT COUNT(DISTINCT e.run_id)' + historical_sql, (run_id,)).fetchone()[0]
            unrecorded = steps[2]
            partial = bool(unique or pending or steps[1] or historical)
            result: dict[str, Any] = {
                'run_id': run_id, 'site_coverage': 'unknown',
                'observed_traversal': 'partial' if partial else 'observed_paths_exhausted' if steps[0] and not unrecorded else 'unknown',
                'discovery_decisions': decisions, 'known_discovery_gaps': unique,
                'gap_paths_total': total, 'gap_paths': gaps, 'offset': offset, 'limit': limit,
                'truncated': offset + len(gaps) < total,
                'next_offset': offset + len(gaps) if offset + len(gaps) < total else None,
                'workspace_frontier': queue, 'workspace_unfinished_requests': pending,
                'historical_gap_paths': historical, 'historical_gap_runs': [dict(row) for row in history_runs],
                'historical_runs_total': history_total, 'historical_runs_truncated': history_total > len(history_runs),
                'unrecorded_discovery_steps': unrecorded,
                'discovery_steps': steps[0], 'failed_discovery_steps': steps[1] or 0,
                'scope': 'Gap paths reflect this run against the current workspace frontier; coverage_at_run_end is historical.',
                'limitation': 'Only observed eligible links are counted; unseen pages and source-internal filters without diagnostics are unknown. Historical gaps may be stale and require review.',
            }
            if run["finished_at"]:
                # Never merge a stored gap list or arbitrary summary fields
                # into the current, paginated candidates for recovery.
                try:
                    summary = json.loads(run["end_summary"] or "{}")
                except (ValueError, RecursionError):
                    summary = {}
                result["coverage_at_run_end"] = run_end_coverage(summary, run_id)
            return result
