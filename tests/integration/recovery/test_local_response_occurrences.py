"""Exact ordinary and host-projected occurrences over the authoritative local archive."""
from __future__ import annotations

import csv
import hashlib
import json
import sqlite3
from contextlib import closing

from omnicrawler.core.config import load_config
from omnicrawler.core.plugin_record_batch import IDENTITY_FIELD, BatchProducer, decode_batch
from omnicrawler.pipeline import Pipeline
from omnicrawler.pipeline.exporters import export_all
from omnicrawler.pipeline.record_ingress import accept_main_records
from omnicrawler.pipeline.response_occurrence import STAGE, LocalOccurrence
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.occurrence_lineage import read_record_occurrences
from omnicrawler.sources import local_files


def _task(folder):
    folder.mkdir()
    for provider in ("a", "b"):
        (folder / f"{provider}.json").write_text(
            json.dumps({"provider": provider, "row": {"lot": "LOT-007", "n": 29}}), encoding="utf-8",
        )
    path = folder / "task.json"
    path.write_text(json.dumps({
        "config_version": 2, "project": {"name": "occurrences", "workspace": "work", "root": "."},
        "source": {"kind": "file", "local_files": ["a.json", "b.json"]},
        "extract": {"mode": "json", "item_path": "$.row",
                    "fields": {"lot": "$.lot", "n": "$.n"}, "deduplicate_by": ["lot"], "enrich": False},
        "incremental": {"skip_unchanged": False}, "crawl": {"max_depth": 0, "max_pages": 3, "concurrency": 1},
        "outputs": {"csv": True, "jsonl": True, "xlsx": False},
    }), encoding="utf-8")
    return path


def _read(config, run):
    with closing(sqlite3.connect(config.workspace / "state.sqlite3")) as connection:
        return (
            connection.execute(
                "SELECT id,final_url,request_fingerprint,content_sha256,raw_path FROM responses "
                "WHERE run_id=? ORDER BY id", (run,),
            ).fetchall(),
            [(status, json.loads(payload)) for status, payload in connection.execute(
                "SELECT status,payload_json FROM stage_checkpoints WHERE run_id=? AND stage=? "
                "ORDER BY CAST(idempotency_key AS INTEGER)", (run, STAGE),
            )],
            connection.execute(
                "SELECT record_id,data_json,evidence_json FROM records WHERE run_id=?", (run,),
            ).fetchall(),
        )


def test_a_b_a_three_response_occurrences_two_origins_and_one_unchanged_deliverable(tmp_path, monkeypatch):
    monkeypatch.delenv("OMNICRAWL_LOCAL_RESPONSE_OCCURRENCES", raising=False)
    task = _task(tmp_path / "owned")
    config = load_config(task)
    first = ApplicationService(task).run()
    assert first["processed"] == 2
    prior_responses, prior_links, prior_records = _read(config, first["run_id"])
    assert len(prior_responses) == 2 and not prior_links and len(prior_records) == 1
    from pathlib import Path

    prior_delivery = {Path(v): Path(v).read_bytes() for v in first["export"]["files"].values()}
    prior_sources = {Path(row[4]): Path(row[4]).read_bytes() for row in prior_responses}

    monkeypatch.setenv("OMNICRAWL_LOCAL_RESPONSE_OCCURRENCES", "1")
    with Pipeline(config) as pipeline:
        run = pipeline.state.start_run(config.project_name, str(task))
        a, b = local_files.seed(config)
        for seed in (a, b, a):
            pipeline._handle_result(run, local_files.fetch(config, seed), 0, discover=False)
        native_responses, links, records = _read(config, run)
        assert len(native_responses) == 3 and len({row[1] for row in native_responses}) == 2
        assert native_responses[0][2:4] == native_responses[2][2:4] != native_responses[1][2:4]
        assert len(records) == 1
        assert [status for status, _ in links] == ["succeeded"] * 3
        assert [receipt["response_id"] for _, receipt in links] == [row[0] for row in native_responses]
        assert [receipt["content_sha256"] for _, receipt in links] == [
            hashlib.sha256(Path(row[4]).read_bytes()).hexdigest() for row in native_responses
        ]
        for _, receipt in links:
            assert receipt["basis"] == "native_json_selection" and receipt["item_path"] == "$.row"
            rec = receipt["records"][0]
            assert rec["record_id"] == records[0][0] and rec["item"] == 1
            assert rec["fields"] == {"lot": {"path": "$.lot", "matches": 1}, "n": {"path": "$.n", "matches": 1}}
            assert rec["record_sha256"] == hashlib.sha256(records[0][1].encode()).hexdigest()
        assert {p: p.read_bytes() for p in prior_delivery} == prior_delivery
        assert {p: p.read_bytes() for p in prior_sources} == prior_sources
        assert _read(config, first["run_id"]) == (prior_responses, prior_links, prior_records)
        outputs = export_all(config, pipeline.state, run)["files"]
    delivered = [json.loads(line) for line in Path(outputs["jsonl"]).read_text("utf8").splitlines()]
    with Path(outputs["csv"]).open(encoding="utf-8-sig", newline="") as stream:
        saved_csv = list(csv.DictReader(stream))
    assert len(saved_csv) == len(delivered) == 1
    assert delivered[0]["data"] == {"lot": "LOT-007", "n": 29} and saved_csv[0]["n"] == "29"
    trace = ApplicationService(task).record_occurrences(run, delivered[0]["record_id"], business_fields={"lot": "lot"})
    assert trace["status"] == "verified" and trace["distinct_sources"] == 2
    assert [x["response_id"] for x in trace["observations"]] == [r[0] for r in native_responses]
    assert all(x["field_sha256"]["lot"] == trace["business"]["lot"]["sha256"] for x in trace["observations"])
    assert read_record_occurrences(config.workspace, first["run_id"], records[0][0])["status"] == "unverified"


