"""B-P2-9：PostgreSQL 分批 executemany；OpenSearch 无 helpers 环境回退逐条 index 契约保持。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from omnicrawler.core.config import AppConfig
from omnicrawler.core.models import CrawlRequest, ExtractedRecord
from omnicrawler.pipeline.exporters import _export_delivery
from omnicrawler.services.record_sinks import (
    _PG_BATCH_SIZE,
    OpenSearchRecordSink,
    PostgreSQLRecordSink,
)
from omnicrawler.state import StateStore


class _Cursor:
    def __init__(self, connection: _FakeConnection) -> None:
        self.connection = connection

    def __enter__(self) -> _Cursor:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def execute(self, _sql: str, _params: tuple[object, ...] = ()) -> None:
        self.connection.executions.append(1)

    def executemany(self, _sql: str, values: list[tuple[object, ...]]) -> None:
        self.connection.batches.append(len(values))
        self.connection.values.extend(values)


class _FakeConnection:
    def __init__(self) -> None:
        self.executions: list[int] = []
        self.batches: list[int] = []
        self.values: list[tuple[object, ...]] = []
        self.records: Any = None
        self.committed = 0

    def cursor(self) -> _Cursor:
        return _Cursor(self)

    def commit(self) -> None:
        self.committed += 1

    def close(self) -> None:
        pass


def test_postgres_executemany_split_into_batches(tmp_path: Path) -> None:
    connection = _FakeConnection()
    sink = PostgreSQLRecordSink("", connection=connection)
    request = CrawlRequest("https://example.org/item")
    records = [
        ExtractedRecord(request.url, "item", {"title": f"A{i}"}, {"source": "test"})
        for i in range(_PG_BATCH_SIZE + 1)
    ]
    written = sink.write("run", request, records)

    assert written == len(records)
    # 两次 executemany：500 + 1，单次绑定元组不再整批驻留
    assert connection.batches == [_PG_BATCH_SIZE, 1]
    assert len(connection.values) == len(records)
    # 构造建表一次提交 + 写出整批结束后统一提交一次
    assert connection.committed == 2


class _SearchClient:
    def __init__(self) -> None:
        self.documents: list[dict[str, Any]] = []

    def index(self, **document: object) -> None:
        self.documents.append(document)

    def close(self) -> None:
        pass


def test_opensearch_fallback_indexes_per_record_without_helpers(tmp_path: Path, monkeypatch) -> None:
    from omnicrawler.services import record_sinks

    monkeypatch.setattr(record_sinks, "_opensearch_helpers", lambda: None)
    client = _SearchClient()
    sink = OpenSearchRecordSink([], client=client)
    request = CrawlRequest("https://example.org/item")
    records = [
        ExtractedRecord(request.url, "item", {"title": "A"}, {"source": "test"}),
        ExtractedRecord(request.url, "item", {"title": "B"}, {"source": "test"}),
    ]
    assert sink.write("run", request, records) == 2
    assert len(client.documents) == 2
    assert client.documents[0]["body"]["data"] == {"title": "A"}


def test_opensearch_uses_helpers_bulk_and_stops_per_record_index(monkeypatch) -> None:
    from omnicrawler.services import record_sinks

    batches: list[list[dict[str, object]]] = []

    class _Helpers:
        @staticmethod
        def bulk(_client, actions, **_kwargs) -> None:
            batches.append(list(actions))

    monkeypatch.setattr(record_sinks, "_opensearch_helpers", lambda: _Helpers)
    client = _SearchClient()
    sink = OpenSearchRecordSink([], client=client)
    request = CrawlRequest("https://example.org/item")
    records = [
        ExtractedRecord(request.url, "item", {"title": str(index)}, {"source": "test"})
        for index in range(3)
    ]
    assert sink.write("run", request, records) == 3
    assert [len(batch) for batch in batches] == [3]
    assert client.documents == []


class _CountedRecords(list):
    def __init__(self, items):
        super().__init__(items)
        self.slice_stop = 0

    def __getitem__(self, key):
        if isinstance(key, slice):
            self.slice_stop = max(self.slice_stop, int(key.stop or len(self)))
        return super().__getitem__(key)


def test_postgres_builds_bind_values_only_per_chunk() -> None:
    seen: list[int] = []
    class Cursor(_Cursor):
        def executemany(self, _sql: str, values: list[tuple[object, ...]]) -> None:
            seen.append(len(values))
            assert self.connection.records.slice_stop == sum(seen)
            super().executemany(_sql, values)
    class Connection(_FakeConnection):
        def cursor(self) -> _Cursor:
            return Cursor(self)
    request = CrawlRequest("https://example.org/item")
    records = _CountedRecords(ExtractedRecord(request.url, "item", {"title": str(i)}, {}) for i in range(_PG_BATCH_SIZE + 1))
    connection = Connection()
    connection.records = records
    sink = PostgreSQLRecordSink("", connection=connection)
    assert sink.write("run", request, records) == len(records)
    assert seen == [_PG_BATCH_SIZE, 1] and len(connection.values) == len(records)


def test_opensearch_builds_actions_only_per_chunk(monkeypatch) -> None:
    from omnicrawler.services import record_sinks
    counts: list[tuple[int, int]] = []
    class Helpers:
        @staticmethod
        def bulk(_client, actions, **_kwargs) -> None:
            counts.append((len(actions), records.slice_stop))
    monkeypatch.setattr(record_sinks, "_opensearch_helpers", lambda: Helpers)
    request = CrawlRequest("https://example.org/item")
    records = _CountedRecords(ExtractedRecord(request.url, "item", {"title": str(i)}, {}) for i in range(501))
    sink = OpenSearchRecordSink([], client=_SearchClient())
    assert sink.write("run", request, records) == 501
    assert counts == [(500, 500), (1, 501)]


@pytest.mark.parametrize("width", [1, 37, 256, "adaptive"])
def test_sqlite_pg_opensearch_jsonl_agree_on_620_records(tmp_path: Path, width, monkeypatch) -> None:
    from omnicrawler.services import record_sinks
    config = AppConfig(tmp_path / "task.yaml", tmp_path, {
        "project": {"name": "sink-consistency", "workspace": str(tmp_path)},
        "outputs": {"csv": False, "jsonl": True, "xlsx": False},
    }, tmp_path)
    request = CrawlRequest("https://example.invalid/items")
    records = [
        ExtractedRecord(request.url, "item", {"sku": i, "value": f"v{i}"}, {"line": i})
        for i in range(620)
    ]
    actions: list[dict[str, Any]] = []
    class Helpers:
        @staticmethod
        def bulk(_client, chunk, **_kwargs) -> None:
            actions.extend(chunk)
    monkeypatch.setattr(record_sinks, "_opensearch_helpers", lambda: Helpers)
    with StateStore(tmp_path / "state.sqlite3", records_fts_enabled=False, write_batch_size=width) as state:
        run = state.start_run("sink", "fixture")
        assert state.save_records(run, request, records) == len(records)
        sqlite_rows = state.rows("SELECT record_id,data_json FROM records")
        pg_conn = _FakeConnection()
        assert PostgreSQLRecordSink("", connection=pg_conn).write(run, request, records) == len(records)
        assert OpenSearchRecordSink([], client=_SearchClient()).write(run, request, records) == len(records)
        exported = _export_delivery(config, state, run)
    assert exported["records"] == len(records)
    jsonl = [json.loads(line) for line in Path(exported["files"]["jsonl"]).read_text(encoding="utf-8").splitlines()]
    def values(data):
        return sorted(json.dumps(item, ensure_ascii=False, sort_keys=True) for item in data)
    assert values(json.loads(row["data_json"]) for row in sqlite_rows) == values(json.loads(str(row[5])) for row in pg_conn.values)
    assert values(json.loads(row["data_json"]) for row in sqlite_rows) == values(action["_source"]["data"] for action in actions)
    assert values(json.loads(row["data_json"]) for row in sqlite_rows) == values(row["data"] for row in jsonl)
    from omnicrawler.core.record_storage_identity import storage_identity_payload
    expected_sqlite_ids = {
        storage_identity_payload(run, request, record, index, ())[0]
        for index, record in enumerate(records, 1)
    }
    expected_sink_ids = set(record_sinks._sink_record_ids(run, request, records))
    assert {row["record_id"] for row in sqlite_rows} == expected_sqlite_ids
    assert {row["record_id"] for row in jsonl} == expected_sqlite_ids
    assert {str(row[0]) for row in pg_conn.values} == expected_sink_ids
    assert {str(action["_id"]) for action in actions} == expected_sink_ids
    assert values(row["data"] for row in jsonl) == values(r.data for r in records)
