"""StateStore 的「响应与记录」域 —— 从 state_store.py 抽出的 Mixin（P1-3 第二批）。

覆盖响应落盘、记录批量写入与语义变更追踪：
``save_response`` / ``save_records`` / ``_preload_versions`` /
``track_semantic_changes`` / ``reset_record_stage``。

宿主共享方法（``_require_run_id`` / ``add_audit_event``）经 TYPE_CHECKING 声明；
``rows`` 作为通用查询入口保留在宿主。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from dataclasses import replace
from itertools import chain
from pathlib import Path
from time import perf_counter
from typing import TYPE_CHECKING, Any, Literal

from ..core.models import CrawlRequest, ExtractedRecord, FetchResult, ProjectedRecordRequest
from ..core.record_storage_identity import ProjectionConflictError, storage_identity_payload
from ..core.utils import json_text, utcnow
from ..quality.semantic_changes import (
    classify_observed_fields,
    compare_record_data,
    entity_checkpoint_key,
    historical_record_data,
    inferred_legacy_keys,
    legacy_identity_lookups,
    legacy_key_digest,
    public_record_identity,
    same_record_data,
    semantic_hash,
    stored_record_identity,
)
from .field_observations import FieldHistory, observation_scope, stable_pair
from .notification_queue import enqueue_event
from .record_fts import records_fts_ready
from .record_fts import search_records as fts_search
from .record_notification_policy import evaluate_policy, policy_events

# Two conflict policies × two fixed shapes: varying source sizes never grow
# the statement cache. Each bound row contains eight strings. Four bytes per
# Unicode code point is a conservative UTF-8 bound, without encoding a large
# JSON string a second time. Oversized rows still use the original single write.
_RECORD_BATCH_ROWS = 64
_RECORD_BATCH_BYTES = 1 << 20
_RECORD_CHARS_PER_ROW = _RECORD_BATCH_BYTES // (4 * _RECORD_BATCH_ROWS)
_RECORD_VALUES = "(?,?,?,?,?,?,?,?)"
_RECORD_PREFIX = {
    stable: f"INSERT OR {action} INTO records("
    "record_id,run_id,request_fingerprint,source_url,record_type,data_json,evidence_json,created_at) VALUES"
    for stable, action in ((False, "REPLACE"), (True, "IGNORE"))
}
_RECORD_SINGLE = {key: sql + _RECORD_VALUES for key, sql in _RECORD_PREFIX.items()}
_RECORD_MULTI = {key: sql + ",".join([_RECORD_VALUES] * _RECORD_BATCH_ROWS) for key, sql in _RECORD_PREFIX.items()}


def _write_record_tail(
    conn: sqlite3.Connection, stable: bool, rows: list[tuple[str, ...]], accepted: list[str] | None = None,
) -> int:
    affected = 0
    for row in rows:
        count = conn.execute(_RECORD_SINGLE[stable], row).rowcount
        affected += count
        if accepted is not None and count:
            accepted.append(row[0])
    return affected


def _flush_working_inserts(conn: sqlite3.Connection, run_id: str, accepted: list[str] | None) -> None:
    if accepted:
        conn.execute(
            "INSERT INTO working_record_changes(run_id,record_id,action) "
            "SELECT ?,value,'upsert' FROM json_each(?) ORDER BY CAST(key AS INTEGER)",
            (run_id, json_text(accepted)),
        )
        accepted.clear()


def _verify_ignored_projection(
    conn: sqlite3.Connection, run_id: str, fingerprint: str | None, ids: list[str],
    proof: dict[str, tuple[str, str, str]],
) -> None:
    """An ignored insert needs a matching row, not merely a matching ID.

    Keep the first evidence. Ordinary business keys can span sources, while
    plugin and PDF slots are bound to the particular verified input.
    """
    existing = conn.execute(
        "SELECT k.value,r.run_id,r.request_fingerprint,r.source_url,r.record_type,r.data_json "
        "FROM json_each(?) AS k LEFT JOIN records AS r ON r.record_id=k.value", (json_text(ids),),
    )
    for record_id, saved_run, fp, url, kind, raw in existing:
        expected_kind, expected_url, digest = proof[record_id]
        if (saved_run != run_id or kind != expected_kind
                or fingerprint is not None and (fp != fingerprint or url != expected_url)
                or not isinstance(raw, str) or hashlib.sha256(raw.encode("utf-8")).hexdigest() != digest):
            raise ProjectionConflictError("投影记录缺失或已被修改")


def _record_event_id(conn: sqlite3.Connection, parts: list[str], *, source_url: str | None, target_id: str,
                     old_keys: set[str] | None = None) -> str:
    legacy_id = uuid.uuid5(uuid.NAMESPACE_URL, json_text(parts)).hex
    if source_url is None:  # An explicit business key follows the entity between pages.
        return legacy_id
    # A historical replay must not resubmit a receipt that predates page-scoped
    # IDs. Keep its original key only for the page and target it actually covered.
    if conn.execute(
        "SELECT 1 FROM target_deliveries WHERE event_id=? AND target_id=? AND json_extract(body_json,'$.url')=?",
        (legacy_id, target_id, source_url),
    ).fetchone():
        return legacy_id
    for alias in old_keys or ():
        old_parts = [*parts[:-2], alias, parts[-1]]
        candidates = [uuid.uuid5(uuid.NAMESPACE_URL, json_text(p)).hex for p in (old_parts, [*old_parts, source_url])]
        for saved in conn.execute(
            "SELECT event_id, body_json FROM target_deliveries WHERE event_id IN (?,?) AND target_id=?",
            (*candidates, target_id),
        ):
            event = json.loads(saved["body_json"])
            if event.get("url") != source_url:
                continue
            data = historical_record_data(event.get("current_content"))
            if stored_record_identity(data, source_url) == parts[-2]:
                return str(saved["event_id"])
    return uuid.uuid5(uuid.NAMESPACE_URL, json_text([*parts, source_url])).hex


class RecordsMixin:
    """响应 / 记录域。"""

    # ---- 宿主契约 ----
    conn: sqlite3.Connection
    _lock: Any
    #: FTS5 是否可用（由 StateStore.__init__ 在建表后置位）。
    fts_enabled: bool
    write_batch_size: int | str | None

    if TYPE_CHECKING:
        path: Path

        @staticmethod
        def _require_run_id(run_id: str | None) -> str | None: ...
        def add_audit_event(self, *args: Any, **kwargs: Any) -> Any: ...
        def checkpoint(self, run_id: str, stage: str, idempotency_key: str) -> dict[str, Any] | None: ...
        def save_checkpoint(
            self, run_id: str, stage: str, idempotency_key: str, payload: dict[str, Any],
            *, status: str = "succeeded",
        ) -> None: ...

    def save_record_observation(
        self, run_id: str, result: FetchResult, records: list[ExtractedRecord],
    ) -> None:
        """Keep a per-request snapshot independently of incremental delivery."""
        self.save_checkpoint(run_id, "record_observation", result.request.fingerprint, {
            "content_sha256": result.content_hash,
            "final_url": result.final_url,
            "records": [
                {"source_url": r.source_url, "record_type": r.record_type, "data": r.data}
                for r in records
            ],
        })

    def reuse_record_observation(
        self, run_id: str, result: FetchResult, *, notification: dict[str, Any] | None = None,
        identity_fields: tuple[str, ...] = (), ignored_fields: set[str] | None = None,
    ) -> bool:
        """Reuse only a matching observed response under the same extraction scope."""
        setup = (self.checkpoint(run_id, "setup", "setup") or {}).get("payload", {})
        scope = setup.get("comparison_scope")
        if not scope:
            return False
        with self._lock:
            response = self.conn.execute(
                "SELECT content_sha256 FROM responses WHERE run_id=? AND request_fingerprint=? "
                "ORDER BY id DESC LIMIT 1", (run_id, result.request.fingerprint),
            ).fetchone()
            task_key, _scope = self._observation_context(run_id)
            row = self.conn.execute(
                "SELECT c.run_id, c.status, c.payload_json FROM stage_checkpoints c "
                "JOIN runs u ON u.run_id=c.run_id LEFT JOIN run_identities i ON i.run_id=c.run_id "
                "JOIN stage_checkpoints s ON s.run_id=c.run_id AND s.stage='setup' AND s.idempotency_key='setup' "
                "WHERE c.stage='record_observation' AND c.idempotency_key=? AND c.run_id<>? "
                "AND COALESCE(i.task_key, 'legacy:' || u.project_name)=? "
                "AND json_extract(s.payload_json,'$.comparison_scope')=? "
                "ORDER BY c.updated_at DESC, c.rowid DESC LIMIT 1",
                (result.request.fingerprint, run_id, task_key, scope),
            ).fetchone()
        if row is None or row["status"] != "succeeded":
            return False
        previous_setup = (self.checkpoint(row["run_id"], "setup", "setup") or {}).get("payload", {})
        if setup.get("page_commit") == 1 and previous_setup.get("page_commit") == 1:
            # An interrupted parent may have saved row observations but not
            # released its processor-derived children. Rebuild from the body.
            marker = self.checkpoint(row["run_id"], "fetch", result.request.fingerprint)
            if marker is None or marker["status"] != "succeeded":
                return False
        payload = json.loads(row["payload_json"])
        if (previous_setup.get("comparison_scope") != scope
                or payload.get("content_sha256") != (response["content_sha256"] if response else result.content_hash)
                or payload.get("final_url") != result.final_url):
            return False
        if notification:
            self.track_semantic_changes(
                run_id, [ExtractedRecord(item["source_url"], item["record_type"], item["data"])
                         for item in payload.get("records", [])],
                identity_fields=identity_fields, ignored_fields=ignored_fields, notification=notification,
            )
        self.save_checkpoint(run_id, "record_observation", result.request.fingerprint, payload)
        return True

    def save_response(
        self, run_id: str, result: FetchResult, raw_path: str | None,
        *, detect_same_url_changes: bool = True, keep_versions: bool = True,
    ) -> bool:
        return self.save_response_occurrence(
            run_id, result, raw_path, detect_same_url_changes=detect_same_url_changes, keep_versions=keep_versions,
        )[0]

    def save_response_occurrence(
        self, run_id: str, result: FetchResult, raw_path: str | None,
        *, detect_same_url_changes: bool = True, keep_versions: bool = True,
    ) -> tuple[bool, int]:
        """Persist and return this INSERT's own response ID, never a latest-row guess.

        ``detect_same_url_changes``（默认 True）：是否与**同 URL 的上一条**响应比对内容。

        ``keep_versions``（默认 True）：是否把每次看到的内容记进 ``content_versions``。

        ★ 2026-11-29 接线：这两个键此前**零读取点** —— 它们在 ``config_defaults``
        与两个模板里声明，而这里是**无条件**比对、无条件记账的。于是：

        - ``detect_same_url_changes: false`` 不会有任何效果（仍逐条比对上一条）；
        - ``keep_versions: false`` 也不会有任何效果（仍写 content_versions）。

        语义边界：
        - 关掉比对 ⇒ ``changed`` 一律为 True（「每次抓到的都是新内容」，
          下游的变更通知会因此变吵 —— 这是用户显式选择的取舍）；
        - 关掉记账 ⇒ 不再写 ``content_versions``（省库），但**不影响**
          ``record_versions`` 的语义版本链（那是另一张表，见 ``save_records``）。
        """
        self._require_run_id(run_id)
        now = utcnow()
        with self._lock, self.conn:
            latest = (
                self.conn.execute(
                    "SELECT content_sha256, content_type, charset, size_bytes, etag, last_modified FROM responses "
                    "WHERE final_url=? OR url=? ORDER BY id DESC LIMIT 1",
                    (result.final_url, result.request.url),
                ).fetchone()
                if detect_same_url_changes
                else None
            )
            not_modified = result.status == 304 or bool(result.meta.get("not_modified"))
            digest = latest["content_sha256"] if not_modified and latest else result.content_hash
            content_type = latest["content_type"] if not_modified and latest else result.content_type
            charset = latest["charset"] if not_modified and latest else result.charset
            size_bytes = int(latest["size_bytes"]) if not_modified and latest else len(result.body)
            etag = result.headers.get("etag") or (latest["etag"] if not_modified and latest else None)
            last_modified = result.headers.get("last-modified") or (
                latest["last_modified"] if not_modified and latest else None
            )
            changed = False if not_modified else latest is None or latest["content_sha256"] != digest
            cursor = self.conn.execute(
                """
                INSERT INTO responses(
                    run_id, request_fingerprint, url, final_url, status_code, content_type,
                    charset, size_bytes, content_sha256, raw_path, etag, last_modified,
                    changed, elapsed_seconds, fetched_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    run_id, result.request.fingerprint, result.request.url, result.final_url,
                    result.status, content_type, charset, size_bytes, digest,
                    raw_path, etag, last_modified,
                    int(changed), result.elapsed_seconds, now,
                ),
            )
            if keep_versions:
                existing = self.conn.execute(
                    "SELECT 1 FROM content_versions WHERE url=? AND content_sha256=?",
                    (result.final_url, digest),
                ).fetchone()
                if existing:
                    self.conn.execute(
                        "UPDATE content_versions SET last_seen_at=?, seen_count=seen_count+1 WHERE url=? AND content_sha256=?",
                        (now, result.final_url, digest),
                    )
                else:
                    self.conn.execute(
                        "INSERT INTO content_versions(url, content_sha256, first_seen_at, last_seen_at) VALUES(?,?,?,?)",
                        (result.final_url, digest, now, now),
                    )
            response_id = cursor.lastrowid
            if response_id is None:
                raise RuntimeError("response was not inserted")
        return changed, response_id

    def local_response_archive(self, run_id: str, response_id: int, result: FetchResult) -> sqlite3.Row | None:
        """Look up the supplied occurrence, without creating a query audit event."""
        with self._lock:
            return self.conn.execute(
                "SELECT id,url,final_url,request_fingerprint,status_code,content_type,charset,"
                "content_sha256,size_bytes,raw_path FROM responses "
                "WHERE id=? AND run_id=? AND status_code=200 AND request_fingerprint=? AND url=? AND final_url=?",
                (response_id, run_id, result.request.fingerprint, result.request.url, result.final_url),
            ).fetchone()

    def save_records(
        self, run_id: str, request: CrawlRequest, records: list[ExtractedRecord],
        *, deduplicate_by: tuple[str, ...] = (), row_offset: int = 0,
    ) -> int:
        return self._write_record_rows(
            run_id, request, records, deduplicate_by=deduplicate_by, row_offset=row_offset,
        )[0]

    def _write_record_rows(
        self, run_id: str, request: CrawlRequest, records: list[ExtractedRecord],
        *, deduplicate_by: tuple[str, ...], projection: Literal["source", "shared"] | None = None,
        row_offset: int = 0,
    ) -> tuple[int, list[str]]:
        """Return affected rows and, only for host projections, all bound IDs."""
        self._require_run_id(run_id)
        if type(row_offset) is not int or row_offset < 0:
            raise ValueError("row_offset 必须为非负整数")
        slots = None
        if row_offset and (projection is not None or isinstance(request, ProjectedRecordRequest)):
            raise ValueError("已验证投影身份必须一次完整提交，row_offset 必须为 0")
        if projection is not None:
            if (not isinstance(request, ProjectedRecordRequest) or len(records) != len(request.record_keys)
                    or len(set(request.record_keys)) != len(records)):
                raise ProjectionConflictError("投影记录身份缺失或重复")
            slots = request.record_keys
        if not records:
            return 0, []
        inserted = 0
        proof: dict[str, tuple[str, str, str]] = {}
        with self._lock, self.conn:
            accepted: list[str] | None = [] if self.conn.execute(
                "SELECT 1 FROM working_record_streams WHERE run_id=?", (run_id,),
            ).fetchone() else None
            configured = self.write_batch_size
            adaptive = configured == "adaptive"
            if configured is None:
                # Default StateStore constructor keeps the established writer:
                # multi-VALUES only for an active FTS index, scalar otherwise.
                batch = (
                    self.fts_enabled and len(records) >= _RECORD_BATCH_ROWS
                    and self.conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) >= 8 * _RECORD_BATCH_ROWS
                    and self.conn.getlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH) >= (
                        len(_RECORD_MULTI[False]) + (len(" RETURNING record_id") if accepted is not None else 0)
                    )
                    and records_fts_ready(self.conn)
                )
                batch_width = max_width = _RECORD_BATCH_ROWS
            else:
                wanted = _RECORD_BATCH_ROWS if adaptive else int(configured)
                max_by_vars = self.conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) // 8
                sql_base = len(_RECORD_PREFIX[False]) + (
                    len(" RETURNING record_id") if accepted is not None else 0
                )
                max_by_sql = max(1, (self.conn.getlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH) - sql_base)
                                  // (len(_RECORD_VALUES) + 1))
                max_width = max(1, min(256 if adaptive else wanted, max_by_vars, max_by_sql))
                batch_width = min(wanted, max_width)
                batch = batch_width >= 2
            pending: list[tuple[str, ...]] = []
            pending_chars = 0
            mode = bool(deduplicate_by)

            def flush_pending(use_batch: bool) -> None:
                nonlocal inserted, pending_chars, batch_width
                if not pending:
                    return
                started_at = perf_counter()
                if use_batch and len(pending) > 1:
                    sql = _RECORD_PREFIX[mode] + ",".join([_RECORD_VALUES] * len(pending))
                    args = tuple(chain.from_iterable(pending))
                    if accepted is None:
                        inserted += self.conn.execute(sql, args).rowcount
                    else:
                        saved = self.conn.execute(sql + " RETURNING record_id", args).fetchall()
                        inserted += len(saved)
                        # SQLite does not promise RETURNING order; restore ingress order.
                        saved_ids = {item[0] for item in saved}
                        for pending_row in pending:
                            if pending_row[0] in saved_ids:
                                accepted.append(pending_row[0])
                                saved_ids.remove(pending_row[0])
                        _flush_working_inserts(self.conn, run_id, accepted)
                else:
                    inserted += _write_record_tail(self.conn, mode, pending, accepted)
                pending.clear()
                pending_chars = 0
                if adaptive and batch:
                    elapsed = perf_counter() - started_at
                    if elapsed > 0.05:
                        batch_width = max(1, batch_width // 2)
                    elif elapsed < 0.01 and batch_width < max_width:
                        batch_width = min(max_width, batch_width * 2)

            for local_index, record in enumerate(records, 1):
                # Callers splitting one source pass the absolute start they
                # froze before splitting; batch width never changes identity.
                index = row_offset + local_index
                record_id, digest, data_json = storage_identity_payload(run_id, request, record, index, deduplicate_by)
                stable = digest is not None
                if slots is not None:
                    if (digest is None or len(deduplicate_by) != 1
                            or record.data[deduplicate_by[0]] != slots[index - 1]):
                        raise ProjectionConflictError("投影记录身份与来源不一致")
                    proof[record_id] = (record.record_type, record.source_url, digest)
                row = (record_id, run_id, request.fingerprint, record.source_url, record.record_type,
                       data_json if data_json is not None else json_text(record.data), json_text(record.evidence), utcnow())
                chars = sum(map(len, row))
                row_limit = (_RECORD_CHARS_PER_ROW if configured is None
                             else max(1, _RECORD_BATCH_BYTES // (4 * max(batch_width, 1))))
                # A change of policy writes the boundary row directly. Alternating
                # keys never create a buffer of one or reorder conflicting rows.
                if (batch and stable == mode and isinstance(record.source_url, str)
                        and isinstance(record.record_type, str) and chars <= row_limit):
                    pending.append(row)
                    pending_chars += chars
                    if len(pending) >= batch_width or pending_chars >= _RECORD_BATCH_BYTES:
                        flush_pending(True)
                    continue
                if pending:
                    flush_pending(bool(configured is not None and batch and len(pending) > 1))
                mode = stable
                count = self.conn.execute(_RECORD_SINGLE[stable], row).rowcount
                inserted += count
                if accepted is not None and count:
                    accepted.append(record_id)
                    if len(accepted) >= 256:
                        _flush_working_inserts(self.conn, run_id, accepted)
            if pending:
                flush_pending(bool(configured is not None and batch and len(pending) > 1))
            _flush_working_inserts(self.conn, run_id, accepted)
            ids = list(proof)
            if slots is not None:
                if len(ids) != len(slots):
                    raise ProjectionConflictError("投影记录身份缺失或重复")
                if inserted != len(ids):
                    fp = request.fingerprint if projection == "source" else None
                    _verify_ignored_projection(self.conn, run_id, fp, ids, proof)
        # Only cursor.rowcount measures primary records. total_changes also
        # includes FTS trigger writes and would inflate the receipt.
        return inserted, ids

    def _observation_context(self, run_id: str) -> tuple[str, str]:
        identity = self.conn.execute("SELECT task_key FROM run_identities WHERE run_id=?", (run_id,)).fetchone()
        task_key = identity["task_key"] if identity is not None else None
        if not task_key:
            row = self.conn.execute("SELECT project_name FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if row is None:
                raise KeyError(f"运行不存在: {run_id}")
            task_key = "legacy:" + str(row["project_name"])
        scope = (self.checkpoint(run_id, "setup", "setup") or {}).get("payload", {}).get("comparison_scope", "")
        return str(task_key), str(scope)

    def _historical_business_aliases(
        self, task_key: str, scope: str, fields: tuple[str, ...],
    ) -> dict[tuple[str, str], set[str]]:
        # Only uncommon structured/very wide keys need a scan. Scalar keys use indexed lookups.
        # Cache only mismatched aliases, not whole record payloads. No durable history is rewritten.
        if not hasattr(self, "_business_alias_cache"):
            self._business_alias_cache: dict[tuple[str, str, tuple[str, ...]], dict[tuple[str, str], set[str]]] = {}
        key = (task_key, scope, fields)
        if key not in self._business_alias_cache:
            sql = ("SELECT record_type, identity, data_json FROM entity_observations "
                   "WHERE task_key=? AND comparison_scope=? GROUP BY record_type, identity")
            sources = [self.conn.execute(sql, (task_key, scope))]
            if task_key.startswith("legacy:") and not scope:
                sources.append(self.conn.execute(
                    "SELECT v.record_type, v.identity, v.data_json FROM record_versions v "
                    "JOIN runs r ON r.run_id=v.run_id WHERE r.project_name=? GROUP BY v.record_type, v.identity",
                    (task_key.removeprefix("legacy:"),),
                ))
            aliases: dict[tuple[str, str], set[str]] = {}
            for source in sources:
                for row in source:
                    data = json.loads(row["data_json"])
                    if not isinstance(data, dict) or any(data.get(field) in (None, "", []) for field in fields):
                        continue
                    current = stored_record_identity(data, identity_fields=fields)
                    if current != row["identity"] and row["identity"] == legacy_key_digest(data, fields):
                        aliases.setdefault((row["record_type"], current), set()).add(row["identity"])
            self._business_alias_cache[key] = aliases
        return self._business_alias_cache[key]

    def _preload_versions(
        self,
        run_id: str,
        records: list[ExtractedRecord],
        identity_fields: tuple[str, ...] = (),
        *, prior_keys: dict[tuple[str, str, str], tuple[str, str]] | None = None,
        prior_runs: dict[tuple[str, str, str], str] | None = None,
    ) -> dict[tuple[str, str, str], str | None]:
        """Batch-load previous record_versions to eliminate N+1 queries.

        Returns a mapping of (source_url, record_type, identity) -> data_json | None.
        Uses a temporary table + LEFT JOIN so all lookups happen in a single SQL round-trip.
        """
        self._require_run_id(run_id)
        if not records:
            return {}
        task_key, scope = self._observation_context(run_id)
        keys: list[tuple[str, str, str]] = []
        aliases: dict[tuple[str, str, str], set[str]] = {}
        for record in records:
            identity = stored_record_identity(record.data, record.source_url, identity_fields=identity_fields)
            row_key = (record.source_url, record.record_type, identity)
            keys.append(row_key)
            if identity_fields and row_key not in aliases:
                forms = legacy_identity_lookups(record.data, identity_fields)
                if forms is None:
                    forms = self._historical_business_aliases(task_key, scope, identity_fields).get(
                        (record.record_type, identity), set())
                aliases[row_key] = forms | {identity}
            elif not identity_fields and (old_keys := inferred_legacy_keys(record.data)):
                aliases[row_key] = old_keys | {identity}
        seen: set[tuple[str, str, str]] = set()
        unique_keys: list[tuple[str, str, str]] = []
        for k in keys:
            if k not in seen:
                seen.add(k)
                unique_keys.append(k)
        result: dict[tuple[str, str, str], str | None] = {k: None for k in keys}
        if not unique_keys:
            return result
        # Batch query via temporary table + LEFT JOIN (single round-trip)
        self.conn.execute("CREATE TEMP TABLE IF NOT EXISTS _rv_lookup("
                          "source_url TEXT, record_type TEXT, identity TEXT, lookup_identity TEXT, tombstone_key TEXT)")
        self.conn.execute("DELETE FROM _rv_lookup")
        self.conn.executemany(
            "INSERT INTO _rv_lookup VALUES(?,?,?,?,?)",
            [(*key, lookup, entity_checkpoint_key(key[1], lookup)) for key in unique_keys
             for lookup in aliases.get(key, {key[2]})],
        )
        rows = self.conn.execute(
            """
            SELECT l.source_url, l.record_type, l.identity, r.data_json, u.rowid AS cycle,
                   r.run_id, l.lookup_identity
            FROM _rv_lookup l
            JOIN entity_observations r
                ON (r.source_url = l.source_url OR ?)
               AND r.record_type = l.record_type AND r.identity = l.lookup_identity
               AND r.run_id <> ? AND r.task_key = ? AND r.comparison_scope = ?
            JOIN runs u ON u.run_id=r.run_id
            UNION ALL
            SELECT l.source_url, l.record_type, l.identity, 'null', u.rowid AS cycle,
                   c.run_id, l.lookup_identity
            FROM _rv_lookup l JOIN stage_checkpoints c
              ON c.stage='record_deletion' AND c.idempotency_key=l.tombstone_key
            JOIN runs u ON u.run_id=c.run_id
            JOIN run_identities i ON i.run_id=c.run_id
            WHERE c.run_id<>? AND i.task_key=? AND ?
              AND json_extract(c.payload_json, '$.comparison_scope')=?
            ORDER BY cycle DESC
            """,
            (bool(identity_fields), run_id, task_key, scope, run_id, task_key, bool(identity_fields), scope),
        ).fetchall()
        # Legacy versions are a fallback only for legacy tasks without scoped observations.
        if task_key.startswith("legacy:") and not scope:
            legacy = self.conn.execute(
                "SELECT l.source_url, l.record_type, l.identity, v.data_json, v.run_id, l.lookup_identity "
                "FROM _rv_lookup l JOIN record_versions v ON v.source_url=l.source_url "
                "AND v.record_type=l.record_type AND v.identity=l.lookup_identity "
                "JOIN runs u ON u.run_id=v.run_id WHERE v.run_id<>? AND u.project_name=? "
                "ORDER BY v.last_seen_at DESC, v.id DESC",
                (run_id, task_key.removeprefix("legacy:")),
            ).fetchall()
            rows.extend(legacy)
        self.conn.execute("DELETE FROM _rv_lookup")
        seen_results: set[tuple[str, str, str]] = set()
        for row in rows:
            key = (row["source_url"], row["record_type"], row["identity"])
            old_key = row["lookup_identity"]
            ambiguous = not identity_fields and key in aliases
            if row["data_json"] is None:
                continue
            if key in seen_results:
                # Historical versions without per-run observations are only a last-resort fallback.
                # If two legacy spellings in an actual observation cycle disagree, don't guess one.
                if (ambiguous and prior_keys is not None and "cycle" in row.keys()
                        and prior_keys[key][0] == row["run_id"] and prior_keys[key][1] != old_key):
                    data = historical_record_data(row["data_json"])
                    if (stored_record_identity(data, key[0]) == key[2]
                            and not same_record_data(json.loads(result[key] or "{}"), data)):
                        raise ValueError("Ambiguous historical inferred identity: conflicting records in one run")
                continue
            if ambiguous:
                # Null tombstones are handled by the explicit-key branch, never as inferred records.
                data = historical_record_data(row["data_json"])
                if stored_record_identity(data, key[0]) != key[2]:
                    if old_key == key[2] or old_key not in inferred_legacy_keys(data):
                        raise ValueError("Cannot verify historical identity: key disagrees with stored record")
                    continue  # A different JSON type genuinely shared this old string.
            seen_results.add(key)
            result[key] = row["data_json"]
            if prior_runs is not None:
                prior_runs[key] = row["run_id"]
            if ambiguous and prior_keys is not None:
                prior_keys[key] = (row["run_id"], old_key)
        return result

    def _is_first_record_cycle(self, run_id: str) -> bool:
        """Identify the first observation cycle within the stable task and scope.

        Legacy callers retain project-name isolation; explicit IDs survive renaming.
        """
        task_key, scope = self._observation_context(run_id)
        row = self.conn.execute(
            "SELECT 1 FROM entity_observations WHERE run_id<>? AND task_key=? AND comparison_scope=? LIMIT 1",
            (run_id, task_key, scope),
        ).fetchone()
        if row is not None:
            return False
        if task_key.startswith("legacy:") and not scope:
            row = self.conn.execute(
                "SELECT 1 FROM records r JOIN runs u ON u.run_id=r.run_id "
                "WHERE r.run_id<>? AND u.project_name=? LIMIT 1",
                (run_id, task_key.removeprefix("legacy:")),
            ).fetchone()
        return row is None

    def track_semantic_changes(
        self,
        run_id: str,
        records: list[ExtractedRecord],
        *, identity_fields: tuple[str, ...] = (), ignored_fields: set[str] | None = None,
        notification: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Persist semantic record versions and annotate meaningful field-level changes."""

        self._require_run_id(run_id)
        changes: list[dict[str, Any]] = []
        now = utcnow()
        with self._lock, self.conn:
            prior_keys: dict[tuple[str, str, str], tuple[str, str]] = {}
            task_key, scope = self._observation_context(run_id)
            history = None
            if identity_fields and scope and task_key.startswith("id:"):
                setup = self.checkpoint(run_id, "setup", "setup") or {}
                if setup.get("status") == "succeeded" and observation_scope(
                    task_key, setup["payload"], identity_fields,
                ) == scope:
                    history = FieldHistory(self.conn, task_key, scope, identity_fields, run_id, self.path.parent)
            prior_runs: dict[tuple[str, str, str], str] = {}
            version_cache = self._preload_versions(
                run_id, records, identity_fields, prior_keys=prior_keys, prior_runs=prior_runs if history else None,
            )
            # 首轮同步：本次是该任务的第一个产出记录的周期 ⇒ 初始记录的 added 属"基线"，
            # 不是"发生了变化"。只标事实，不在数据层判断"要不要提示用户"。
            first_cycle = self._is_first_record_cycle(run_id)
            # The current-run constraint is independent of scope (setup can change).
            # Only narrow an explicit key by source after proving the run has no
            # other source. Two range seeks avoid scanning the equal-source rows.
            single_source: str | None = None
            if identity_fields and records and self.conn.in_transaction:
                source = records[0].source_url
                if type(source) is str and self.conn.execute(
                    "SELECT 1 FROM entity_observations WHERE run_id=?1 AND source_url<?2 "
                    "UNION ALL SELECT 1 FROM entity_observations WHERE run_id=?1 AND source_url>?2 "
                    "UNION ALL SELECT 1 FROM entity_observations WHERE run_id=?1 AND source_url IS NULL LIMIT 1",
                    (run_id, source),
                ).fetchone() is None:
                    single_source = source
            for record in records:
                identity = stored_record_identity(record.data, record.source_url, identity_fields=identity_fields)
                digest = semantic_hash(record.data, ignored_fields=ignored_fields)
                cache_key = (record.source_url, record.record_type, identity)
                before_json = version_cache.get(cache_key)
                before = json.loads(before_json) if before_json else None
                old_keys = inferred_legacy_keys(record.data) if not identity_fields else set()
                if old_keys:
                    observed = None
                    keys = {identity, *old_keys}
                    marks = ",".join("?" for _ in keys)
                    candidates = self.conn.execute(
                        f"SELECT identity,data_json FROM entity_observations WHERE run_id=? AND source_url=? AND record_type=? "
                        f"AND identity IN ({marks})", (run_id, record.source_url, record.record_type, *keys),
                    )
                    for prior in candidates:
                        prior_data = historical_record_data(prior["data_json"])
                        if stored_record_identity(prior_data, record.source_url) == identity:
                            if not same_record_data(prior_data, record.data, ignored_fields=ignored_fields):
                                raise ValueError("同轮业务身份存在冲突值；请复核，不能静默覆盖")
                            observed = prior
                        elif prior["identity"] not in inferred_legacy_keys(prior_data):
                            raise ValueError("Cannot verify historical identity: key disagrees with stored record")
                elif identity_fields and (
                    single_source is None or type(record.source_url) is not str or record.source_url != single_source
                ):
                    # Once another source arrives, later rows must see it too.
                    single_source = None
                    observed = self.conn.execute(
                        "SELECT data_json FROM entity_observations WHERE run_id=? AND record_type=? "
                        "AND identity=? AND (source_url=? OR ?) LIMIT 1",
                        (run_id, record.record_type, identity, record.source_url, True),
                    ).fetchone()
                else:
                    # Full UNIQUE(run_id, source_url, record_type, identity) point lookup.
                    observed = self.conn.execute(
                        "SELECT data_json FROM entity_observations WHERE run_id=? AND record_type=? "
                        "AND identity=? AND source_url=? LIMIT 1",
                        (run_id, record.record_type, identity, record.source_url),
                    ).fetchone()
                if observed is not None:
                    if not same_record_data(json.loads(observed["data_json"]), record.data, ignored_fields=ignored_fields):
                        raise ValueError("同轮业务身份存在冲突值；请复核，不能静默覆盖")
                    before = record.data
                change = compare_record_data(before, record.data, identity=public_record_identity(identity),
                                             ignored_fields=ignored_fields)
                earlier = None
                previous_run = prior_runs.get(cache_key)
                if (history is not None and before is not None and observed is None
                        and (notification or change.removed_fields or change.added_fields)
                        and stable_pair(before, record.data, identity_fields)):
                    # Explicit keys normally follow records across URLs. Only a same-source
                    # pair can use the narrower partial-field contract.
                    if previous_run and record.source_url.strip() and self.conn.execute(
                        "SELECT 1 FROM entity_observations WHERE run_id=? AND source_url=? AND record_type=? "
                        "AND identity=? AND task_key=? AND comparison_scope=?",
                        (previous_run, *cache_key, task_key, scope),
                    ).fetchone():
                        earlier = history.earlier(previous_run, *cache_key, before, change.added_fields)
                        change = classify_observed_fields(change, earlier_values=earlier)
                if first_cycle and change.change_type == "added":
                    change = replace(change, baseline=True)
                change_data = change.to_dict()
                record.evidence["_semantic_change"] = {
                    key: value
                    for key, value in change_data.items()
                    if key not in {"before", "after"}
                }
                # The semantic digest above normalizes and ignores fields. Only
                # reuse the unmodified JSON within this row's semantic writes.
                data_json = json_text(record.data)
                if change.change_type != "unchanged":
                    changes.append(change_data)
                    after_json = data_json if change.after is record.data else (
                        json_text(change.after) if change.after is not None else None
                    )
                    self.conn.execute(
                        """
                        INSERT INTO semantic_changes(
                            run_id, source_url, record_type, identity, change_type,
                            similarity, added_json, removed_json, modified_json,
                            before_json, after_json, baseline, created_at
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            run_id,
                            record.source_url,
                            record.record_type,
                            change.identity,
                            change.change_type,
                            change.similarity,
                            json_text(change.added_fields),
                            json_text(change.removed_fields),
                            json_text(change.modified_fields),
                            json_text(change.before) if change.before is not None else None,
                            after_json,
                            1 if change.baseline else 0,
                            now,
                        ),
                    )
                notice_change, suppression = change, ""
                if notification and observed is None:
                    notice_change, suppression = evaluate_policy(
                        self.conn, run_id, record, task_key=task_key, scope=scope, identity=identity,
                        before=before, notification=notification, ignored_fields=ignored_fields,
                        cross_page=bool(identity_fields), now=now, baseline=change.baseline,
                        prior_key=prior_keys.get(cache_key), earlier_values=earlier,
                        history=history, previous_run=previous_run,
                    )
                if (notification and observed is None and not change.baseline
                        and (not suppression or change.change_type in {"added", "modified"})):
                    event_id = _record_event_id(
                        self.conn, [run_id, task_key, scope, record.record_type, identity, digest],
                        source_url=None if identity_fields else record.source_url, target_id=notification["target_id"],
                        old_keys=old_keys,
                    )
                    event = {
                        "envelope_version": 1, "source_kind": "record_fields", "event_id": event_id,
                        "rule_id": notification["rule_id"], "rule_name": notification.get("name", "记录变化"),
                        "task_key": task_key, "run_id": run_id, "comparison_scope": scope,
                        "config_sha256": notification["config_sha256"], "url": record.source_url,
                        "detected_at": now, "previous_hash": semantic_hash(notice_change.before) if notice_change.before is not None else None,
                        "current_hash": digest, "previous_content": json_text(notice_change.before) if notice_change.before is not None else None,
                        "current_content": data_json, "diff_summary": notice_change.change_type,
                        "notification_eligible": not suppression, "suppression_reason": suppression,
                        "details": notice_change.to_dict(), "observed_change_type": change.change_type,
                    }
                    if notification.get("policy", {}).get("semantic_fields"):
                        event["details"]["business_events"] = policy_events(
                            notice_change, record, notification["policy"]["semantic_fields"], now, earlier,
                        )
                    enqueue_event(self.conn, notification["rule_id"], event,
                                  targets=[notification["target_id"]], desktop=False)
                self.conn.execute(
                    "INSERT OR IGNORE INTO entity_observations "
                    "(run_id,task_key,comparison_scope,source_url,record_type,identity,data_json,observed_at) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (run_id, task_key, scope, record.source_url, record.record_type, identity, data_json, now),
                )
                self.conn.execute(
                    """
                    INSERT INTO record_versions(
                        run_id, source_url, record_type, identity, semantic_sha256,
                        data_json, first_seen_at, last_seen_at, seen_count
                    ) VALUES(?,?,?,?,?,?,?,?,1)
                    ON CONFLICT(source_url, record_type, identity, semantic_sha256)
                    DO UPDATE SET last_seen_at=excluded.last_seen_at,
                                  seen_count=record_versions.seen_count+1
                    """,
                    (
                        run_id,
                        record.source_url,
                        record.record_type,
                        identity,
                        digest,
                        data_json,
                        now,
                        now,
                    ),
                )
        return changes

    def preserve_reprocess_candidate(
        self, run_id: str, result: FetchResult, records: list[ExtractedRecord],
        *, fields: dict[str, Any] | None = None, quality_threshold: float = 0.8,
        unique_by: list[str] | None = None, force: bool = False,
        review_policy: str = "contract", review_low_confidence: bool = True,
    ) -> bool:
        """Keep reviewed source records; expose new extraction without positional remapping."""
        with self._lock, self.conn:
            edited = self.conn.execute(
                "SELECT 1 FROM records r JOIN record_edits e ON e.record_id=r.record_id "
                "WHERE r.run_id=? AND r.request_fingerprint=? LIMIT 1",
                (run_id, result.request.fingerprint),
            ).fetchone()
            if edited is None and not force:
                return False
            if fields:
                from ..quality.quality import assess_records

                assess_records(
                    records, fields, quality_threshold, unique_by,
                    review_policy=review_policy, review_low_confidence=review_low_confidence,
                )
            else:
                for record in records:
                    record.evidence.setdefault("_quality", {}).update(review_required=True, assessment="unassessed")
            rows = self.conn.execute(
                "SELECT record_id,evidence_json FROM records WHERE run_id=? AND request_fingerprint=?",
                (run_id, result.request.fingerprint),
            ).fetchall()
            previous = self.checkpoint(run_id, "reprocess_candidate", result.request.fingerprint)
            previous_payload = previous["payload"] if previous else {}
            if previous_payload.get("candidate_id"):
                self.save_checkpoint(run_id, "reprocess_review_history", previous_payload["candidate_id"], previous_payload)
            self.save_checkpoint(run_id, "reprocess_candidate", result.request.fingerprint, {
                "candidate_id": uuid.uuid4().hex,
                "content_sha256": result.content_hash,
                "preserved_record_ids": [row["record_id"] for row in rows],
                "previous_review_required": {
                    row["record_id"]: previous_payload.get("previous_review_required", {}).get(
                        row["record_id"], json.loads(row["evidence_json"]).get("_quality", {}).get("review_required", False),
                    ) if row["record_id"] not in previous_payload.get("decisions", {}) else
                    json.loads(row["evidence_json"]).get("_quality", {}).get("review_required", False)
                    for row in rows
                },
                "records": [{"source_url": r.source_url, "record_type": r.record_type,
                             "data": r.data, "evidence": r.evidence} for r in records],
                "status": "manual_review_required", "mapping": "unconfirmed",
            })
            for row in rows:
                evidence = json.loads(row["evidence_json"])
                evidence.setdefault("_quality", {})["review_required"] = True
                evidence.setdefault("_review", {})["reprocess_candidate"] = result.request.fingerprint
                self.conn.execute("UPDATE records SET evidence_json=? WHERE record_id=?",
                                  (json_text(evidence), row["record_id"]))
            return True

    def reset_record_stage(self, run_id: str, *, request_fingerprints: tuple[str, ...] | None = None) -> dict[str, int]:
        """Clear derived record outputs while preserving responses and raw archives.

        With ``request_fingerprints`` only those source fingerprints are cleared, so a
        dependency-scoped recompute can leave untouched records in place. The
        whole-run default is unchanged and also clears shared quality/semantic rows.
        """

        self._require_run_id(run_id)
        with self._lock, self.conn:
            if request_fingerprints is not None:
                fingerprints = tuple(dict.fromkeys(str(item) for item in request_fingerprints))
                if not fingerprints:
                    return {"records": 0, "preserved_records": 0, "quality_stats": 0, "scoped": 1}
                marks = ",".join("?" for _ in fingerprints)
                edited = ("SELECT r.request_fingerprint FROM records r JOIN record_edits e "
                          "ON e.record_id=r.record_id WHERE r.run_id=?")
                present = self.conn.execute(
                    f"SELECT COUNT(*) AS n FROM records WHERE run_id=? AND request_fingerprint IN ({marks})",
                    (run_id, *fingerprints)).fetchone()["n"]
                deleted = self.conn.execute(
                    f"DELETE FROM records WHERE run_id=? AND request_fingerprint IN ({marks}) "
                    f"AND request_fingerprint NOT IN ({edited})",
                    (run_id, *fingerprints, run_id)).rowcount
                self.conn.execute(
                    f"DELETE FROM stage_checkpoints WHERE run_id=? AND stage='record_observation' "
                    f"AND idempotency_key IN ({marks})", (run_id, *fingerprints))
                # Plugin-batch projections carry the source fingerprint in their
                # receipt. Remove only the affected group's receipt so a scoped
                # replay can accept its new slot set without touching other groups.
                self.conn.execute(
                    f"DELETE FROM stage_checkpoints WHERE run_id=? AND stage='projected_records' "
                    f"AND json_extract(payload_json,'$.request_fingerprint') IN ({marks})",
                    (run_id, *fingerprints))
                self.conn.execute(
                    f"DELETE FROM stage_checkpoints WHERE run_id=? AND stage='reprocess_candidate' "
                    f"AND idempotency_key IN ({marks})", (run_id, *fingerprints))
                return {"records": int(deleted), "preserved_records": int(present - deleted),
                        "quality_stats": 0, "scoped": 1}
            record_count = self.conn.execute(
                "SELECT COUNT(*) AS n FROM records WHERE run_id=?", (run_id,)
            ).fetchone()["n"]
            quality_count = self.conn.execute(
                "SELECT COUNT(*) AS n FROM quality_stats WHERE run_id=?", (run_id,)
            ).fetchone()["n"]
            # A selector/schema change may reorder or split records. Preserve the entire
            # reviewed source rather than applying edits to a guessed positional match.
            deleted = self.conn.execute(
                "DELETE FROM records WHERE run_id=? AND request_fingerprint NOT IN "
                "(SELECT r.request_fingerprint FROM records r JOIN record_edits e "
                "ON e.record_id=r.record_id WHERE r.run_id=?)", (run_id, run_id),
            ).rowcount
            self.conn.execute("DELETE FROM quality_stats WHERE run_id=?", (run_id,))
            self.conn.execute("DELETE FROM semantic_changes WHERE run_id=?", (run_id,))
            self.conn.execute(
                "DELETE FROM stage_checkpoints WHERE run_id=? AND stage='record_observation'", (run_id,),
            )
            self.conn.execute("DELETE FROM entity_observations WHERE run_id=?", (run_id,))
            self.conn.execute("DELETE FROM record_versions WHERE run_id=?", (run_id,))
        return {"records": int(deleted), "preserved_records": int(record_count - deleted),
                "quality_stats": int(quality_count)}

    # ---- B4-1：记录全文检索（FTS5）----

    def search_records(
        self, text: str, *, run_id: str | None = None,
        limit: int = 50, offset: int = 0,
    ) -> dict[str, Any]:
        """对已采集记录做全文检索（BM25 排序 + snippet 高亮）。

        本方法只做两件宿主侧的事：**校验 run_id**（复用 ``_require_run_id`` 的
        安全字符白名单）与**加锁**。检索语义（查询、排序、分页、短语引用、输入
        校验）全部在 ``state/record_fts.py`` 的同名函数里 —— GUI 后台 worker 也调
        那一份，避免 CLI 与 GUI 各写一套 SQL 后悄悄漂移。

        Args:
            text: 检索词（至少 ``record_fts.FTS_MIN_QUERY_CHARS`` 个字符）。
            run_id: 只检索某次运行；None 表示全部运行。
            limit: 单页条数上限。
            offset: 分页偏移。

        Returns:
            ``{"query", "run_id", "total", "limit", "offset", "results",
            "engine"}``。

        Raises:
            RuntimeError: 当前 SQLite 不支持 FTS5，或未启用全文检索。
            SearchQueryError: 检索词为空或过短，或 limit / offset 越界。
        """
        self._require_run_id(run_id)
        with self._lock:
            return fts_search(
                self.conn, text, run_id=run_id, limit=limit, offset=offset,
            )
