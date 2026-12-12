"""One record ID definition for persistence and provenance."""
from __future__ import annotations

import hashlib
import uuid

from .models import CrawlRequest, ExtractedRecord, StreamRecordRequest
from .utils import json_text


class ProjectionConflictError(ValueError):
    """A verified source batch cannot replace previously accepted records in this run."""


def stream_record_key(run_id: str, request: StreamRecordRequest, record_type: str, index: int) -> str:
    """Share a versioned event coordinate, not a content hash, with every mirror."""
    return json_text(["stream-v1", run_id, request.fingerprint, request.event_number, record_type, index])


def storage_identity(run_id: str, request: CrawlRequest, record: ExtractedRecord,
                     index: int, deduplicate_by: tuple[str, ...] = ()) -> tuple[str, bool]:
    record_id, digest, _ = storage_identity_payload(run_id, request, record, index, deduplicate_by)
    return record_id, digest is not None


def storage_identity_payload(
    run_id: str, request: CrawlRequest, record: ExtractedRecord, index: int, deduplicate_by: tuple[str, ...],
) -> tuple[str, str | None, str | None]:
    """Return the ID and, for a stable key, its exact content digest and JSON.

    Identity-only callers need not encode positional records. The writer can
    bind the immutable text used for the digest, never a caller-supplied cache.
    """
    identity = [record.data.get(name) for name in deduplicate_by]
    stable = bool(identity) and all(value not in (None, "", []) for value in identity)
    # 2026-11-26: 键里必须带 record_type。
    #
    # 实测（写入 30 条列表 + 1 条单品）：两条记录的 record_id **完全相同**，
    # 后写的把先写的挤掉 —— DB 里只剩 29 + 1，**第 1 条列表记录静默消失**。
    #
    # 根因是两条路径不一致：stable 分支早就带了 record_type，
    # 非 stable 分支漏了。于是「同一页产出两种记录类型」时必然相撞。
    # 这不是字段问题、也不是 JSON-LD 问题 —— 任何多粒度产出都会踩到。
    key = f"{run_id}:{request.fingerprint}:{record.record_type}:{index}"
    digest = data_json = None
    if stable:
        data_json = json_text(record.data)
        digest = hashlib.sha256(data_json.encode("utf-8")).hexdigest()
        key = f"{run_id}:entity:{record.record_type}:{json_text(identity)}:{digest}"
    elif isinstance(request, StreamRecordRequest):
        key = stream_record_key(run_id, request, record.record_type, index)
    return uuid.uuid5(uuid.NAMESPACE_URL, key).hex, digest, data_json
