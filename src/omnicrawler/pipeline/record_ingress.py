"""Host acceptance of responses, stream messages and verified projection batches.

Producer-specific transforms, field quality and artifact validation happen before
this boundary. A projection is positive evidence only, never proof of a complete
response and never cause to notify an external target about entity changes.
"""
from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from contextvars import ContextVar
from typing import TYPE_CHECKING, Protocol

from ..core.models import (
    CrawlRequest,
    ExtractedRecord,
    FetchResult,
    ProjectedRecordRequest,
    StreamRecordRequest,
)
from ..core.plugin_record_batch import IDENTITY_FIELD
from ..core.record_storage_identity import ProjectionConflictError
from .response_occurrence import STAGE, LocalOccurrence, build_receipt

if TYPE_CHECKING:
    from ..core.config import AppConfig
    from ..services.metrics import RunMetrics
    from ..services.record_sinks import RecordSinkManager
    from ..state import StateStore


LOGGER = logging.getLogger(__name__)
# Sink options travel to a deferred legacy callback without widening its signature.
_SINK_OPTIONS: ContextVar[tuple[tuple[str, ...], int] | None] = ContextVar(
    "record_sink_options", default=None,
)


def pending_sink_options() -> tuple[tuple[str, ...], int]:
    """Options for the sink callback currently being invoked, if any."""
    return _SINK_OPTIONS.get() or ((), 0)


class _RecordHost(Protocol):
    config: AppConfig
    state: StateStore
    record_sinks: RecordSinkManager
    metrics: RunMetrics


def accept_stream_records(
    state: StateStore, run_id: str, request: CrawlRequest, records: list[ExtractedRecord],
    *, row_offset: int = 0,
) -> tuple[int, StreamRecordRequest]:
    """Commit one message and its high-water mark together, before mirroring.

    The same request may deliver identical messages more than once. Number
    arrivals within this run only; a reconnect is not a proven replay.
    """
    fingerprint = request.fingerprint
    with state.record_stage_transaction():
        previous = state.checkpoint(run_id, "stream_event", fingerprint)
        number = 1
        if previous is not None:
            payload = previous["payload"]
            last = payload.get("event_number") if isinstance(payload, dict) else None
            if previous["status"] != "succeeded" or type(last) is not int or last < 1:
                raise ValueError("流消息序号检查点无效，不能覆盖已接收的记录")
            number = last + 1
        event = StreamRecordRequest(request.url, _fingerprint_pin=fingerprint, event_number=number)
        inserted = state.save_records(run_id, event, records, row_offset=row_offset)
        state.save_checkpoint(run_id, "stream_event", fingerprint, {"event_number": number})
    return inserted, event


