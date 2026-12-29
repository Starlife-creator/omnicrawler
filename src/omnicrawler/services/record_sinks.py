from __future__ import annotations

import hashlib
import inspect
import json
import re
import threading
import urllib.parse
from collections.abc import Iterator
from contextlib import nullcontext
from dataclasses import dataclass, field
from itertools import islice
from typing import Any, Protocol, runtime_checkable

from ..core.config import AppConfig
from ..core.models import CrawlRequest, ExtractedRecord, ProjectedRecordRequest, StreamRecordRequest
from ..core.record_storage_identity import storage_identity_payload, stream_record_key
from ..core.utils import utcnow
from ..security.egress import EgressBroker

# B-P2-9：PG 与 OpenSearch 写入分批大小（单批 SQL/请求规模上限，避免超大批次长事务）。
_PG_BATCH_SIZE = 500
_OPENSEARCH_BULK_SIZE = 500


def _opensearch_helpers() -> Any:
    """解析 ``opensearchpy.helpers``；未安装返回 None（调用方回退逐条 index）。

    单列为模块级函数是为了让「无 helpers」这条回退路径可被用例确定性覆盖——
    直接把 import 写在写入路径里时，装了 opensearchpy 的环境永远走不到回退分支。
    """
    try:
        from opensearchpy import helpers  # type: ignore[import-untyped]
    except ImportError:
        return None
    return helpers


def _sink_record_plan(
    run_id: str, request: CrawlRequest, records: list[ExtractedRecord], *,
    deduplicate_by: tuple[str, ...] = (), row_offset: int = 0,
) -> Iterator[tuple[str, bool]]:
    count = len(records)
    if isinstance(request, ProjectedRecordRequest):
        if row_offset:
            raise ValueError("已验证投影身份必须一次完整提交，row_offset 必须为 0")
        # A verified projection may span several batches for the same request.
        # Only host-assigned keys, never record data from an ordinary producer,
        # can opt into this namespace.
        if len(request.record_keys) != count:
            raise ValueError("Projected record identities do not match the batch")
        yield from (
            (hashlib.sha256(f"{run_id}:projected:{key}".encode()).hexdigest(), True)
            for key in request.record_keys
        )
        return
    if type(row_offset) is not int or row_offset < 0:
        raise ValueError("row_offset 必须为非负整数")
    for local_index, record in enumerate(records, 1):
        index = row_offset + local_index
        if deduplicate_by:
            record_id, digest, _ = storage_identity_payload(
                run_id, request, record, index, deduplicate_by,
            )
            if digest is not None:
                # Use the same stable business identity as the local store.
                # Non-stable rows keep each backend's own positional encoding.
                yield record_id, True
                continue
        if isinstance(request, StreamRecordRequest):
            key = stream_record_key(run_id, request, record.record_type, index)
        else:
            key = f"{run_id}:{request.fingerprint}:{index}"
        yield hashlib.sha256(key.encode()).hexdigest(), False


def _sink_record_ids(
    run_id: str, request: CrawlRequest, records: list[ExtractedRecord], *,
    deduplicate_by: tuple[str, ...] = (), row_offset: int = 0,
) -> Iterator[str]:
    return (
        record_id for record_id, _first_wins in _sink_record_plan(
            run_id, request, records, deduplicate_by=deduplicate_by, row_offset=row_offset,
        )
    )


def _sink_write_options(sink: RecordSink, deduplicate_by: tuple[str, ...], row_offset: int) -> dict[str, Any]:
    """Legacy sinks keep their three-argument contract; capable sinks get chunk context."""
    if not deduplicate_by and not row_offset:
        return {}
    try:
        parameters = inspect.signature(sink.write).parameters.values()
    except (TypeError, ValueError):
        return {}
    accepts_kwargs = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters)
    names = {p.name for p in parameters}
    options: dict[str, Any] = {}
    if deduplicate_by and (accepts_kwargs or "deduplicate_by" in names):
        options["deduplicate_by"] = deduplicate_by
    if row_offset and (accepts_kwargs or "row_offset" in names):
        options["row_offset"] = row_offset
    return options


