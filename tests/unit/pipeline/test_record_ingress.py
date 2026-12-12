"""Local acceptance, retry and replay boundaries for main-record batches."""
from __future__ import annotations

import json

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest, ExtractedRecord, FetchResult, ProjectedRecordRequest
from omnicrawler.core.record_storage_identity import ProjectionConflictError
from omnicrawler.pipeline import Pipeline
from omnicrawler.pipeline.record_ingress import accept_main_records
from omnicrawler.pipeline_ops.pdf_records import _transform_projection


@pytest.fixture
def running(tmp_path):
    task = tmp_path / "task.yaml"
    task.write_text("project: {name: ingress, workspace: work}\nsource: {kind: static_html, "
                    "seeds: [https://example.test/]}\n", encoding="utf-8")
    with Pipeline(load_config(task)) as pipeline:
        yield pipeline, pipeline.state.start_run("ingress", str(task))


def test_failed_native_observation_rolls_back_primary_semantics_and_skips_mirror(running, monkeypatch):
    pipe, run = running
    request = CrawlRequest("https://example.test/")
    response = FetchResult(request, request.url, 200, {}, b"normal", 0)
    records = [ExtractedRecord(request.url, "item", {"id": "007"})]
    mirrored = []

    def broken(*args):
        raise ValueError("observation unavailable")

    monkeypatch.setattr(pipe.state, "save_record_observation", broken)
    with pytest.raises(ValueError, match="observation unavailable"):
        accept_main_records(pipe, run, request, records, processor="fixture", deduplicate_by=(),
                            response=response, write_records=lambda *args: mirrored.append(args))
    assert not mirrored
    for table in ("records", "entity_observations", "semantic_changes", "record_versions"):
        assert not pipe.state.rows(f"SELECT 1 FROM {table} WHERE run_id=?", (run,))


def test_native_semantic_and_storage_encodings_are_local_to_each_write(running, monkeypatch):
    from copy import deepcopy
    from unittest.mock import patch

    from omnicrawler.core.record_storage_identity import storage_identity
    from omnicrawler.core.utils import json_text
    from omnicrawler.quality.semantic_changes import semantic_hash

    pipe, run = running
    req = CrawlRequest("https://example.test/native")
    response = FetchResult(req, req.url, 200, {}, b"fixture", 0)
    row = ExtractedRecord(req.url, "item", {"id": "A", "text": "  甲   乙 ", "nested": [1.0], "timestamp": 7})
    before = deepcopy(row.data)
    track = pipe.state.track_semantic_changes

    def change_between_stages(*args, **kwargs):
        result = track(*args, **kwargs)
        row.data["nested"][0] = True  # Python == 1.0, but must not reuse that spelling.
        row.evidence["updated"] = True
        return result

    monkeypatch.setattr(pipe.state, "track_semantic_changes", change_between_stages)
    sent = []
    with patch.object(json, "dumps", wraps=json.dumps) as dumps:
        assert accept_main_records(pipe, run, req, [row], processor="fixture", deduplicate_by=("id",),
                                   response=response, write_records=lambda *args: sent.append(args)) == 1
    assert sum(c.args[0] is row.data for c in dumps.call_args_list) == 2
    version = pipe.state.rows("SELECT semantic_sha256,data_json FROM record_versions")[0]
    assert version["semantic_sha256"] == semantic_hash(before)
    assert version["data_json"] == json_text(before)
    assert pipe.state.rows("SELECT after_json FROM semantic_changes")[0]["after_json"] == json_text(before)
    assert pipe.state.rows("SELECT data_json FROM entity_observations")[0]["data_json"] == json_text(before)
    saved = pipe.state.rows("SELECT record_id,data_json,evidence_json FROM records")[0]
    assert saved["record_id"] == storage_identity(run, req, row, 1, ("id",))[0]
    assert saved["data_json"] == json_text(row.data) != json_text(before)
    assert saved["evidence_json"] == json_text(row.evidence) and "_semantic_change" in row.evidence
    observed = pipe.state.checkpoint(run, "record_observation", req.fingerprint)
    assert observed["payload"]["records"][0]["data"]["nested"][0] is True
    assert len(sent) == 1 and sent[0][2][0] is row


