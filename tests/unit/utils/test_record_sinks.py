import hashlib
import json
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest, ExtractedRecord, ProjectedRecordRequest
from omnicrawler.services.record_sinks import (
    OpenSearchRecordSink,
    PostgreSQLRecordSink,
    RecordSinkManager,
    build_record_sink_manager,
)


class _Cursor:
    def __init__(self, connection):
        self.connection = connection

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def execute(self, sql):
        self.connection.statements.append(sql)

    def executemany(self, sql, values):
        self.connection.statements.append(sql)
        self.connection.values.extend(values)


class _Connection:
    def __init__(self):
        self.statements = []
        self.values = []
        self.closed = False

    def cursor(self):
        return _Cursor(self)

    def commit(self):
        return None

    def close(self):
        self.closed = True


class _SearchClient:
    def __init__(self):
        self.documents = []
        self.closed = False

    def index(self, **document):
        self.documents.append(document)

    def close(self):
        self.closed = True


def test_postgresql_and_opensearch_contracts_with_injected_clients(monkeypatch):
    from omnicrawler.services import record_sinks

    # 注入的假 client 没有 transport，走不了 helpers.bulk；本条只锁逐条 index 契约
    # （批量路径由 tests/unit/services/test_b_p2_9_sink_batches.py 覆盖）。
    monkeypatch.setattr(record_sinks, "_opensearch_helpers", lambda: None)
    request = CrawlRequest("https://example.org/item")
    records = [ExtractedRecord(request.url, "item", {"title": "A"}, {"source": "test"})]

    connection = _Connection()
    postgres = PostgreSQLRecordSink("", connection=connection)
    assert postgres.write("run", request, records) == 1
    assert len(connection.values) == 1
    assert connection.values[0][5] == '{"title": "A"}'
    postgres.close()
    assert connection.closed is True

    client = _SearchClient()
    search = OpenSearchRecordSink([], client=client)
    assert search.write("run", request, records) == 1
    assert client.documents[0]["body"]["data"] == {"title": "A"}
    search.close()
    assert client.closed is True


def test_optional_record_backend_fail_open_is_reported(tmp_path: Path):
    config_path = tmp_path / "project.yaml"
    config_path.write_text(
        "project: {name: sinks, workspace: work}\n"
        "source: {kind: static_html, seeds: [https://example.com/]}\n"
        "storage:\n"
        "  records:\n"
        "    fail_open: true\n"
        "    backends: [{kind: unknown}]\n",
        encoding="utf-8",
    )
    manager = build_record_sink_manager(load_config(config_path))
    assert manager.sinks == []
    assert manager.errors[0]["sink"] == "unknown"


def test_opensearch_sdk_calls_are_preauthorized_and_audited(monkeypatch):
    from omnicrawler.services import record_sinks

    monkeypatch.setattr(record_sinks, "_opensearch_helpers", lambda: None)
    broker = MagicMock()
    broker.sdk_request.return_value = nullcontext()
    client = _SearchClient()
    sink = OpenSearchRecordSink(
        ["https://search.example.com"], client=client, egress=broker
    )
    request = CrawlRequest("https://source.example/item")
    sink.write("run", request, [ExtractedRecord(request.url, "item", {"id": 1})])
    broker.authorize.assert_called_once_with(
        "https://search.example.com", purpose="storage", count_request=False
    )
    broker.sdk_request.assert_called_once_with(
        "https://search.example.com", transport="opensearch-py"
    )


def test_opensearch_sink_fails_closed_when_egress_denies():
    """出网授权拒绝 → sink 构造即失败，SDK 索引永不调用（fail-closed）。"""
    from omnicrawler.security.egress import EgressDisabledError

    broker = MagicMock()
    broker.authorize.side_effect = EgressDisabledError("denied for test")
    client = _SearchClient()
    with pytest.raises(EgressDisabledError):
        OpenSearchRecordSink(
            ["https://search.example.com"], client=client, egress=broker
        )
    assert client.documents == []



def test_host_projected_ids_are_stable_and_never_overwrite_same_request_batches(monkeypatch):
    from omnicrawler.services import record_sinks

    monkeypatch.setattr(record_sinks, "_opensearch_helpers", lambda: None)
    ordinary = CrawlRequest("https://example.org/doc")
    connection, client = _Connection(), _SearchClient()
    postgres = PostgreSQLRecordSink("", connection=connection)
    search = OpenSearchRecordSink([], client=client)
    for request in (
        ordinary,
        ProjectedRecordRequest(ordinary.url, _fingerprint_pin=ordinary.fingerprint, source_key="a" * 64, record_keys=("a" * 64,)),
        ProjectedRecordRequest(ordinary.url, _fingerprint_pin=ordinary.fingerprint, source_key="b" * 64, record_keys=("b" * 64,)),
        ProjectedRecordRequest(ordinary.url, _fingerprint_pin=ordinary.fingerprint, source_key="a" * 64, record_keys=("a" * 64,)),
    ):
        rows = [ExtractedRecord(ordinary.url, "pdf_page", {"pdf_record_key": "ignored-by-sinks"})]
        assert postgres.write("run", request, rows) == search.write("run", request, rows) == 1

    p_ids = [r[0] for r in connection.values]
    s_ids = [d["id"] for d in client.documents]
    assert p_ids == s_ids
    assert p_ids[0] == hashlib.sha256(f"run:{ordinary.fingerprint}:1".encode()).hexdigest()
    assert len(set(p_ids)) == 3
    assert p_ids[1] == p_ids[3]
    assert all(row[2] == ordinary.fingerprint for row in connection.values)
    assert all(doc["body"]["request_fingerprint"] == ordinary.fingerprint for doc in client.documents)

    bad = ProjectedRecordRequest(ordinary.url, source_key="c" * 64, record_keys=())
    for sink in (postgres, search):
        with pytest.raises(ValueError, match="identities"):
            sink.write("run", bad, rows)
    assert len(connection.values) == len(client.documents) == 4


