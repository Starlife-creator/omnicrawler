"""Read accepted occurrence coordinates in one SQLite snapshot, without upgrading the workspace."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from ..core.models import ExtractedRecord, StreamRecordRequest
from ..core.plugin_record_batch import IDENTITY_FIELD
from ..core.record_storage_identity import storage_identity
from ..core.utils import json_text
from ..pipeline.response_occurrence import (
    STAGE,
    _trusted_local_root,
    read_snapshot_receipt,
    restore_record_data,
)


def _sha(value: object) -> str:
    return hashlib.sha256(json_text(value).encode()).hexdigest()


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("业务字段重复")
    return result


def _business(data: dict, roles: dict[str, str], links: list[dict]) -> dict:
    """SSE data is text. Parse only explicitly selected, unambiguous JSON members."""
    result = {}
    for role, name in roles.items():
        if links[0]["basis"] == "ordered_sse_v1" and name.startswith("data."):
            payload = json.loads(data["data"], object_pairs_hook=_unique_fields)
            if not isinstance(payload, dict) or not name[5:]:
                raise ValueError("缺少 SSE 业务字段")
            value = payload[name[5:]]
            field = "data"
        else:
            value = data[name]
            field = name
        if (any(field not in link["field_sha256"] for link in links)
                or type(value) not in (str, int) or not str(value).strip()):
            raise ValueError("业务身份字段为空或缺少证据")
        result[role] = {"field": name, "sha256": _sha(value)}
    return result


def _local(
    db: sqlite3.Connection, workspace: Path, run_id: str, row: sqlite3.Row, occurrence: str, data: dict,
) -> list[dict]:
    proof = read_snapshot_receipt(db, workspace, run_id, int(occurrence))
    if not proof or proof["status"] != "verified":
        return []
    receipt = proof["receipt"]
    if receipt.get("run_id") != run_id or not receipt.get("request_fingerprint"):
        return []  # Old observations are not silently upgraded.
    result = []
    for link in receipt["records"]:
        if link["record_id"] != row["record_id"]:
            continue
        source = receipt["request_fingerprint"]
        if receipt["basis"] == "producer_input":
            batch = json.loads(row["evidence_json"])["plugin_batch"]
            if (batch["run_id"] != run_id or batch["slot"] != link["slot"] or data[IDENTITY_FIELD] != link["slot"]
                    or link["source_key"] != receipt["source_key"] or row["request_fingerprint"] != source
                    or batch["producer"] != link["producer"] or batch["version"] != link["producer_version"]
                    or batch["dataset"] != link["dataset"]
                    or row["record_type"] != f"plugin.{link['producer']}.{link['dataset']}"
                    or batch["input_sha256"] != receipt["content_sha256"] or batch["request_fingerprint"] != source
                    or batch["entry_sha256"] != receipt["producer_sha256"]
                    or sorted(set(data) - {IDENTITY_FIELD}) != link["projected_fields"]):
                return []
            coordinates = {"slot": link["slot"], "producer_sha256": batch["entry_sha256"],
                           "producer": link["producer"], "source_key": link["source_key"],
                           "producer_version": link["producer_version"], "dataset": link["dataset"]}
            names = link["projected_fields"]
        elif receipt["basis"] == "native_json_selection":
            coordinates = {"item": link["item"], "item_path": receipt["item_path"],
                           "fields": link["fields"], "rule_sha256": receipt["rule_sha256"]}
            names = link["fields"]
        else:
            return []
        if not names or link["field_sha256"] != {name: _sha(data[name]) for name in names}:
            return []
        result.append({"basis": receipt["basis"], "response_id": int(occurrence),
                       "source": source, "version_sha256": receipt["content_sha256"],
                       "field_sha256": link["field_sha256"], **coordinates})
    return result


def _retired_disposition(db: sqlite3.Connection, run_id: str, bound: dict) -> dict | None:
    stage = "ordered_sse_v1"

    def checkpoint(key):
        return db.execute(
            "SELECT status,payload_json FROM stage_checkpoints WHERE run_id=? AND stage=? AND idempotency_key=?",
            (run_id, stage, key),
        ).fetchone()

    disposition = checkpoint("stop_disposition")
    if disposition is None:
        return {}
    stop = checkpoint("cooperative_stop")
    run = db.execute("SELECT status,finished_at,summary_json FROM runs WHERE run_id=?", (run_id,)).fetchone()
    if (disposition[0] != "succeeded" or not stop or stop[0] != "succeeded"
            or not run or run[0] != "cancelled" or not run[1] or db.execute(
                "SELECT 1 FROM export_commits WHERE run_id=? UNION ALL "
                "SELECT 1 FROM stage_checkpoints WHERE run_id=? AND stage='export_input' LIMIT 1",
                (run_id, run_id),
            ).fetchone()):
        return None
    summary = json.loads(run[2])
    if (summary.get("run_id") != run_id or summary.get("status") != "cancelled"
            or summary.get("export", {}).get("delivery_outcome")
            != {"status": "not_published", "reason": "cancelled"}):
        return None

    start, end = bound["start"], bound["cursor"]
    if type(start) is not int or type(end) is not int or not 0 < start <= end < 2**63:
        return None
    pin = hashlib.sha256()
    expected = start
    for key, status, raw in db.execute(
        "SELECT idempotency_key,status,payload_json FROM stage_checkpoints WHERE run_id=? AND stage=? "
        "AND idempotency_key GLOB 'event:*' ORDER BY CAST(substr(idempotency_key,7) AS INTEGER)",
        (run_id, stage),
    ):
        if status != "succeeded" or key != f"event:{expected}" or expected > end:
            return None
        frame = json.loads(raw)
        if (type(frame["id"]) is not int or frame["id"] != expected
                or frame["scope"] != bound["scope"] or frame["event_number"] != expected - start + 1
                or not re.fullmatch(r"[0-9a-f]{64}", frame["frame_sha256"])
                or len(frame["records"]) != 1
                or not re.fullmatch(r"[0-9a-f]{32}", frame["records"][0]["record_id"])):
            return None
        pin.update(json_text([expected, frame["frame_sha256"], frame["records"][0]["record_id"]]).encode())
        pin.update(b"\n")
        expected += 1
    observation = {"scope": bound["scope"], "generation": bound["generation"],
                   "cursor_sha256": _sha(bound), "frames_sha256": pin.hexdigest()}
    if expected != end + 1 or json.loads(stop[1]) != observation:
        return None
    prior_delivery = None
    prior = bound["previous"]
    if prior:
        published = db.execute(
            "SELECT e.result_json,c.payload_json FROM export_commits e JOIN stage_checkpoints c "
            "ON c.run_id=e.run_id AND c.idempotency_key=e.idempotency_key "
            "WHERE e.run_id=? AND e.idempotency_key=? AND e.status='succeeded' AND e.exporter='default' "
            "AND c.stage='export_input' AND c.status='succeeded'",
            (prior, prior + ":export:default"),
        ).fetchone()
        if published is None:
            return None
        prior_delivery = _sha([json.loads(published[0]), json.loads(published[1])])
    elif start != 1:
        return None
    if json.loads(disposition[1]) != {
        "kind": "confirmed-prepublication-stop-v1", "run_id": run_id, **observation, "previous": prior,
        "previous_cursor": start - 1, "previous_delivery_sha256": prior_delivery,
    }:
        return None
    return {"delivery_disposition": "not_published", "observation_disposition": "retained_for_replay"}


def _ordered(db: sqlite3.Connection, run_id: str, row: sqlite3.Row, key: str, event: dict, data: dict) -> list[dict]:
    cursor = db.execute(
        "SELECT payload_json FROM stage_checkpoints WHERE run_id=? AND stage='ordered_sse_v1' "
        "AND idempotency_key='cursor' AND status='succeeded'", (run_id,),
    ).fetchone()
    if not cursor:
        return []
    bound = json.loads(cursor[0])
    subscription = db.execute(
        "SELECT payload_json FROM stage_checkpoints WHERE run_id=? AND stage='ordered_sse_v1' "
        "AND idempotency_key='subscription' AND status='succeeded'", (run_id,),
    ).fetchone()
    if (not subscription or json.loads(subscription[0]) != {"scope": bound["scope"]}
            or bound["delivery_key"] != run_id + ":export:default"):
        return []
    number = event["id"]
    if (type(number) is not int or key != f"event:{number}" or event["scope"] != bound["scope"]
            or not bound["start"] <= number <= bound["cursor"] or event["request"] != row["request_fingerprint"]
            or event["event_number"] != number - bound["start"] + 1 or len(event["records"]) != 1):
        return []
    saved = event["records"][0]
    request = StreamRecordRequest(row["source_url"], _fingerprint_pin=event["request"],
                                  event_number=event["event_number"])
    record = ExtractedRecord(row["source_url"], row["record_type"], data)
    if (saved["record_id"] != row["record_id"] or storage_identity(run_id, request, record, 1)[0] != row["record_id"]
            or _sha(data) != saved["sha256"] or _sha({"id": str(number), **data}) != event["frame_sha256"]
            or saved["fields"] != {k: _sha(v) for k, v in data.items()}):
        return []
    disposition = _retired_disposition(db, run_id, bound)
    if disposition is None:
        return []
    return [{"basis": "ordered_sse_v1", "event_id": number, "scope": event["scope"],
             "source": event["request"], "version_sha256": event["frame_sha256"],
             "field_sha256": saved["fields"], **disposition}]


def read_record_occurrences(
    workspace: Path, run_id: str, record_id: str, *, business_fields: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Return evidence, not delivery status. Explicit field mappings never infer a predecessor."""
    roles = business_fields or {}
    if (roles.keys() - {"project", "lot", "version", "previous"}
            or any(not isinstance(k, str) or not k for k in roles.values())
            or len(set(roles.values())) != len(roles)):
        raise ValueError("业务坐标必须明确指定不同的项目、标段、版本或前序字段")
    missing = {"status": "unverified", "observations": []}
    path = workspace / "state.sqlite3"
    if not _trusted_local_root(workspace) or path.is_symlink() or not path.is_file():
        return missing
    try:
        from .workspace_databases import stable_readonly_sqlite_uri

        with closing(sqlite3.connect(stable_readonly_sqlite_uri(path), uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN")
            row = db.execute("SELECT * FROM records WHERE run_id=? AND record_id=?", (run_id, record_id)).fetchone()
            if row is None:
                return missing
            data = json.loads(row["data_json"])
            source_data, manual_fields = restore_record_data(db, record_id, data)
            links = []
            for hit in db.execute(
                "SELECT stage,idempotency_key,payload_json FROM stage_checkpoints "
                "WHERE run_id=? AND status='succeeded' AND stage IN (?, 'ordered_sse_v1') "
                "AND EXISTS (SELECT 1 FROM json_each(payload_json,'$.records') "
                "WHERE json_extract(value,'$.record_id')=?) ORDER BY CAST(idempotency_key AS INTEGER)",
                (run_id, STAGE, record_id),
            ):
                key = hit["idempotency_key"]
                found = (_local(db, workspace, run_id, row, key, source_data) if hit["stage"] == STAGE
                         else _ordered(db, run_id, row, key, json.loads(hit["payload_json"]), source_data))
                if not found:
                    return missing
                links.extend(found)
            if not links:
                return missing
            return {"status": "verified", "run_id": run_id, "record_id": record_id,
                    "observations": links, "distinct_sources": len({item["source"] for item in links}),
                    "business": _business(data, roles, links),
                    "manual_fields": sorted(manual_fields)}
    except (OSError, sqlite3.Error, KeyError, TypeError, ValueError, RecursionError, AttributeError):
        return missing
