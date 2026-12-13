"""A failure position is evidence for review, not permission to replay a cursor."""
from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from ..core.config import AppConfig
from ..core.models import CrawlRequest
from ..services.delivery_views import load_unique_json
from ..state import StateStore

_KEY = re.compile("[a-f0-9]{64}")


def _object(raw: str) -> dict[str, Any]:
    try:
        doc = load_unique_json(raw)
    except (TypeError, ValueError, RecursionError):
        return {}
    return doc if isinstance(doc, dict) else {}


# One read snapshot, restricted to the requested failure page. Resolve the
# latest error first: an older 410 must not prove a different failure.
_EVIDENCE = """
WITH requested AS (
    SELECT json_extract(value,'$[0]') child, json_extract(value,'$[1]') parent FROM json_each(?)
), recent AS (
    SELECT id, request_fingerprint FROM errors WHERE run_id=? ORDER BY id DESC LIMIT 1000
), last_error AS (
    SELECT request_fingerprint, MAX(id) id FROM recent GROUP BY request_fingerprint
)
SELECT f.fingerprint, f.url, f.depth, f.worker, f.meta_json, f.updated_at,
       p.url prior_url, p.meta_json prior_meta, ack.payload_json receipt,
       declared.payload_json discovery, edge.payload_json link, failure.payload_json failed_step
FROM requested k
CROSS JOIN frontier f ON f.fingerprint=k.child AND f.worker=? AND f.status='failed'
CROSS JOIN frontier p ON p.fingerprint=k.parent AND p.worker=f.worker AND p.status='done'
CROSS JOIN last_error m ON m.request_fingerprint=k.child
CROSS JOIN errors e ON e.id=m.id
CROSS JOIN stage_checkpoints ack ON ack.run_id=f.worker AND ack.stage='fetch'
  AND ack.idempotency_key=k.parent AND ack.status='succeeded'
CROSS JOIN stage_checkpoints declared ON declared.run_id=f.worker AND declared.stage='discover'
  AND declared.idempotency_key='step:'||k.parent AND declared.status='succeeded'
CROSS JOIN stage_checkpoints edge ON edge.run_id=f.worker AND edge.stage='discovery_edge'
  AND edge.idempotency_key=k.parent||':'||k.child AND edge.status='enqueued'
CROSS JOIN stage_checkpoints failure ON failure.run_id=f.worker AND failure.stage='fetch'
  AND failure.idempotency_key='step:'||k.child AND failure.status='failed'
WHERE f.method='GET' AND p.method='GET' AND f.body IS NULL AND p.body IS NULL
  AND f.kind='page' AND p.kind='page' AND f.render=0 AND p.render=0
  AND f.headers_json='{}' AND p.headers_json='{}' AND f.parent_url=p.url AND p.depth+1=f.depth
  AND e.stage='fetch' AND e.error_type='PermanentFetchError' AND e.retryable=0
  AND e.url=f.url AND e.message=f.last_error AND f.last_error='HTTP 410: '||f.url
  AND NOT EXISTS (SELECT 1 FROM stage_checkpoints c WHERE c.run_id=f.worker AND c.stage='fetch'
                  AND c.idempotency_key=k.child AND c.status='succeeded')
  AND length(CAST(p.meta_json AS BLOB))<=262144
  AND length(ack.payload_json)+length(declared.payload_json)+length(edge.payload_json)+length(failure.payload_json)<=65536
"""