def _verified_plugin_projection(run, size):
    from omnicrawler.core.plugin_record_batch import BatchProducer, decode_batch

    req = CrawlRequest("https://example.test/verified")
    producer = BatchProducer("sample", "1.0", "f" * 64, ("items",))
    batch = decode_batch({"record_batch": {"version": 1, "dataset": "items", "rows": [
        {"key": str(i), "data": {"nested": [1.0], "title": f"条目{i}"}} for i in range(size)
    ]}}, producer, "items", FetchResult(req, req.url, 200, {}, b"fixture", 0), run)
    rows = batch.records
    request = batch.bind_accepted(rows)
    return request, rows, producer.entry_sha256


@pytest.mark.parametrize("missing", [False, True], ids=["rebound", "missing"])
@pytest.mark.parametrize("field,reason", [
    ("request_fingerprint", "请求指纹"), ("identity_field", "身份字段"),
    ("producer_sha256", "生产者"), ("record_ids", "记录清单"),
])
def test_verified_plugin_retry_cannot_repair_a_different_receipt(running, field, reason, missing):
    from omnicrawler.core.plugin_record_batch import IDENTITY_FIELD

    pipe, run = running
    request, rows, producer = _verified_plugin_projection(run, 1)
    sent = []

    def submit():
        return accept_main_records(pipe, run, request, rows, processor="fixture", deduplicate_by=(IDENTITY_FIELD,),
                                   producer_digest=producer, write_records=lambda *a: sent.append(a))

    assert submit() == 1 and submit() == 0
    key = (run, "projected_records", request.source_key)
    payload = pipe.state.checkpoint(*key)["payload"]
    if missing:
        del payload[field]
    else:
        payload[field] = "other"
    pipe.state.save_checkpoint(*key, payload)
    before = pipe.state.rows("SELECT * FROM records")
    receipt = pipe.state.rows("SELECT * FROM stage_checkpoints")
    with pytest.raises(ProjectionConflictError, match=reason):
        submit()
    assert pipe.state.rows("SELECT * FROM records") == before
    assert pipe.state.rows("SELECT * FROM stage_checkpoints") == receipt
    assert not sent


def test_projection_receipt_uses_the_bound_row_even_after_a_nested_type_change(running, monkeypatch):
    from unittest.mock import patch

    from omnicrawler.core.plugin_record_batch import IDENTITY_FIELD
    from omnicrawler.core.record_storage_identity import storage_identity
    from omnicrawler.core.utils import json_text

    pipe, run = running
    request, rows, producer = _verified_plugin_projection(run, 65)
    lookup = pipe.state.checkpoint
    sent = []

    def change_during_lookup(*args):
        previous = lookup(*args)
        if args[1] == "projected_records":
            rows[0].data["nested"][0] = True
        return previous

    def submit():
        return accept_main_records(pipe, run, request, rows, processor="fixture", deduplicate_by=(IDENTITY_FIELD,),
                                   producer_digest=producer, write_records=lambda *a: sent.append(a))

    monkeypatch.setattr(pipe.state, "checkpoint", change_during_lookup)
    with patch.object(json, "dumps", wraps=json.dumps) as dumps:
        assert submit() == 65
    saved = pipe.state.rows("SELECT record_id,data_json,evidence_json FROM records ORDER BY rowid")
    receipt = lookup(run, "projected_records", request.source_key)["payload"]
    assert receipt["record_ids"] == [row["record_id"] for row in saved]
    assert receipt["producer_sha256"] == producer
    assert receipt["request_fingerprint"] == request.fingerprint
    assert saved[0]["data_json"] == json_text(rows[0].data)
    assert saved[0]["record_id"] == storage_identity(run, request, rows[0], 1, (IDENTITY_FIELD,))[0]
    assert sum(c.args[0] is rows[0].data for c in dumps.call_args_list) == 1
    rows[0].evidence["retry"] = True
    assert submit() == 0
    assert pipe.state.rows("SELECT record_id,data_json,evidence_json FROM records ORDER BY rowid") == saved
    assert lookup(run, "projected_records", request.source_key)["payload"] == receipt
    with pipe.state.conn:
        pipe.state.conn.execute("UPDATE records SET request_fingerprint='other' WHERE record_id=?", (saved[0]["record_id"],))
    with pytest.raises(ProjectionConflictError):
        submit()
    assert not sent