def test_version_and_predecessor_are_explicit_fields_not_response_order(tmp_path, monkeypatch):
    monkeypatch.setenv("OMNICRAWL_LOCAL_RESPONSE_OCCURRENCES", "1")
    task = _task(tmp_path / "owned")
    raw = json.loads(task.read_text(encoding="utf-8"))
    fields = {"project": "project", "lot": "lot", "version": "revision", "previous": "prior"}
    raw["extract"]["fields"] = {v: f"$.{v}" for v in fields.values()}
    task.write_text(json.dumps(raw), encoding="utf-8")
    for provider, version, previous in (("a", "v2", "v1"), ("b", "v1", "v0")):
        (task.parent / f"{provider}.json").write_text(json.dumps({"row": {
            "project": "town", "lot": "LOT-007", "revision": version, "prior": previous,
        }}), encoding="utf-8")
    result = ApplicationService(task).run()
    config = load_config(task)
    run = result["run_id"]
    responses, _, records = _read(config, run)
    assert len(records) == 2
    versions = {json.loads(data)["revision"]: read_record_occurrences(
        config.workspace, run, rid, business_fields=fields,
    ) for rid, data, _ in records}
    assert versions["v2"]["business"]["previous"]["sha256"] == versions["v1"]["business"]["version"]["sha256"]
    assert versions["v2"]["business"]["project"] == versions["v1"]["business"]["project"]
    assert versions["v2"]["business"]["lot"] == versions["v1"]["business"]["lot"]
    assert versions["v2"]["observations"][0]["response_id"] == responses[0][0]
    rid = versions["v2"]["record_id"]
    assert read_record_occurrences(config.workspace, run, rid, business_fields={"lot": "absent"})["status"] == "unverified"


def test_archive_corruption_is_not_a_field_occurrence_and_does_not_change_primary_acceptance(tmp_path, monkeypatch):
    from pathlib import Path

    from omnicrawler.state import StateStore

    monkeypatch.setenv("OMNICRAWL_LOCAL_RESPONSE_OCCURRENCES", "1")
    task = _task(tmp_path / "owned")
    config = load_config(task)
    original = StateStore.save_response_occurrence

    def written(state, run, result, raw_path, **settings):
        saved = original(state, run, result, raw_path, **settings)
        if result.request.url.endswith("/a.json"):
            Path(raw_path).write_bytes(b"!" * len(result.body))
        return saved

    monkeypatch.setattr(StateStore, "save_response_occurrence", written)
    delivered = ApplicationService(task).run()
    responses, links, records = _read(config, delivered["run_id"])
    assert len(responses) == 2 and len(records) == 1 and delivered["records"] == 1
    assert [status for status, _ in links] == ["unverified", "succeeded"]
    assert links[0][1]["reason"] == "archive_bytes_unverified" and "records" not in links[0][1]