def accept_main_records(
    host: _RecordHost, run_id: str, request: CrawlRequest, records: list[ExtractedRecord],
    *, processor: str, deduplicate_by: tuple[str, ...], response: FetchResult | None = None,
    mirror_projected: bool = False, producer_digest: str | None = None,
    occurrence: LocalOccurrence | None = None,
    write_records: Callable[..., None] | None = None,
    row_offset: int = 0,
) -> int:
    """Commit the local batch and its observation together, then deliver to configured sinks."""
    if type(row_offset) is not int or row_offset < 0:
        raise ValueError("row_offset 必须为非负整数")
    projected = isinstance(request, ProjectedRecordRequest)
    if row_offset and projected:
        raise ValueError("已验证投影身份必须一次完整提交，row_offset 必须为 0")
    if (response is not None) == projected or (response is not None and response.request is not request):
        raise ValueError("主记录批次必须绑定唯一的响应或宿主投影来源")
    state = host.state
    changes = 0
    occurrence_receipt = None
    if occurrence is not None and records:
        try:
            occurrence_receipt = build_receipt(
                state, host.config.workspace, run_id, request, records, occurrence, deduplicate_by, producer_digest,
            )
        except (ValueError, sqlite3.Error, UnicodeError):
            LOGGER.warning("已省略无法验证的本地响应观测")
    with state.record_stage_transaction():
        if isinstance(request, ProjectedRecordRequest):
            # An identical retry is idempotent. A retry may fill a previously
            # missing slot, but must not silently replace accepted contents.
            previous = state.checkpoint(run_id, "projected_records", request.source_key)
            if deduplicate_by == (IDENTITY_FIELD,):
                if not producer_digest:
                    raise ProjectionConflictError("插件批次生产者摘要缺失")
                if previous is not None:
                    accepted = previous["payload"]
                    if previous["status"] != "succeeded" or not isinstance(accepted, dict):
                        raise ProjectionConflictError("插件批次回执无效")
                    if accepted.get("producer_sha256") != producer_digest:
                        raise ProjectionConflictError("同次运行的插件批次生产者不一致")
                    if accepted.get("request_fingerprint") != request.fingerprint:
                        raise ProjectionConflictError("插件批次回执的请求指纹缺失或不一致")
                    if accepted.get("identity_field") != IDENTITY_FIELD:
                        raise ProjectionConflictError("插件批次回执的身份字段缺失或不一致")
                    prior_ids = accepted.get("record_ids")
                    if (not isinstance(prior_ids, list) or not all(isinstance(rid, str) for rid in prior_ids)
                            or len(set(prior_ids)) != len(prior_ids)):
                        raise ProjectionConflictError("插件批次回执的记录清单无效")
            # Use the writer's IDs, including verified, already-present slots.
            # Any conflict still rolls back this source before its receipt or mirror.
            inserted, ids = state._write_record_rows(
                run_id, request, records, deduplicate_by=deduplicate_by,
                projection="source" if deduplicate_by in ((IDENTITY_FIELD,), ("pdf_record_key",)) else "shared",
            )
            if previous is not None and not set(previous["payload"]["record_ids"]).issubset(ids):
                raise ProjectionConflictError("同次运行的投影结果与已验收记录冲突")
            receipt = {"record_ids": ids}
            if deduplicate_by == (IDENTITY_FIELD,):
                state.save_checkpoint(run_id, "projected_records", request.source_key,
                                      {**receipt, "identity_field": IDENTITY_FIELD,
                                       "producer_sha256": producer_digest, "request_fingerprint": request.fingerprint})
            else:
                state.save_checkpoint(run_id, "projected_records", request.source_key, receipt)
        else:
            assert response is not None
            from ..services.record_notifications import notification_binding

            settings = host.config.section("updates")
            changes = len(state.track_semantic_changes(
                run_id, records, notification=notification_binding(host.config),
                identity_fields=tuple(settings.get("identity_fields", [])),
                ignored_fields=set(settings.get("ignored_fields", ["fetched_at", "updated_at", "crawl_time", "timestamp"])),
            ))
            inserted = state.save_records(
                run_id, request, records, deduplicate_by=deduplicate_by, row_offset=row_offset,
            )
            state.save_record_observation(run_id, response, records)
        if occurrence is not None and occurrence_receipt is not None:
            status, payload = occurrence_receipt
            key = str(occurrence.response_id)
            try:
                with state.page_transaction():
                    prior = state.checkpoint(run_id, STAGE, key)
                    if prior is None:
                        state.save_checkpoint(run_id, STAGE, key, payload, status=status)
                    elif prior["status"] != status or prior["payload"] != payload:
                        LOGGER.warning("已保留既有本地响应观测，没有重写")
            except sqlite3.Error:
                LOGGER.warning("本地响应观测写入未完成；原记录接收流程不变")
    if not projected:
        host.metrics.increment("omnicrawler_semantic_changes_total", changes)
    # External stores cannot participate in SQLite's transaction. Reprocessing
    # can supply its existing deferred writer; a failed strict sink still fails.
    # Existing mirrors were configured when projected document contents
    # could not leave SQLite. A task must explicitly include this new input.
    if not projected or (records and mirror_projected):
        if write_records is not None:
            token = _SINK_OPTIONS.set((deduplicate_by, row_offset))
            try:
                write_records(run_id, request, records)
            finally:
                _SINK_OPTIONS.reset(token)
        else:
            host.record_sinks.write(
                run_id, request, records,
                deduplicate_by=deduplicate_by, row_offset=row_offset,
            )
    host.metrics.increment("omnicrawler_records_total", inserted if projected else len(records), processor=processor)
    return inserted