@runtime_checkable
class RecordSink(Protocol):
    def write(
        self, run_id: str, request: CrawlRequest, records: list[ExtractedRecord], *,
        deduplicate_by: tuple[str, ...] = (), row_offset: int = 0,
    ) -> int: ...
    def close(self) -> None: ...


class PostgreSQLRecordSink:
    """Optional PostgreSQL JSONB mirror; SQLite remains the local recovery source."""

    def __init__(
        self,
        dsn: str,
        table: str = "omnicrawler_records",
        *,
        connection: Any = None,
        egress: EgressBroker | None = None,
    ) -> None:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", table):
            raise ValueError(f"Unsafe PostgreSQL table name: {table}")
        if connection is None:
            if not dsn.strip():
                raise ValueError("PostgreSQL DSN is required")
            try:
                import psycopg
                from psycopg.conninfo import conninfo_to_dict
            except ImportError as exc:
                raise RuntimeError(
                    "PostgreSQL storage requires: pip install omnicrawler-platform[postgresql]"
                ) from exc
            info = conninfo_to_dict(dsn)
            host = str(info.get("host") or "localhost")
            port = int(info.get("port") or 5432)
            endpoint = f"https://{host}:{port}/"
            boundary = egress.sdk_request(endpoint, transport="psycopg") if egress else nullcontext()
            with boundary:
                connection = psycopg.connect(dsn)
        else:
            endpoint = ""
        self.connection = connection
        self.table = table
        self.egress = egress
        self.endpoint = endpoint
        with self._sdk_request():
            with self.connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {table} (
                        record_id TEXT PRIMARY KEY,
                        run_id TEXT NOT NULL,
                        request_fingerprint TEXT NOT NULL,
                        source_url TEXT NOT NULL,
                        record_type TEXT NOT NULL,
                        data JSONB NOT NULL,
                        evidence JSONB NOT NULL,
                        created_at TIMESTAMPTZ NOT NULL
                    )
                    """
                )
            self.connection.commit()

    def _sdk_request(self):
        return (
            self.egress.sdk_request(self.endpoint, transport="psycopg")
            if self.egress is not None and self.endpoint
            else nullcontext()
        )

    def write(
        self, run_id: str, request: CrawlRequest, records: list[ExtractedRecord], *,
        deduplicate_by: tuple[str, ...] = (), row_offset: int = 0,
    ) -> int:
        if not records:
            return 0
        plan = _sink_record_plan(
            run_id, request, records, deduplicate_by=deduplicate_by, row_offset=row_offset,
        )
        now = utcnow()
        with self._sdk_request():
            with self.connection.cursor() as cursor:
                # B-P2-9：executemany 按批切片；每批参数只在 executemany 前构造，
                # 不再预先为全部记录保留第二份绑定元组。最终统一提交一次。
                for start in range(0, len(records), _PG_BATCH_SIZE):
                    record_chunk = records[start:min(start + _PG_BATCH_SIZE, len(records))]
                    chunk_plan = list(islice(plan, len(record_chunk)))
                    # Business-key identities are INSERT OR IGNORE locally:
                    # the first accepted version wins. Positional identities
                    # replace the previous row for that position. Mirrors must
                    # follow the same policy or SQLite and external stores diverge.
                    groups = (True, False)
                    for first_wins in groups:
                        selected = [
                            (record_id, record)
                            for (record_id, first), record in zip(chunk_plan, record_chunk, strict=True)
                            if first is first_wins
                        ]
                        if not selected:
                            continue
                        values = [
                            (
                                record_id, run_id, request.fingerprint, record.source_url, record.record_type,
                                json.dumps(record.data, ensure_ascii=False, default=str),
                                json.dumps(record.evidence, ensure_ascii=False, default=str), now,
                            )
                            for record_id, record in selected
                        ]
                        conflict = ("ON CONFLICT(record_id) DO NOTHING" if first_wins else
                                    "ON CONFLICT(record_id) DO UPDATE SET "
                                    "data=excluded.data, evidence=excluded.evidence")
                        cursor.executemany(
                            f"""
                            INSERT INTO {self.table}(
                                record_id, run_id, request_fingerprint, source_url, record_type,
                                data, evidence, created_at
                            ) VALUES(%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s)
                            {conflict}
                            """,
                            values,
                        )
            self.connection.commit()
        return len(records)

    def close(self) -> None:
        self.connection.close()


class OpenSearchRecordSink:
    def __init__(
        self,
        hosts: str | list[str],
        index: str = "omnicrawler-records",
        *,
        client: Any = None,
        client_options: dict[str, Any] | None = None,
        egress: EgressBroker | None = None,
    ) -> None:
        if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,254}", index):
            raise ValueError(f"Unsafe OpenSearch index name: {index}")
        if client is None:
            try:
                from opensearchpy import OpenSearch
            except ImportError as exc:
                raise RuntimeError(
                    "OpenSearch storage requires: pip install omnicrawler-platform[search]"
                ) from exc
            normalized = [hosts] if isinstance(hosts, str) else hosts
            if not normalized:
                raise ValueError("OpenSearch hosts are required")
            client = OpenSearch(hosts=normalized, **(client_options or {}))
        self.client = client
        self.index = index
        self.egress = egress
        raw_hosts = [hosts] if isinstance(hosts, str) else hosts
        self.endpoints = [self._endpoint(item) for item in raw_hosts] if raw_hosts else []
        if self.egress is not None:
            for endpoint in self.endpoints:
                self.egress.authorize(endpoint, purpose="storage", count_request=False)

    @staticmethod
    def _endpoint(value: Any) -> str:
        if isinstance(value, dict):
            scheme = "https" if value.get("use_ssl", True) else "http"
            return f"{scheme}://{value.get('host', '')}:{int(value.get('port', 443 if scheme == 'https' else 80))}/"
        text = str(value).strip()
        return text if urllib.parse.urlsplit(text).scheme else f"https://{text}"

    def _sdk_request(self):
        if self.egress is None or not self.endpoints:
            return nullcontext()
        return self.egress.sdk_request(self.endpoints[0], transport="opensearch-py")

    def write(
        self, run_id: str, request: CrawlRequest, records: list[ExtractedRecord], *,
        deduplicate_by: tuple[str, ...] = (), row_offset: int = 0,
    ) -> int:
        if not records:
            return 0
        plan = _sink_record_plan(
            run_id, request, records, deduplicate_by=deduplicate_by, row_offset=row_offset,
        )
        with self._sdk_request():
            # B-P2-9：可用 helpers.bulk 时按 500/批提交，避免逐条 index 产生海量往返；
            # 未安装 opensearchpy 时回退逐条 index，保持既有契约。每个 action
            # 块只在提交前构造，提交后即可释放，不再保留整批 actions。
            helpers_module = _opensearch_helpers()
            for start in range(0, len(records), _OPENSEARCH_BULK_SIZE):
                record_chunk = records[start:min(start + _OPENSEARCH_BULK_SIZE, len(records))]
                chunk_plan = list(islice(plan, len(record_chunk)))
                actions: list[dict[str, Any]] = []
                has_first_wins = False
                for (record_id, first_wins), record in zip(chunk_plan, record_chunk, strict=True):
                    action: dict[str, Any] = {
                        "_index": self.index,
                        "_id": record_id,
                        "_source": {
                            "run_id": run_id,
                            "request_fingerprint": request.fingerprint,
                            "source_url": record.source_url,
                            "record_type": record.record_type,
                            "data": record.data,
                            "evidence": record.evidence,
                            "created_at": utcnow(),
                        },
                    }
                    if first_wins:
                        action["_op_type"] = "create"
                        has_first_wins = True
                    actions.append(action)
                if helpers_module is not None:
                    if has_first_wins:
                        helpers_module.bulk(self.client, actions, index=self.index, ignore_status=(409,))
                    else:
                        helpers_module.bulk(self.client, actions, index=self.index)
                else:
                    for action in actions:
                        create = getattr(self.client, "create", None)
                        if action.get("_op_type") == "create" and callable(create):
                            try:
                                create(index=action["_index"], id=action["_id"], body=action["_source"])
                            except Exception as exc:
                                status = getattr(exc, "status_code", getattr(exc, "status", None))
                                if status != 409:
                                    raise
                        else:
                            self.client.index(
                                index=action["_index"],
                                id=action["_id"],
                                body=action["_source"],
                            )
        return len(records)

    def close(self) -> None:
        close = getattr(self.client, "close", None)
        if callable(close):
            close()


@dataclass(slots=True)
class RecordSinkManager:
    sinks: list[tuple[str, RecordSink]] = field(default_factory=list)
    # S2.5.16：默认 fail_closed——sink 崩坏使运行失败，不再静默丢弃记录
    fail_open: bool = False
    max_errors: int = 200
    errors: list[dict[str, str]] = field(default_factory=list)
    _error_counts: dict[str, int] = field(default_factory=dict, init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def _record_error(self, name: str, exc: Exception) -> None:
        error = {"sink": name, "error": f"{type(exc).__name__}: {exc}"}
        with self._lock:
            self._error_counts[name] = self._error_counts.get(name, 0) + 1
            if self.max_errors > 0:
                self.errors.append(error)
                overflow = len(self.errors) - self.max_errors
                if overflow > 0:
                    del self.errors[:overflow]

    def status(self) -> dict[str, Any]:
        """Return bounded recent failures plus complete per-sink failure counts."""
        with self._lock:
            return {
                "configured_sinks": [name for name, _sink in self.sinks],
                "fail_open": self.fail_open,
                "recent_errors": list(self.errors),
                "error_counts": dict(self._error_counts),
            }

    def write(
        self, run_id: str, request: CrawlRequest, records: list[ExtractedRecord], *,
        deduplicate_by: tuple[str, ...] = (), row_offset: int = 0,
    ) -> None:
        for name, sink in self.sinks:
            try:
                options = _sink_write_options(sink, deduplicate_by, row_offset)
                sink.write(run_id, request, records, **options)
            except Exception as exc:
                self._record_error(name, exc)
                if not self.fail_open:
                    raise

    def close(self) -> None:
        for name, sink in self.sinks:
            try:
                sink.close()
            except Exception as exc:
                self._record_error(name, exc)
                if not self.fail_open:
                    raise


def build_record_sink_manager(
    config: AppConfig,
    egress: EgressBroker | None = None,
) -> RecordSinkManager:
    settings = config.section("storage").get("records", {})
    if not isinstance(settings, dict):
        raise TypeError("storage.records must be a mapping")
    max_errors = int(settings.get("max_errors", 200))
    if max_errors < 0:
        raise ValueError("storage.records.max_errors不能为负数")
    manager = RecordSinkManager(
        # S2.5.16：默认 fail_closed——sink 崩坏使运行失败，不再静默丢记录
        fail_open=bool(settings.get("fail_open", False)), max_errors=max_errors
    )
    backends = settings.get("backends", [])
    if not isinstance(backends, list):
        raise TypeError("storage.records.backends must be a list")
    for item in backends:
        value = {"kind": item} if isinstance(item, str) else item
        if not isinstance(value, dict):
            raise TypeError("Record backend must be a name or mapping")
        kind = str(value.get("kind", "")).casefold()
        try:
            if kind in {"postgres", "postgresql"}:
                sink: RecordSink = PostgreSQLRecordSink(
                    str(value.get("dsn", "")),
                    str(value.get("table", "omnicrawler_records")),
                    egress=egress,
                )
            elif kind in {"opensearch", "search"}:
                sink = OpenSearchRecordSink(
                    value.get("hosts", []), str(value.get("index", "omnicrawler-records")),
                    client_options=value.get("client_options", {}),
                    egress=egress,
                )
            else:
                raise ValueError(f"Unsupported record storage backend: {kind}")
            manager.sinks.append((kind, sink))
        except Exception as exc:
            manager._record_error(kind or "unknown", exc)
            if not manager.fail_open:
                raise
    return manager
