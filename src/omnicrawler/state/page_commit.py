"""Keep one page's discovered work private until its frontier acknowledgement."""
from __future__ import annotations

from copy import deepcopy
from typing import TYPE_CHECKING, Any

from ..core.models import CrawlRequest

if TYPE_CHECKING:
    from .state_store import StateStore


class PageCommit:
    """Used by the single consumer, never shared with fetch workers.

    Keep discovery order (including duplicate Next hints), acceptance policy,
    and the original pinned fingerprints. No SQLite write lock over fetch,
    parsing, plugin code, a mirror, or a hook.
    """

    def __init__(self, state: StateStore, run_id: str, parent: CrawlRequest):
        self.state, self.run_id, self.parent = state, run_id, parent
        self.children: list[tuple[CrawlRequest, bool]] = []
        self.edges: list[list[dict[str, Any]]] = []
        self._fresh: dict[str, CrawlRequest] = {}
        self._clear = False
        self._counts: dict[str, int] = {}

    def hold_counts(self, stage: str, summary: dict[str, Any]) -> None:
        # A completed discovery step can precede its parent acknowledgement.
        # Do not display uncommitted requests as already available.
        if summary.get("enqueued"):
            self._counts[stage] = summary["enqueued"]
            summary["enqueued"] = 0

    def enqueue(self, child: CrawlRequest) -> bool:
        key = child.fingerprint
        with self.state._lock:
            new = key not in self._fresh and not self.state.conn.execute(
                "SELECT 1 FROM frontier WHERE fingerprint=?", (key,),
            ).fetchone()
        # A processor may retain a mutable reference until its after_extract hook.
        frozen = deepcopy(child)
        if new:
            self._fresh[key] = frozen
        self.children.append((frozen, new))
        return new

    def enqueue_source(self, child: CrawlRequest, final_url: str, next_key: str | None) -> bool:
        # The same href can precede its Link: rel=next declaration. Preserve
        # first position, priority and hints. Never retag an existing DB row,
        # an unrelated referrer or a request with different render semantics.
        first = self._fresh.get(child.fingerprint)
        trail = child.meta.get("_api_pagination_seen")
        if (first is not None and child.fingerprint == next_key
                and child.meta.get("_api_pagination_generated") is True
                and isinstance(trail, list) and trail and trail[-1] == self.parent.fingerprint
                and not first.meta.get("_api_pagination_generated")
                and first.method == child.method == "GET" and first.body is child.body is None
                and first.kind == child.kind == "page" and first.url == child.url
                and first.render == child.render and first.headers == child.headers
                and first.parent_url == child.parent_url == final_url
                and first.depth == child.depth == self.parent.depth + 1
                and first.meta.get("root_url") == child.meta.get("root_url")):
            first.meta.update(_api_pagination_generated=True, _api_pagination_seen=list(trail))
        return self.enqueue(child)

    def save_discovery_edges(self, run_id: str, parent: str, edges: list[dict[str, Any]]) -> None:
        if run_id != self.run_id or parent != self.parent.fingerprint:
            raise ValueError("discovery is not bound to this page")
        self.edges.append(edges)

    def clear_discovery_retry(self, key: str) -> None:
        if key != self.parent.fingerprint:
            raise ValueError("discovery retry is not bound to this page")
        self._clear = True

    def confirm(self, final_url: str, status: int) -> None:
        state = self.state
        key = self.parent.fingerprint
        receipt: dict[str, Any] = {"url": final_url, "status": status}
        trail = self.parent.meta.get("_api_pagination_seen")
        if not self.parent.depth:
            receipt.update(chain_id=key, sequence=1)
        elif (self.parent.meta.get("_api_pagination_generated") is True and isinstance(trail, list)
              and 0 < len(trail) <= 2000 and all(isinstance(v, str) and len(v) == 64
                                                    and all(c in "0123456789abcdef" for c in v) for v in trail)):
            receipt.update(chain_id=trail[0], sequence=len(trail) + 1, prerequisite=trail[-1])
        with state.page_transaction():
            if not state.conn.execute(
                "SELECT 1 FROM frontier f JOIN runs r ON r.run_id=? WHERE f.fingerprint=? "
                "AND f.worker=r.run_id AND f.status='in_progress' AND r.finished_at IS NULL", (self.run_id, key),
            ).fetchone():
                raise ValueError("pagination parent is no longer active")
            for child, expected in self.children:
                if state.enqueue(child) != expected:
                    raise ValueError("frontier changed before page acknowledgement")
            if self.edges:
                # A later duplicate shares the edge key. Keep the actual
                # enqueue decision and count all observations in one inventory.
                edges = [row for block in self.edges for row in block]
                edges.sort(key=lambda row: row["decision"] == "enqueued")
                state.save_discovery_edges(self.run_id, key, edges)
            for stage, count in self._counts.items():
                updated = state.conn.execute(
                    "UPDATE stage_checkpoints SET payload_json=json_set(payload_json,'$.enqueued',?) "
                    "WHERE run_id=? AND stage=? AND idempotency_key=? AND status='succeeded'",
                    (count, self.run_id, stage, "step:" + key),
                )
                if updated.rowcount != 1:
                    raise ValueError("missing successful discovery receipt")
            if self._clear:
                state.clear_discovery_retry(key)
            state.mark_redirect_target_done(self.parent, final_url)
            if state.mark_done(key) != 1:
                raise ValueError("pagination parent was not acknowledged")
            state.save_checkpoint(self.run_id, "fetch", key, receipt)