def test_projected_receipt_proves_producer_input_not_a_field_coordinate(tmp_path, monkeypatch):
    monkeypatch.setenv("OMNICRAWL_LOCAL_RESPONSE_OCCURRENCES", "1")
    task = _task(tmp_path / "owned")
    config = load_config(task)
    # Host receipt contract only; no worker, signing key, external call or plugin code.
    producer = BatchProducer("owned-fixture", "1.0.0", "a" * 64, ("parts",))
    wire = {"record_batch": {"version": 1, "dataset": "parts", "rows": [
        {"key": "slot", "data": {"name": "derived, not source text"}},
    ]}}
    with Pipeline(config) as pipeline:
        run = pipeline.state.start_run(config.project_name, str(task))
        result = local_files.fetch(config, local_files.seed(config)[0])
        archive = pipeline.object_store.put(
            f"raw/{result.request.fingerprint}_{result.content_hash[:12]}.json", result.body,
                                            content_type=result.content_type)
        changed, occurrence_id = pipeline.state.save_response_occurrence(run, result, str(archive.local_path))
        assert changed
        batch = decode_batch(wire, producer, "parts", result, run)
        request = batch.bind_accepted(batch.records)
        for expected in (1, 0):
            assert accept_main_records(pipeline, run, request, batch.records, processor=producer.plugin_id,
                                       deduplicate_by=(IDENTITY_FIELD,), producer_digest=producer.entry_sha256,
                                       occurrence=LocalOccurrence(occurrence_id, result)) == expected
        responses, receipts, records = _read(config, run)
        assert len(receipts) == len(responses) == len(records) == 1
        status, evidence = receipts[0]
        assert status == "succeeded" and evidence["response_id"] == responses[0][0] == occurrence_id
        assert evidence["basis"] == "producer_input" and evidence["source_key"] == request.source_key
        assert evidence["producer_sha256"] == producer.entry_sha256
        entry = evidence["records"][0]
        assert entry["slot"] == request.record_keys[0] and entry["projected_fields"] == ["name"]
        assert entry["record_id"] == records[0][0] and "fields" not in entry
        trace = read_record_occurrences(config.workspace, run, records[0][0])
        assert trace["status"] == "verified"
        observation, = trace["observations"]
        assert observation["producer_version"] == producer.version and observation["slot"] == entry["slot"]
        assert "name" in observation["field_sha256"] and "fields" not in observation
        with closing(sqlite3.connect(config.workspace / "state.sqlite3")) as db:
            for field in ("version", "producer", "dataset"):
                edited = json.loads(records[0][2])
                edited["plugin_batch"][field] = "substituted"
                db.execute("UPDATE records SET evidence_json=?", (json.dumps(edited),))
                db.commit()
                assert read_record_occurrences(config.workspace, run, records[0][0])["status"] == "unverified"
            db.execute("UPDATE records SET evidence_json='{}'")
            db.commit()
        assert read_record_occurrences(config.workspace, run, records[0][0])["status"] == "unverified"


def test_readback_expires_after_material_or_record_loss_without_rewriting_the_checkpoint(tmp_path, monkeypatch):
    from pathlib import Path

    from omnicrawler.pipeline.response_occurrence import read_local_receipt
    from omnicrawler.state import StateStore

    monkeypatch.setenv("OMNICRAWL_LOCAL_RESPONSE_OCCURRENCES", "1")
    task = _task(tmp_path / "owned")
    config = load_config(task)
    run = ApplicationService(task).run()["run_id"]
    responses, links, records = _read(config, run)
    ids = [row[0] for row in responses]
    for response_id in ids:
        assert read_local_receipt(config.workspace, run, response_id)["status"] == "verified"
    raw = Path(responses[0][4])
    before = raw.read_bytes()
    raw.write_bytes(b"x" * len(before))
    assert read_local_receipt(config.workspace, run, ids[0]) == {
        "status": "unverified", "reason": "archive_bytes_unverified"
    }
    assert read_local_receipt(config.workspace, run, ids[1])["status"] == "verified"
    assert _read(config, run) == (responses, links, records)
    raw.write_bytes(before)
    assert read_local_receipt(config.workspace, run, ids[0])["status"] == "verified"
    with StateStore(config.workspace / "state.sqlite3") as state:
        assert state.reset_record_stage(run)["records"] == 1
    assert read_local_receipt(config.workspace, run, ids[0]) == {
        "status": "unverified", "reason": "record_binding_unavailable"
    }
    assert _read(config, run) == (responses, links, [])
    assert read_local_receipt(config.workspace, "unknown", ids[0]) is None