def _confirmed(row: sqlite3.Row, trail: list[str], seeds: set[str]) -> bool:
    key, depth, parent = row["fingerprint"], len(trail), trail[-1]
    meta, prior = _object(row["meta_json"]), _object(row["prior_meta"])
    receipt, discovery = _object(row["receipt"]), _object(row["discovery"])
    edge, failure = _object(row["link"]), _object(row["failed_step"])
    root, url = meta.get("root_url"), row["prior_url"]
    return (
        isinstance(root, str) and root in seeds and prior.get("root_url") == root
        and CrawlRequest(root).fingerprint == trail[0] and CrawlRequest(url).fingerprint == parent
        and CrawlRequest(row["url"]).fingerprint == key and row["depth"] == depth
        and prior.get("_api_pagination_seen", []) == trail[:-1]
        and (depth == 1 or prior.get("_api_pagination_generated") is True)
        and receipt.get("url") == url and type(receipt.get("status")) is int and receipt["status"] == 200
        and type(receipt.get("sequence")) is int and receipt["sequence"] == depth
        and receipt.get("chain_id") == trail[0]
        and receipt.get("prerequisite") == (trail[-2] if depth > 1 else None)
        and discovery.get("step_id") == "discover:" + parent and discovery.get("parent_id") == "fetch:" + parent
        and discovery.get("stop_reason") == "next_request_generated" and discovery.get("next_request_sha256") == key
        and type(discovery.get("pages_seen")) is int and discovery["pages_seen"] == depth
        and edge.get("decision") == "enqueued" and edge.get("kind") == "page"
        and edge.get("fingerprint") == key and edge.get("parent_fingerprint") == parent
        and edge.get("url") == row["url"] and edge.get("parent_url") == url
        and type(edge.get("depth")) is int and edge["depth"] == depth
        and failure.get("step_id") == "fetch:" + key and failure.get("error_type") == "PermanentFetchError"
        and ("http_status" not in failure or (type(failure["http_status"]) is int and failure["http_status"] == 410))
    )


def locate_failed_pages(config: AppConfig, state: StateStore, rows: list[dict[str, Any]]) -> None:
    """Only annotate the immediate predecessor, not completeness or expiry."""
    eligible: dict[str, tuple[dict[str, Any], list[str]]] = {}
    for item in rows:
        if not str(item["last_error"]).startswith("HTTP 410: "):
            continue
        meta = _object(item["meta_json"])
        if meta.get("_api_pagination_generated") is not True or "_auth_failure" in meta:
            continue
        item["pagination_position"] = {"status": "unknown"}
        trail = meta.get("_api_pagination_seen")
        if (isinstance(trail, list) and 0 < len(trail) < 2000
                and all(isinstance(v, str) and _KEY.fullmatch(v) for v in trail)
                and len(set(trail)) == len(trail) and item["fingerprint"] not in trail):
            eligible[item["fingerprint"]] = item, trail
    if not eligible or state.conn.in_transaction:
        return
    from ..pipeline._run import _comparison_scope
    from ..templates.capture import config_digest

    requested = json.dumps([[key, trail[-1]] for key, (_, trail) in eligible.items()])
    task = str(config.section("project").get("task_id", ""))
    identity = "id:" + task if task else "legacy:" + config.project_name
    seeds = {url for url in config.section("source").get("seeds", []) if isinstance(url, str)}
    # Recheck the original page's identity in the proof snapshot. No new
    # state.rows() audit writes, queue changes or network requests.
    with state.conn:
        state.conn.execute("BEGIN")
        latest = state.conn.execute("""
            SELECT r.run_id, s.payload_json FROM runs r JOIN run_identities i USING(run_id)
            JOIN stage_checkpoints s USING(run_id)
            WHERE r.rowid=(SELECT MAX(rowid) FROM runs) AND r.finished_at IS NOT NULL
              AND r.status IN ('partial_success','failed','cancelled') AND i.task_key=?
              AND r.project_name=? AND r.config_path=? AND s.stage='setup'
              AND s.idempotency_key='setup' AND s.status='succeeded' AND length(CAST(s.payload_json AS BLOB))<=2097152
        """, (identity, config.project_name, str(config.path))).fetchone()
        if not latest or not isinstance(latest[0], str) or not re.fullmatch("[a-f0-9]{32}", latest[0]):
            return
        setup = _object(latest[1])
        if (type(setup.get("page_commit")) is not int or setup["page_commit"] != 1
                or setup.get("config_sha256") != config_digest(config)
                or setup.get("comparison_scope") != _comparison_scope(config)):
            return
        for proof in state.conn.execute(_EVIDENCE, (requested, latest[0], latest[0])):
            item, trail = eligible[proof["fingerprint"]]
            if (all(proof[k] == item[k] for k in ("url", "meta_json", "worker", "updated_at"))
                    and item["last_error"] == "HTTP 410: " + item["url"] and _confirmed(proof, trail, seeds)):
                item["pagination_position"] = {
                    "status": "confirmed_parent", "run_id": proof["worker"], "chain_id": trail[0],
                    "parent_fingerprint": trail[-1], "confirmed_sequence": len(trail),
                    "failed_sequence": len(trail) + 1,
                }