def test_projection_cannot_receipt_a_silently_ignored_missing_slot(running):
    from omnicrawler.state.record_fts import ensure_records_fts

    pipe, run = running
    state = pipe.state
    state.fts_enabled = ensure_records_fts(state.conn)
    if not state.fts_enabled:
        pytest.skip("SQLite build lacks FTS5/trigram")
    keys = tuple(f"slot{i}" for i in range(65))
    req = ProjectedRecordRequest("urn:example:ignored", source_key="proof", record_keys=keys)
    rows = [ExtractedRecord(req.url, "page", {"slot": key, "title": "neveraccepted"}) for key in keys]
    sent = []
    state.conn.execute(
        "CREATE TRIGGER skip_one BEFORE INSERT ON records WHEN json_extract(NEW.data_json,'$.slot')='slot64' "
        "BEGIN SELECT RAISE(IGNORE); END"
    )
    with state.record_stage_transaction():
        state.save_checkpoint(run, "parent", "keep", {"ok": True})
        with pytest.raises(ProjectionConflictError):
            accept_main_records(pipe, run, req, rows, processor="fixture", deduplicate_by=("slot",),
                                mirror_projected=True, write_records=lambda *a: sent.append(a))
        assert state.conn.in_transaction
        assert not state.rows("SELECT 1 FROM records")
        assert not state.checkpoint(run, "projected_records", req.source_key)
    assert state.checkpoint(run, "parent", "keep")["payload"] == {"ok": True}
    assert not state.rows("SELECT 1 FROM records_fts WHERE records_fts MATCH 'neveraccepted'")
    with state.conn:
        state.conn.execute("INSERT INTO records_fts(records_fts,rank) VALUES('integrity-check',1)")
    assert not sent


@pytest.mark.parametrize("field,value", [
    ("data_json", '{"nested": [true], "slot": "one"}'),
    ("data_json", '{"slot":"one","nested":[1.0]}'),  # Same decoded value; not the bytes named by the ID.
    ("record_type", "other"),
])
def test_ignored_projection_must_match_stored_content_before_receipting(running, field, value):
    pipe, run = running
    req = ProjectedRecordRequest("urn:example:same", source_key="proof", record_keys=("one",))
    row = ExtractedRecord(req.url, "page", {"slot": "one", "nested": [1.0]})
    sent = []

    def submit():
        return accept_main_records(pipe, run, req, [row], processor="fixture", deduplicate_by=("slot",),
                                   mirror_projected=True, write_records=lambda *a: sent.append(a))

    assert submit() == 1
    with pipe.state.conn:
        pipe.state.conn.execute(f"UPDATE records SET {field}=? WHERE run_id=?", (value, run))
    before = pipe.state.rows("SELECT * FROM records")
    checkpoint = pipe.state.checkpoint(run, "projected_records", req.source_key)
    with pytest.raises(ProjectionConflictError):
        submit()
    assert pipe.state.rows("SELECT * FROM records") == before
    assert pipe.state.checkpoint(run, "projected_records", req.source_key) == checkpoint
    assert len(sent) == 1


def test_shared_business_key_keeps_first_source_and_evidence(running):
    pipe, run = running
    receipts = []
    for i, source in enumerate(("urn:test:first", "urn:test:second")):
        req = ProjectedRecordRequest(source, source_key=source, record_keys=("same",))
        row = ExtractedRecord(source, "page", {"slot": "same"}, {"first": i == 0})
        assert accept_main_records(pipe, run, req, [row], processor="fixture", deduplicate_by=("slot",)) == 1 - i
        receipts.append(pipe.state.checkpoint(run, "projected_records", source)["payload"])
    assert receipts[0] == receipts[1]
    saved = pipe.state.rows("SELECT source_url,evidence_json FROM records")
    assert len(saved) == 1 and saved[0]["source_url"] == "urn:test:first"
    assert json.loads(saved[0]["evidence_json"]) == {"first": True}