def test_shadow_write_failure_keeps_authoritative_stage_and_delivery(tmp_path, monkeypatch):
    from omnicrawler.state import StateStore

    monkeypatch.setenv("OMNICRAWL_LOCAL_RESPONSE_OCCURRENCES", "1")
    task = _task(tmp_path / "owned")
    config = load_config(task)
    original = StateStore.save_checkpoint

    def fail_shadow(state, run, stage, key, payload, **opts):
        if stage != STAGE:
            return original(state, run, stage, key, payload, **opts)
        raise sqlite3.OperationalError("owned fixture: simulated shadow write failure")

    monkeypatch.setattr(StateStore, "save_checkpoint", fail_shadow)
    result = ApplicationService(task).run()
    assert result["status"] == "succeeded" and result["records"] == 1
    responses, receipts, records = _read(config, result["run_id"])
    assert len(responses) == 2 and receipts == [] and len(records) == 1


def test_304_is_not_a_body_occurrence_even_when_it_prompts_a_fresh_local_read(tmp_path, monkeypatch):
    from omnicrawler.core.models import FetchResult

    monkeypatch.setenv("OMNICRAWL_LOCAL_RESPONSE_OCCURRENCES", "1")
    config = load_config(_task(tmp_path / "owned"))
    with Pipeline(config) as pipeline:
        run = pipeline.state.start_run(config.project_name, str(config.path))
        seed = local_files.seed(config)[0]
        no_body = FetchResult(seed, seed.url, 304, {"content-type": "application/json"}, b"", 0.0,
                              {"local_import": True})
        pipeline._handle_result(run, no_body, 0, discover=False)
        with closing(sqlite3.connect(config.workspace / "state.sqlite3")) as db:
            responses = db.execute(
                "SELECT id,status_code,raw_path FROM responses WHERE run_id=? ORDER BY id", (run,)
            ).fetchall()
    assert [row[1] for row in responses] == [304, 200]
    assert responses[0][2] is None and responses[1][2]
    _, links, records = _read(config, run)
    assert len(links) == len(records) == 1 and links[0][1]["response_id"] == responses[1][0]

def test_archive_reader_sees_only_native_canonical_paths_before_filesystem_access(tmp_path, monkeypatch):
    from omnicrawler.pipeline import response_occurrence

    probes = []

    def do_not_open(*args, **kwargs):
        probes.append(args)
        raise AssertionError("noncanonical path reached archive reader")

    monkeypatch.setattr(response_occurrence, "read_archived_source", do_not_open)
    monkeypatch.setattr(response_occurrence, "_trusted_local_root", do_not_open)
    for path in ("raw/a.json", str(tmp_path / "raw" / "other-name.json"), str(tmp_path / "a.json")):
        assert not response_occurrence.archived_bytes_match(
            {"raw_path": path, "size_bytes": 1, "request_fingerprint": "a"*64, "content_sha256": "b"*64},
            workspace=tmp_path,
        )
    assert not probes


def test_occurrence_reader_does_not_create_sqlite_sidecars(tmp_path, monkeypatch):
    from omnicrawler.services.occurrence_lineage import read_record_occurrences

    monkeypatch.setenv("OMNICRAWL_LOCAL_RESPONSE_OCCURRENCES", "1")
    task = _task(tmp_path / "owned")
    config = load_config(task)
    result = ApplicationService(task).run()
    _responses, _links, records = _read(config, result["run_id"])
    work = config.workspace

    def snapshot():
        return {
            path.name: (path.stat().st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest())
            for path in work.iterdir()
            if path.is_file() and path.name.startswith("state.sqlite3")
        }

    before = snapshot()
    trace = read_record_occurrences(work, result["run_id"], records[0][0], business_fields={"lot": "lot"})
    assert trace["status"] == "verified"
    assert snapshot() == before
