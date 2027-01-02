"""Shadow receipts for accepted, explicitly local input occurrences."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..core.archived_source import read_archived_source
from ..core.models import CrawlRequest, ExtractedRecord, FetchResult, ProjectedRecordRequest
from ..core.plugin_record_batch import IDENTITY_FIELD
from ..core.record_storage_identity import storage_identity_payload
from ..core.utils import json_text
from ..sources.local_files import MAX_LOCAL_BYTES

if TYPE_CHECKING:
    from ..core.config import AppConfig
    from ..state import StateStore

STAGE = "record_observation_occurrence_v1"


def enabled(config: AppConfig) -> bool:
    """A diagnostic opt-in, not a new plan or authority to open a sink."""
    if os.environ.get("OMNICRAWL_LOCAL_RESPONSE_OCCURRENCES") != "1" or config.trial:
        return False
    storage = config.section("storage")
    objects, records = storage.get("objects"), storage.get("records")
    return (
        config.source_kind == "file"
        and isinstance(config.section("source").get("local_files"), list)
        and config.section("incremental").get("skip_unchanged") is False
        and isinstance(objects, dict) and objects.get("backend") == "local"
        and isinstance(records, dict) and records.get("backends") == []
    )


@dataclass(frozen=True, slots=True)
class LocalOccurrence:
    response_id: int
    result: FetchResult
    item_path: str = ""
    field_names: tuple[str, ...] = ()
    rule_sha256: str = ""


_ARCHIVE_SUFFIXES = {".json", ".txt", ".csv", ".tsv", ".xml", ".bin"}


def _native_path(path: Path) -> bool:
    return path.is_absolute() and ".." not in path.parts and not str(path).startswith(("//", "\\\\"))


def _trusted_local_root(workspace: Path) -> bool:
    if not _native_path(workspace):
        return False
    return not any(part.is_symlink() or getattr(part, "is_junction", lambda: False)()
                   for part in (*reversed(workspace.parents), workspace))


def restore_record_data(
    db: sqlite3.Connection, record_id: str, data: dict[str, Any],
) -> tuple[dict[str, Any], set[str]]:
    """Undo the recorded manual-edit chain for source-observation verification.

    A manual correction overrides a delivered cell; it must not make the original
    accepted observation disappear. Replay every edit for each field in sequence
    and return the pre-edit values only when the current row equals the final edit.
    Any broken chain fails closed.
    """
    if not isinstance(data, dict):
        return data, set()
    rows = list(db.execute(
        "SELECT field_name, old_value_json, new_value_json FROM record_edits WHERE record_id=? ORDER BY id",
        (record_id,),
    ))
    if not rows:
        return dict(data), set()
    originals: dict[str, Any] = {}
    latest: dict[str, str] = {}
    try:
        for row in rows:
            field = row[0]
            if not isinstance(field, str) or not field:
                return dict(data), set()
            old = json.loads(row[1]) if row[1] is not None else None
            new = json.loads(row[2]) if row[2] is not None else None
            old_text, new_text = json_text(old), json_text(new)
            if field in latest and latest[field] != old_text:
                return dict(data), set()
            originals.setdefault(field, old)
            latest[field] = new_text
        for field, new_text in latest.items():
            if field not in data or json_text(data[field]) != new_text:
                return dict(data), set()
    except (TypeError, ValueError):
        return dict(data), set()
    restored = dict(data)
    for field, value in originals.items():
        restored[field] = value
    return restored, set(originals)


def archived_bytes_match(row: dict[str, Any], *, workspace: Path) -> bool:
    """Verify only a canonical host-owned object via the existing safe archive reader."""
    raw, size = row["raw_path"], row["size_bytes"]
    if not isinstance(raw, str) or not raw or type(size) is not int or not 0 <= size <= MAX_LOCAL_BYTES:
        return False
    path = Path(raw)
    archive_root = workspace / "raw"
    if (not _native_path(path) or path.parent != archive_root or path.suffix.lower() not in _ARCHIVE_SUFFIXES
            or path.stem != f"{row['request_fingerprint']}_{str(row['content_sha256'])[:12]}"):
        return False
    try:
        if (not _trusted_local_root(workspace) or archive_root.is_symlink()
                or getattr(archive_root, "is_junction", lambda: False)()):
            return False
        read_archived_source(archive_root, workspace, row, MAX_LOCAL_BYTES,
                             label="本地响应", suffixes=_ARCHIVE_SUFFIXES)
        return True
    except (OSError, ValueError):
        return False


def build_receipt(
    state: StateStore, workspace: Path, run_id: str, request: CrawlRequest, records: list[ExtractedRecord],
    contract: LocalOccurrence, deduplicate_by: tuple[str, ...], producer_digest: str | None,
) -> tuple[str, dict[str, Any]]:
    result = contract.result
    if not (result.status == 200 and result.meta.get("local_import") is True
            and result.final_url == result.request.url and not result.meta.get("not_modified")
            and result.request.fingerprint == request.fingerprint):
        raise ValueError("本地观测未绑定同一次正文响应")
    row = state.local_response_archive(run_id, contract.response_id, result)
    digest = hashlib.sha256(result.body).hexdigest()
    if row is None or (row["content_sha256"], row["size_bytes"]) != (digest, len(result.body)):
        raise ValueError("本地观测响应行与正文不一致")
    reply: dict[str, Any] = {
        "response_id": contract.response_id, "content_sha256": digest, "size_bytes": len(result.body),
        "request_fingerprint": request.fingerprint, "run_id": run_id,
    }
    if not archived_bytes_match(dict(row), workspace=workspace):
        # Never make an unverified link or let a shadow archive problem change the normal result.
        return "unverified", {**reply, "reason": "archive_bytes_unverified"}
    projected = isinstance(request, ProjectedRecordRequest)
    if not projected and (request is not result.request or not contract.rule_sha256):
        raise ValueError("本地普通观测缺少真实提取上下文")
    if projected and (deduplicate_by != (IDENTITY_FIELD,) or not producer_digest):
        raise ValueError("本地投影观测缺少宿主生产者上下文")
    field_slots = sum(len(record.data) for record in records) if projected else len(records) * len(contract.field_names)
    if len(records) > 1000 or field_slots > 4096:
        return "unverified", {**reply, "reason": "occurrence_limit"}
    links = []
    for index, record in enumerate(records, 1):
        record_id, data_sha, _ = storage_identity_payload(run_id, request, record, index, deduplicate_by)
        if data_sha is None:
            return "unverified", {**reply, "reason": "stable_record_key_required"}
        if isinstance(request, ProjectedRecordRequest):
            slot = record.data.get(IDENTITY_FIELD)
            proof = record.evidence.get("plugin_batch", {})
            if (not isinstance(proof, dict) or index > len(request.record_keys)
                    or slot != request.record_keys[index - 1] or proof.get("slot") != slot
                    or proof.get("run_id") != run_id or proof.get("entry_sha256") != producer_digest
                    or proof.get("input_sha256") != digest or proof.get("request_fingerprint") != request.fingerprint):
                raise ValueError("本地投影观测与已验收的宿主槽位不一致")
            # A producer output is sourced from the input, not a directly selected source field.
            fields = sorted(set(record.data) - {IDENTITY_FIELD})
            location: dict[str, Any] = {
                "slot": slot, "projected_fields": fields, "producer": proof.get("producer"),
                "producer_version": proof.get("version"), "dataset": proof.get("dataset"),
                "source_key": request.source_key,
            }
        else:
            item = record.evidence.get("item")
            if type(item) is not int or item < 1 or record.source_url != result.final_url:
                return "unverified", {**reply, "reason": "native_item_coordinate_unavailable"}
            locations: dict[str, dict[str, str | int]] = {}
            for field in contract.field_names:
                evidence = record.evidence.get(field)
                if field in record.data and isinstance(evidence, dict):
                    path, matches = evidence.get("path"), evidence.get("matches")
                    if isinstance(path, str) and type(matches) is int and matches > 0:
                        locations[field] = {"path": path, "matches": matches}
            location = {"item": item, "fields": locations}
        selected_fields = location.get("projected_fields", location.get("fields", {}))
        links.append({"record_id": record_id, "record_sha256": data_sha, **location,
                      "field_sha256": {name: hashlib.sha256(json_text(record.data[name]).encode()).hexdigest()
                                       for name in selected_fields}})
    details = ({"basis": "producer_input", "source_key": request.source_key, "producer_sha256": producer_digest}
               if isinstance(request, ProjectedRecordRequest) else
               {"basis": "native_json_selection", "item_path": contract.item_path, "rule_sha256": contract.rule_sha256})
    payload = {**reply, **details, "records": links}
    if len(json_text(payload).encode()) > MAX_LOCAL_BYTES:
        return "unverified", {**reply, "reason": "occurrence_limit"}
    return "succeeded", payload

def read_local_receipt(workspace: Path, run_id: str, response_id: int) -> dict[str, Any] | None:
    """Read a historic link and verify that its material and accepted row still exist.

    Neither a previously verified status nor a current relative path is custody.
    Never return an archive path or substitute a current result for expired evidence.
    """
    if type(response_id) is not int or not 0 < response_id < 2**63:
        raise ValueError("响应 ID 无效")
    if not _trusted_local_root(workspace):
        return None
    database = workspace / "state.sqlite3"
    if database.is_symlink() or getattr(database, "is_junction", lambda: False)() or not database.is_file():
        return None
    from ..services.workspace_databases import stable_readonly_sqlite_uri

    with closing(sqlite3.connect(stable_readonly_sqlite_uri(database), uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        return read_snapshot_receipt(db, workspace, run_id, response_id)


def read_snapshot_receipt(
    db: sqlite3.Connection, workspace: Path, run_id: str, response_id: int,
) -> dict[str, Any] | None:
    """Use the caller's read transaction for a consistent multi-observation lookup."""
    row = db.execute(
        "SELECT c.status,c.payload_json,r.raw_path,r.content_sha256,r.size_bytes,"
        "r.url,r.final_url,r.request_fingerprint,r.status_code,r.content_type,r.charset "
        "FROM stage_checkpoints c LEFT JOIN responses r ON r.run_id=c.run_id AND r.id=? AND r.status_code=200 "
        "WHERE c.run_id=? AND c.stage=? AND c.idempotency_key=?",
        (response_id, run_id, STAGE, str(response_id)),
    ).fetchone()
    if row is None:
        return None
    status, raw, digest, size = row["status"], row["payload_json"], row["content_sha256"], row["size_bytes"]
    receipt = json.loads(raw)
    if not isinstance(receipt, dict):
        return {"status": "unverified", "reason": "record_binding_unavailable"}
    if status != "succeeded":
        return {"status": "unverified", "reason": receipt.get("reason", "unverified_at_acceptance")}
    if (receipt.get("run_id", run_id) != run_id
            or receipt.get("request_fingerprint", row["request_fingerprint"]) != row["request_fingerprint"]):
        return {"status": "unverified", "reason": "response_binding_unavailable"}
    if ((receipt.get("response_id"), receipt.get("content_sha256"), receipt.get("size_bytes"))
            != (response_id, digest, size) or not isinstance(digest, str) or type(size) is not int):
        return {"status": "unverified", "reason": "response_binding_unavailable"}
    if not archived_bytes_match(dict(row), workspace=workspace):
        return {"status": "unverified", "reason": "archive_bytes_unverified"}
    records = receipt.get("records")
    if not isinstance(records, list) or not records:
        return {"status": "unverified", "reason": "record_binding_unavailable"}
    observed = {}
    original_observed = {}
    for record_id, data in db.execute(
        "SELECT r.record_id,r.data_json FROM records r WHERE r.run_id=? AND r.record_id IN "
        "(SELECT json_extract(value,'$.record_id') FROM json_each(?, '$.records'))", (run_id, raw),
    ):
        observed[record_id] = hashlib.sha256(data.encode("utf-8")).hexdigest()
        try:
            restored, edited = restore_record_data(db, record_id, json.loads(data))
        except (TypeError, ValueError):
            restored, edited = {}, set()
        original_observed[record_id] = (
            hashlib.sha256(json_text(restored).encode("utf-8")).hexdigest() if edited else None
        )
    if any(not isinstance(link, dict) or not isinstance(link.get("record_id"), str)
           or not isinstance(link.get("record_sha256"), str)
           or (observed.get(link["record_id"]) != link["record_sha256"]
               and original_observed.get(link["record_id"]) != link["record_sha256"])
           for link in records):
        return {"status": "unverified", "reason": "record_binding_unavailable"}
    return {"status": "verified", "receipt": receipt}