def test_projected_retry_can_fill_but_cannot_replace_an_accepted_slot(running):
    pipe, run = running
    sent = []

    def submit(rows, *, mirror=True):
        request = ProjectedRecordRequest("urn:example:one", source_key="source:one",
                                         record_keys=tuple(key for key, text in rows))
        records = [ExtractedRecord(request.url, "page", {"slot": key, "text": text}) for key, text in rows]
        return accept_main_records(pipe, run, request, records, processor="fixture", deduplicate_by=("slot",),
                                   mirror_projected=mirror, write_records=lambda *args: sent.append(len(args[2])))

    assert submit([("p1", "one")], mirror=False) == 1
    assert not sent  # Local acceptance is independent of external transfer permission.
    first = pipe.state.checkpoint(run, "projected_records", "source:one")["payload"]["record_ids"]
    assert submit([("p1", "one")]) == 0
    assert submit([("p1", "one"), ("p2", "two")]) == 1
    with pytest.raises(ProjectionConflictError):
        submit([("p1", "updated"), ("p2", "two")])
    with pytest.raises(ProjectionConflictError):
        submit([("p1", "one")])
    assert sent == [1, 2]
    rows = pipe.state.rows("SELECT record_id,data_json FROM records WHERE run_id=?", (run,))
    assert sorted(json.loads(row["data_json"])["text"] for row in rows) == ["one", "two"]
    accepted = pipe.state.checkpoint(run, "projected_records", "source:one")["payload"]["record_ids"]
    assert first[0] in accepted and sorted(accepted) == sorted(row["record_id"] for row in rows)
    assert not pipe.state.rows("SELECT 1 FROM entity_observations WHERE run_id=?", (run,))
    assert not pipe.state.rows("SELECT 1 FROM stage_checkpoints WHERE run_id=? AND stage='record_observation'", (run,))


@pytest.mark.parametrize("legacy", [True, False], ids=["existing-pdf", "accepted-projection"])
def test_native_full_reprocess_cannot_reset_projected_records(running, legacy):
    pipe, run = running
    request = CrawlRequest("https://example.test/")
    pipe.state.save_records(run, request, [ExtractedRecord(request.url, "pdf_page", {"page_no": 1})])
    if legacy:
        pipe.state.save_checkpoint(run, "pdf", "pdf", {"main_records": {"records": 1}})
    else:
        row = pipe.state.rows("SELECT record_id FROM records WHERE run_id=?", (run,))[0]
        pipe.state.save_checkpoint(run, "projected_records", "one", {"record_ids": [row["record_id"]]})
    with pytest.raises(ValueError, match="整轮重提取"):
        pipe.reprocess_records(run)
    assert len(pipe.state.rows("SELECT record_id FROM records WHERE run_id=?", (run,))) == 1

@pytest.mark.parametrize("change", ["remove-evidence", "field-page", "source", "typed-locator"])
def test_transform_cannot_change_or_drop_projection_lineage(change):
    record = ExtractedRecord("urn:test:d", "pdf_document",
                             {"pdf_sha256": "hash", "field_pages": {"invoice": 1}, "fields": {"invoice": "private"}},
                             {"pdf_sha256": "hash", "request_fingerprint": "fp", "field_pages": {"invoice": 1}})

    def rewrite(value):
        if change == "remove-evidence":
            value.evidence.pop("request_fingerprint")
        if change == "field-page":
            value.evidence["field_pages"]["invoice"] = 2
        if change == "source":
            value.source_url = "urn:test:other"
        if change == "typed-locator":
            value.data["field_pages"]["invoice"] = True
        return value

    with pytest.raises(ValueError, match="projection_lineage_changed"):
        _transform_projection(record, "host-key", rewrite)
    assert "pdf_record_key" not in record.data


def test_business_value_can_be_masked_without_restoring_original_text():
    record = ExtractedRecord("urn:test:d", "pdf_page",
                             {"pdf_sha256": "hash", "page_no": 1, "text": "private"},
                             {"pdf_sha256": "hash", "request_fingerprint": "fp", "page_no": 1})

    def redact(value):
        value.data.pop("text")
        return value

    delivered = _transform_projection(record, "host-key", redact)
    assert delivered.data == {"pdf_sha256": "hash", "page_no": 1, "pdf_record_key": "host-key"}
