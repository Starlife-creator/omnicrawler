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