def test_chunked_sink_identity_and_business_dedup_match_local(monkeypatch, tmp_path):
    from omnicrawler.core.models import ExtractedRecord
    from omnicrawler.services import record_sinks
    from omnicrawler.state import StateStore

    class _Cursor:
        def __init__(self, owner):
            self.owner = owner
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return None
        def execute(self, _sql):
            return None
        def executemany(self, _sql, values):
            self.owner.sql.append(_sql)
            for row in values:
                if "DO NOTHING" in _sql and row[0] in self.owner.rows:
                    continue
                self.owner.rows[row[0]] = (row[4], json.loads(row[5]), json.loads(row[6]))

    class _Connection:
        def __init__(self):
            self.rows = {}
            self.sql = []
        def cursor(self):
            return _Cursor(self)
        def commit(self):
            return None
        def close(self):
            return None

    class _Client:
        def __init__(self):
            self.rows = {}
        def close(self):
            return None

    class _Helpers:
        @staticmethod
        def bulk(client, actions, **_kwargs):
            for action in actions:
                if action.get("_op_type") == "create" and action["_id"] in client.rows:
                    continue
                source = action["_source"]
                client.rows[action["_id"]] = (
                    source["record_type"], source["data"], source["evidence"],
                )

    monkeypatch.setattr(record_sinks, "_opensearch_helpers", lambda: _Helpers())
    request = CrawlRequest("https://example.test/items")
    records = [
        ExtractedRecord(
            request.url, "item", {"sku": i % 67, "value": f"v{i}"}, {"line": i},
        )
        for i in range(620)
    ]
    for offset in range(30):
        original = records[offset]
        records[590 + offset] = ExtractedRecord(
            request.url, "item", dict(original.data), {"line": offset, "duplicate": True},
        )
    chunks = [(0, 206), (206, 412), (412, 620)]

    for dedup in ((), ("sku",)):
        local = tmp_path / f"local-{len(dedup)}.sqlite3"
        with StateStore(local, write_batch_size=37) as state:
            run_id = state.start_run("chunked", "fixture")
            for start, end in chunks:
                state.save_records(
                    run_id, request, records[start:end], deduplicate_by=dedup, row_offset=start,
                )
            local_rows = state.rows(
                "SELECT record_id,record_type,data_json,evidence_json FROM records ORDER BY record_id",
            )
        connection, client = _Connection(), _Client()
        postgres = PostgreSQLRecordSink("", connection=connection)
        search = OpenSearchRecordSink([], client=client)
        for start, end in chunks:
            options = {"deduplicate_by": dedup, "row_offset": start} if dedup else {"row_offset": start}
            postgres.write(run_id, request, records[start:end], **options)
            search.write(run_id, request, records[start:end], **options)
        pg_rows = sorted(connection.rows.values(), key=repr)
        os_rows = sorted(client.rows.values(), key=repr)
        local_parsed = sorted(
            ((row["record_type"], json.loads(row["data_json"]), json.loads(row["evidence_json"]))
             for row in local_rows),
            key=repr,
        )
        expected = 590 if dedup else 620
        assert len(local_rows) == len(connection.rows) == len(client.rows) == expected
        assert local_parsed == pg_rows == os_rows
        if dedup:
            assert {row["record_id"] for row in local_rows} == set(connection.rows) == set(client.rows)
            assert any("DO NOTHING" in sql for sql in connection.sql)
            assert all("(excluded" not in sql for sql in connection.sql)


def test_sink_manager_preserves_legacy_and_forwards_context_to_capable_sinks():
    class LegacySink:
        def __init__(self):
            self.calls = []
        def write(self, run_id, request, records):
            self.calls.append((run_id, request, records))
            return len(records)
        def close(self):
            pass

    class CapableSink:
        def __init__(self):
            self.options = None
        def write(self, run_id, request, records, *, deduplicate_by=(), row_offset=0):
            self.options = (deduplicate_by, row_offset)
            return len(records)
        def close(self):
            pass

    legacy, capable = LegacySink(), CapableSink()
    manager = RecordSinkManager(sinks=[("legacy", legacy), ("capable", capable)])
    request = CrawlRequest("https://example.test/items")
    records = [ExtractedRecord(request.url, "item", {"sku": 1}, {})]
    manager.write("run", request, records, deduplicate_by=("sku",), row_offset=37)
    assert legacy.calls == [("run", request, records)]
    assert capable.options == (("sku",), 37)
