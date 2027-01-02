"""K17 read-only dependency report: honest edges and explicit missing-edge scope."""
from __future__ import annotations

import hashlib
import json

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.services.application_service import ApplicationService


def _task(folder):
    folder.mkdir()
    (folder / "a.json").write_text(json.dumps({"provider": "a", "row": {"lot": "LOT-007", "n": 29}}), encoding="utf-8")
    path = folder / "task.json"
    path.write_text(json.dumps({
        "config_version": 2, "project": {"name": "dependencies", "workspace": "work", "root": "."},
        "source": {"kind": "file", "local_files": ["a.json"]},
        "extract": {"mode": "json", "item_path": "$.row",
                    "fields": {"lot": "$.lot", "n": "$.n"}, "deduplicate_by": ["lot"], "enrich": False},
        "incremental": {"skip_unchanged": False},
        "crawl": {"max_depth": 0, "max_pages": 3, "concurrency": 1},
        "outputs": {"csv": True, "jsonl": True, "xlsx": False},
    }), encoding="utf-8")
    return path


def _record_id(folder) -> str:
    line = (folder / "work" / "output" / "records.jsonl").read_text(encoding="utf-8").splitlines()[0]
    return json.loads(line)["record_id"]


def test_verified_observation_edges_are_rebuilt_from_receipts(tmp_path, monkeypatch):
    monkeypatch.setenv("OMNICRAWL_LOCAL_RESPONSE_OCCURRENCES", "1")
    folder = tmp_path / "owned"
    config = _task(folder)
    result = ApplicationService(config).run()
    assert result["status"] == "succeeded"
    work = folder / "work"
    before = {p.name: (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
              for p in work.iterdir() if p.is_file() and p.name.startswith("state.sqlite3")}
    report = ApplicationService(config).record_dependencies(result["run_id"])
    assert report["status"] == "complete" and report["requires_full_recompute"] is False
    assert report["recompute_scope"] is None and report["delivery"]["status"] == "published"
    assert "jsonl" in report["delivery"]["file_keys"]
    record = report["records"][0]
    assert record["record_id"] == _record_id(folder)
    assert record["status"] == "verified" and record["observation_count"] >= 1
    edge = next(item for item in report["edges"] if item["record_id"] == record["record_id"])
    assert edge["kind"] == "delivered_record_from_observation"
    assert edge["from"]["basis"] == "native_json_selection"
    assert edge["from"]["source"] and edge["from"]["version_sha256"]
    assert set(edge["field_names"]) == {"lot", "n"}
    assert set(edge["field_sha256"]) == {"lot", "n"}
    graph = report["dependency_graph"]
    kinds = {item["kind"] for item in graph["edges"]}
    node_kinds = {item["kind"] for item in graph["nodes"]}
    assert {"record_from_source", "field_belongs_to_record", "field_from_rule", "record_delivered"} <= kinds
    assert {"source", "rule", "field", "record", "delivery"} <= node_kinds
    rule_node = next(item["id"] for item in graph["nodes"] if item["kind"] == "rule")
    impact = ApplicationService(config).dependency_impact(result["run_id"], [rule_node])
    assert impact["impacted_fields"] and impact["impacted_records"]
    assert impact["requires_full_recompute"] is False and impact["authorization_checked"] is False
    unknown = ApplicationService(config).dependency_impact(result["run_id"], ["rule:missing"])
    assert unknown["requires_full_recompute"] is True and unknown["unknown_changed_nodes"] == ["rule:missing"]
    assert edge["field_coordinates"]["lot"]["path"] == "$.lot"
    assert edge["field_coordinates"]["n"]["matches"] == 1
    assert report["scope_basis"] == "run_identities.task_key" and report["authorization_checked"] is False
    after = {p.name: (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
             for p in work.iterdir() if p.is_file() and p.name.startswith("state.sqlite3")}
    assert after == before

    service = ApplicationService(config)
    with pytest.raises(PermissionError):
        service.recompute_after_dependency_change(result["run_id"], [rule_node])
    recomputed = service.recompute_after_dependency_change(result["run_id"], [rule_node], authorization_scope="task")
    assert recomputed["scope_requirement_checked"] is True and recomputed["auth_verified"] is False
    assert {node.rsplit(":", 1)[-1] for node in recomputed["impact"]["impacted_fields"]} == {"lot", "n"}
    assert recomputed["recompute_mode"] == "scoped_reprocess"
    assert recomputed["status"] == "succeeded" and recomputed["run_id"] == result["run_id"]
    assert recomputed["scoped"]["fingerprints"] == 1
    assert recomputed["result"]["reset"]["records"] == 1 and recomputed["result"]["reset"]["scoped"] == 1


def test_manual_edits_keep_source_provenance_and_survive_scoped_recompute(tmp_path, monkeypatch):
    from omnicrawler.state import StateStore

    monkeypatch.setenv("OMNICRAWL_LOCAL_RESPONSE_OCCURRENCES", "1")
    folder = tmp_path / "owned"
    config = _task(folder)
    result = ApplicationService(config).run()
    assert result["status"] == "succeeded"
    run_id = result["run_id"]
    record_id = _record_id(folder)
    with StateStore(folder / "work" / "state.sqlite3") as state:
        state.edit_record(record_id, "lot", "MANUAL-LOT", actor="test", reason="manual lot")
        state.edit_record(record_id, "n", 99, actor="test", reason="manual count")
    service = ApplicationService(config)
    report = service.record_dependencies(run_id)
    assert report["status"] == "complete" and report["requires_full_recompute"] is False
    record = report["records"][0]
    assert record["status"] == "verified" and record["manual_fields"] == ["lot", "n"]
    edge = next(item for item in report["edges"] if item["record_id"] == record_id)
    assert edge["manual_fields"] == ["lot", "n"]
    assert set(edge["field_names"]) == {"lot", "n"}
    graph = report["dependency_graph"]
    manual_nodes = {item["field"] for item in graph["nodes"]
                    if item["kind"] == "field" and item.get("manual") is True}
    assert manual_nodes == {"lot", "n"}
    rule_node = next(item["id"] for item in graph["nodes"] if item["kind"] == "rule")
    recomputed = service.recompute_after_dependency_change(
        run_id, [rule_node], authorization_scope="task",
    )
    assert recomputed["recompute_mode"] == "scoped_reprocess"
    assert recomputed["status"] == "succeeded" and recomputed["run_id"] == run_id
    assert recomputed["scoped"]["reset"] == {
        "records": 0, "preserved_records": 1, "quality_stats": 0, "scoped": 1,
    }
    assert recomputed["result"]["manual_review_required"] is True
    with StateStore(folder / "work" / "state.sqlite3") as state:
        row = state.conn.execute(
            "SELECT data_json FROM records WHERE run_id=? AND record_id=?", (run_id, record_id),
        ).fetchone()
        assert json.loads(row["data_json"]) == {"lot": "MANUAL-LOT", "n": 99}
        assert state.conn.execute(
            "SELECT COUNT(*) AS n FROM record_edits WHERE record_id=?", (record_id,),
        ).fetchone()["n"] == 2
    after = service.record_dependencies(run_id)
    assert after["status"] == "complete" and after["requires_full_recompute"] is False
    assert after["records"][0]["status"] == "verified"
    assert after["records"][0]["manual_fields"] == ["lot", "n"]
    assert after["edges"][0]["manual_fields"] == ["lot", "n"]
    # Any direct rewrite that bypasses the recorded edit chain fails closed.
    with StateStore(folder / "work" / "state.sqlite3") as state:
        state.conn.execute(
            "UPDATE records SET data_json=? WHERE run_id=? AND record_id=?",
            (json.dumps({"lot": "FORGED", "n": 99}), run_id, record_id),
        )
        state.conn.commit()
    tampered = service.record_dependencies(run_id)
    assert tampered["status"] == "incomplete" and tampered["requires_full_recompute"] is True
    assert tampered["records"][0]["status"] == "unverified"


def test_missing_observation_edges_are_explicit_and_scoped_to_task(tmp_path, monkeypatch):
    monkeypatch.delenv("OMNICRAWL_LOCAL_RESPONSE_OCCURRENCES", raising=False)
    folder = tmp_path / "owned"
    config = _task(folder)
    result = ApplicationService(config).run()
    assert result["status"] == "succeeded"
    report = ApplicationService(config).record_dependencies(result["run_id"])
    assert report["status"] == "incomplete" and report["requires_full_recompute"] is True
    assert report["edges"] == []
    assert report["missing"] == [{"record_id": _record_id(folder), "reason": "no_verified_source_observation"}]
    assert report["records"][0]["status"] == "unverified"
    assert report["recompute_scope"] == {"task_key": report["task_key"], "authorization_checked": False}
    assert report["task_key"] is not None and report["unverified_records"] == report["missing"]


def test_unknown_run_is_refused(tmp_path, monkeypatch):
    monkeypatch.delenv("OMNICRAWL_LOCAL_RESPONSE_OCCURRENCES", raising=False)
    folder = tmp_path / "owned"
    config = _task(folder)
    ApplicationService(config).run()
    with pytest.raises(ValueError, match="运行不存在"):
        ApplicationService(config).record_dependencies("0" * 32)


def test_not_published_and_running_runs_never_produce_delivered_edges(tmp_path, monkeypatch):
    from omnicrawler.state import StateStore

    monkeypatch.setenv("OMNICRAWL_LOCAL_RESPONSE_OCCURRENCES", "1")
    folder = tmp_path / "owned"
    config = _task(folder)
    result = ApplicationService(config).run()
    work = folder / "work"
    assert ApplicationService(config).record_dependencies(result["run_id"])["status"] == "complete"
    with StateStore(work / "state.sqlite3") as state:
        state.conn.execute("DELETE FROM export_commits WHERE run_id=? AND exporter='default'", (result["run_id"],))
        state.conn.commit()
        running = state.start_run("dependencies", "fixture.json")
    no_delivery = ApplicationService(config).record_dependencies(result["run_id"])
    assert no_delivery["status"] == "not_delivered" and no_delivery["edges"] == []
    assert no_delivery["requires_full_recompute"] is False and no_delivery["delivery"]["status"] == "not_published"
    # Verified observations may exist, but without a finished default export they are not delivered edges.
    assert no_delivery["records"][0]["status"] == "verified"
    in_progress = ApplicationService(config).record_dependencies(running)
    assert in_progress["status"] == "not_delivered" and in_progress["run_status"] == "running"
    assert in_progress["edges"] == [] and in_progress["requires_full_recompute"] is False


def _multi_task(folder):
    folder.mkdir()
    (folder / "a.json").write_text(json.dumps({"row": {"lot": "L-1", "n": 1}}), encoding="utf-8")
    (folder / "b.json").write_text(json.dumps({"row": {"lot": "L-2", "n": 2}}), encoding="utf-8")
    path = folder / "task.json"
    path.write_text(json.dumps({
        "config_version": 2, "project": {"name": "dependencies-multi", "workspace": "work", "root": "."},
        "source": {"kind": "file", "local_files": ["a.json", "b.json"]},
        "extract": {"mode": "json", "item_path": "$.row",
                    "fields": {"lot": "$.lot", "n": "$.n"}, "deduplicate_by": ["lot"], "enrich": False},
        "incremental": {"skip_unchanged": False},
        "crawl": {"max_depth": 0, "max_pages": 3, "concurrency": 1},
        "outputs": {"csv": True, "jsonl": True, "xlsx": False},
    }), encoding="utf-8")
    return path


def test_multi_record_report_order_matches_delivered_jsonl(tmp_path, monkeypatch):
    monkeypatch.setenv("OMNICRAWL_LOCAL_RESPONSE_OCCURRENCES", "1")
    folder = tmp_path / "multi"
    config = _multi_task(folder)
    result = ApplicationService(config).run()
    assert result["status"] == "succeeded"
    lines = (folder / "work" / "output" / "records.jsonl").read_text(encoding="utf-8").splitlines()
    delivered_ids = [json.loads(line)["record_id"] for line in lines if line.strip()]
    report = ApplicationService(config).record_dependencies(result["run_id"])
    assert report["status"] == "complete" and len(delivered_ids) == 2
    assert [item["record_id"] for item in report["records"]] == delivered_ids
    assert {edge["record_id"] for edge in report["edges"]} == set(delivered_ids)
    assert all(record["observation_count"] == 1 for record in report["records"])


def _partial_task(folder):
    folder.mkdir()
    (folder / "a.json").write_text(json.dumps({"row": {"lot": "LOT-007", "n": 29}}), encoding="utf-8")
    path = folder / "task.json"
    path.write_text(json.dumps({
        "config_version": 2, "project": {"name": "dependencies-partial", "workspace": "work", "root": "."},
        "source": {"kind": "file", "local_files": ["a.json", "missing.json"]},
        "extract": {"mode": "json", "item_path": "$.row",
                    "fields": {"lot": "$.lot", "n": "$.n"}, "deduplicate_by": ["lot"], "enrich": False},
        "incremental": {"skip_unchanged": False},
        "crawl": {"max_depth": 0, "max_pages": 3, "concurrency": 1},
        "outputs": {"csv": True, "jsonl": True, "xlsx": False},
    }), encoding="utf-8")
    return path


def test_partial_success_with_published_default_delivery_keeps_edges(tmp_path, monkeypatch):
    monkeypatch.setenv("OMNICRAWL_LOCAL_RESPONSE_OCCURRENCES", "1")
    folder = tmp_path / "partial"
    config = _partial_task(folder)
    result = ApplicationService(config).run()
    assert result["status"] == "partial_success" and result["records"] == 1
    report = ApplicationService(config).record_dependencies(result["run_id"])
    assert report["run_status"] == "partial_success"
    assert report["delivery"]["status"] == "published" and "jsonl" in report["delivery"]["file_keys"]
    # Strict read_verified_delivery / verified_rolling_delivery currently accepts only succeeded runs,
    # not partial_success, even when its default export commit succeeded.
    assert report["delivery"]["current_verified"] is False
    assert report["status"] == "complete" and report["edges_omitted_reason"] is None
    assert len(report["edges"]) == 1 and report["records"][0]["status"] == "verified"
    assert report["requires_full_recompute"] is False


def test_current_verified_reflects_rolling_files_after_next_publish(tmp_path, monkeypatch):
    monkeypatch.setenv("OMNICRAWL_LOCAL_RESPONSE_OCCURRENCES", "1")
    folder = tmp_path / "owned"
    config = _task(folder)
    first = ApplicationService(config).run()
    assert ApplicationService(config).record_dependencies(first["run_id"])["delivery"]["current_verified"] is True
    (folder / "a.json").write_text(json.dumps({"provider": "a", "row": {"lot": "LOT-007", "n": 30}}), encoding="utf-8")
    second = ApplicationService(config).run()
    assert second["status"] == "succeeded" and second["run_id"] != first["run_id"]
    old = ApplicationService(config).record_dependencies(first["run_id"])
    new = ApplicationService(config).record_dependencies(second["run_id"])
    assert old["delivery"]["status"] == "published" and old["delivery"]["current_verified"] is False
    assert new["delivery"]["status"] == "published" and new["delivery"]["current_verified"] is True




def test_dependency_index_is_persisted_and_matches_rebuild(tmp_path, monkeypatch):
    from omnicrawler.services.record_dependencies import persist_dependency_index
    from omnicrawler.state import StateStore

    monkeypatch.setenv("OMNICRAWL_LOCAL_RESPONSE_OCCURRENCES", "1")
    folder = tmp_path / "owned"
    config = _task(folder)
    result = ApplicationService(config).run()
    report = ApplicationService(config).record_dependencies(result["run_id"])
    index = report["dependency_index"]
    assert index["persisted_status"] == "succeeded"
    assert index["matches_rebuild"] is True
    assert index["rebuilt_sha256"] == index["persisted_sha256"]
    with StateStore(folder / "work" / "state.sqlite3") as state:
        state.conn.execute("DELETE FROM stage_checkpoints WHERE stage='dependency_index'")
        state.conn.commit()
    missing = ApplicationService(config).record_dependencies(result["run_id"])
    assert missing["dependency_index"]["matches_rebuild"] is False
    assert missing["dependency_index"]["persisted_sha256"] is None
    rebuilt = persist_dependency_index(folder / "work", result["run_id"], config=load_config(config))
    assert rebuilt["index_sha256"] == index["rebuilt_sha256"]
    assert ApplicationService(config).record_dependencies(result["run_id"])["dependency_index"]["matches_rebuild"] is True



def test_attachment_artifact_is_a_delivery_dependency_and_rebuild_detects_change(tmp_path, monkeypatch):
    from omnicrawler.core.config import load_config
    from omnicrawler.quality.delivery_privacy import delivery_privacy
    from omnicrawler.services.record_dependencies import persist_dependency_index
    from omnicrawler.state import StateStore

    monkeypatch.setenv("OMNICRAWL_LOCAL_RESPONSE_OCCURRENCES", "1")
    folder = tmp_path / "owned"
    config = _task(folder)
    result = ApplicationService(config).run()
    run_id = result["run_id"]
    with StateStore(folder / "work" / "state.sqlite3") as state:
        record_fp = state.conn.execute("SELECT request_fingerprint FROM records WHERE run_id=? LIMIT 1", (run_id,)).fetchone()[0]
        state.conn.execute(
            "INSERT INTO artifacts(run_id,request_fingerprint,source_url,local_path,content_type,size_bytes,sha256,created_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (run_id, record_fp, "http://127.0.0.1:8080/a.pdf?token=secret", "a.pdf",
             "application/pdf", 12, "a" * 64, "2026-12-19T00:00:00+00:00"),
        )
        state.conn.commit()
    report = ApplicationService(config).record_dependencies(run_id)
    graph = report["dependency_graph"]
    attachments = [node for node in graph["nodes"] if node["kind"] == "attachment"]
    assert len(attachments) == 1 and attachments[0]["sha256"] == "a" * 64
    assert "secret" not in attachments[0]["source_url"]
    assert any(edge["kind"] == "attachment_in_delivery" for edge in graph["edges"])
    assert any(edge["kind"] == "attachment_for_record_request" for edge in graph["edges"])
    assert report["dependency_index"]["matches_rebuild"] is False
    assert report["dependency_index"]["payload_digest_valid"] is True
    assert report["status"] == "complete" and report["requires_full_recompute"] is False
    persist_dependency_index(folder / "work", run_id, privacy=delivery_privacy(load_config(config)), config=load_config(config))
    assert ApplicationService(config).record_dependencies(run_id)["dependency_index"]["matches_rebuild"] is True



def test_projection_receipt_links_members_to_projection_and_delivery(tmp_path, monkeypatch):
    from omnicrawler.state import StateStore

    monkeypatch.setenv("OMNICRAWL_LOCAL_RESPONSE_OCCURRENCES", "1")
    folder = tmp_path / "owned"
    config = _task(folder)
    result = ApplicationService(config).run()
    record_id = _record_id(folder)
    with StateStore(folder / "work" / "state.sqlite3") as state:
        state.save_checkpoint(result["run_id"], "projected_records", "projection-source-a",
                              {"record_ids": [record_id], "producer_sha256": "b" * 64})
    report = ApplicationService(config).record_dependencies(result["run_id"])
    graph = report["dependency_graph"]
    projections = [node for node in graph["nodes"] if node["kind"] == "projection"]
    assert len(projections) == 1 and projections[0]["member_count"] == 1
    assert {edge["kind"] for edge in graph["edges"]} >= {"projection_member", "projection_in_delivery"}
    assert report["dependency_index"]["matches_rebuild"] is False



def test_column_revision_links_to_field_dependency(tmp_path, monkeypatch):
    from omnicrawler.state import StateStore

    monkeypatch.setenv("OMNICRAWL_LOCAL_RESPONSE_OCCURRENCES", "1")
    folder = tmp_path / "owned"
    config = _task(folder)
    result = ApplicationService(config).run()
    record_id = _record_id(folder)
    with StateStore(folder / "work" / "state.sqlite3") as state:
        state.conn.execute(
            "INSERT INTO column_revisions(revision_id,run_id,record_id,field_name,json_path,base_sha256,cell_sha256,token,reason_sha256,accepted_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("rev-1", result["run_id"], record_id, "n", "$.n", "a" * 64, "b" * 64,
             "token-1", "c" * 64, "2026-12-19T00:00:00+00:00"),
        )
        state.conn.commit()
    report = ApplicationService(config).record_dependencies(result["run_id"])
    graph = report["dependency_graph"]
    assert any(node["kind"] == "revision" and node["field_name"] == "n" for node in graph["nodes"])
    assert any(edge["kind"] == "revision_revises_field" for edge in graph["edges"])
    assert report["dependency_index"]["matches_rebuild"] is False



def test_tampered_dependency_index_payload_does_not_match_rebuild(tmp_path, monkeypatch):
    from omnicrawler.state import StateStore

    monkeypatch.setenv("OMNICRAWL_LOCAL_RESPONSE_OCCURRENCES", "1")
    folder = tmp_path / "owned"
    config = _task(folder)
    result = ApplicationService(config).run()
    run_id = result["run_id"]
    with StateStore(folder / "work" / "state.sqlite3") as state:
        row = state.checkpoint(run_id, "dependency_index", "graph_v1")
        payload = dict(row["payload"])
        payload["edges"] = []
        payload["dependency_graph"] = {"nodes": [], "edges": []}
        state.save_checkpoint(run_id, "dependency_index", "graph_v1", payload)
    index = ApplicationService(config).record_dependencies(run_id)["dependency_index"]
    assert index["matches_rebuild"] is False
    assert index["payload_digest_valid"] is False



def test_attachment_reused_run_receipt_is_in_graph(tmp_path, monkeypatch):
    from omnicrawler.core.models import CrawlRequest, FetchResult
    from omnicrawler.state import StateStore

    monkeypatch.setenv("OMNICRAWL_LOCAL_RESPONSE_OCCURRENCES", "1")
    folder = tmp_path / "owned"
    config = _task(folder)
    first = ApplicationService(config).run()
    ApplicationService(config).run()
    with StateStore(folder / "work" / "state.sqlite3") as state:
        second_run = state.latest_run()["run_id"]
    request = CrawlRequest("https://example.test/file.pdf")
    path = tmp_path / "file.pdf"
    path.write_bytes(b"pdf-bytes")
    result = FetchResult(request=request, final_url=request.url, status=200, headers={"content-type": "application/pdf"}, body=b"pdf-bytes", elapsed_seconds=0.01)
    with StateStore(folder / "work" / "state.sqlite3") as state:
        state.save_artifact(first["run_id"], result, path)
        state.save_artifact(second_run, result, path)
        assert state.conn.execute("SELECT count(*) FROM artifacts").fetchone()[0] == 1
        assert state.conn.execute("SELECT count(*) FROM artifact_run_receipts").fetchone()[0] == 1
        assert state.conn.execute("SELECT count(*) FROM run_artifacts WHERE run_id=?", (second_run,)).fetchone()[0] == 1
    report = ApplicationService(config).record_dependencies(second_run)
    assert any(node["kind"] == "attachment" for node in report["dependency_graph"]["nodes"])
    assert report["status"] == "incomplete" and report["requires_full_recompute"] is True
    assert any(item["reason"] == "attachment_without_matching_record_request" for item in report["unresolved_relations"])



def test_projection_graph_reads_real_record_ingress_receipt(tmp_path):
    from omnicrawler.core.config import load_config
    from omnicrawler.core.models import ExtractedRecord, ProjectedRecordRequest
    from omnicrawler.pipeline import Pipeline
    from omnicrawler.pipeline.record_ingress import accept_main_records

    folder = tmp_path / "owned"
    config = _task(folder)
    with Pipeline(load_config(config)) as pipe:
        run_id = pipe.state.start_run("dependencies", str(config))
        request = ProjectedRecordRequest("urn:example:projected", source_key="projection:one", record_keys=("one", "two"))
        rows = [ExtractedRecord(request.url, "page", {"slot": "one", "title": "accepted"}),
                ExtractedRecord(request.url, "page", {"slot": "two", "title": "accepted-two"})]
        assert accept_main_records(pipe, run_id, request, rows, processor="fixture",
                                   deduplicate_by=("slot",), mirror_projected=True,
                                   write_records=lambda *args: None) == 2
        report = ApplicationService(config).record_dependencies(run_id)
        projection = next(node for node in report["dependency_graph"]["nodes"] if node["kind"] == "projection")
        assert projection["member_count"] == 2
        assert sum(edge["kind"] == "projection_member" for edge in report["dependency_graph"]["edges"]) == 2
        grown = ProjectedRecordRequest("urn:example:projected", source_key="projection:one", record_keys=("one", "two", "three"))
        added = ExtractedRecord(grown.url, "page", {"slot": "three", "title": "accepted-three"})
        assert accept_main_records(pipe, run_id, grown, [rows[0], rows[1], added], processor="fixture",
                                   deduplicate_by=("slot",), mirror_projected=True,
                                   write_records=lambda *args: None) == 1
    report = ApplicationService(config).record_dependencies(run_id)
    projection = next(node for node in report["dependency_graph"]["nodes"] if node["kind"] == "projection")
    assert projection["member_count"] == 3
    assert sum(edge["kind"] == "projection_member" for edge in report["dependency_graph"]["edges"]) == 3



def test_record_deletion_tombstone_becomes_retraction_dependency(tmp_path, monkeypatch):
    from omnicrawler.state import StateStore

    monkeypatch.setenv("OMNICRAWL_LOCAL_RESPONSE_OCCURRENCES", "1")
    folder = tmp_path / "owned"
    config = _task(folder)
    result = ApplicationService(config).run()
    run_id = result["run_id"]
    with StateStore(folder / "work" / "state.sqlite3") as state:
        state.save_checkpoint(run_id, "record_deletion", "entity:tombstone",
                              {"record_type": "item", "identity": "L-1",
                               "source_url": "http://127.0.0.1/x?token=secret", "before_run": "previous"})
    report = ApplicationService(config).record_dependencies(run_id)
    nodes = report["dependency_graph"]["nodes"]
    retractions = [node for node in nodes if node["kind"] == "retraction"]
    assert len(retractions) == 1 and "secret" not in retractions[0]["source_url"]
    assert any(edge["kind"] == "retraction_in_delivery" for edge in report["dependency_graph"]["edges"])



def test_config_missing_and_composite_dedup_fail_closed(tmp_path, monkeypatch):
    from omnicrawler.services.record_dependencies import record_dependency_report

    monkeypatch.setenv("OMNICRAWL_LOCAL_RESPONSE_OCCURRENCES", "1")
    folder = tmp_path / "owned"
    config = _task(folder)
    result = ApplicationService(config).run()
    no_config = record_dependency_report(folder / "work", result["run_id"])
    assert no_config["status"] == "incomplete" and no_config["requires_full_recompute"] is True
    assert any(item["reason"] == "config_capabilities_unverified" for item in no_config["unresolved_relations"])
    raw = json.loads(config.read_text(encoding="utf-8"))
    raw["extract"]["deduplicate_by"] = ["lot", "n"]
    config.write_text(json.dumps(raw), encoding="utf-8")
    composite = ApplicationService(config).record_dependencies(result["run_id"])
    assert composite["status"] == "incomplete" and composite["requires_full_recompute"] is True
    assert any(item["reason"] == "deduplication_not_modeled" for item in composite["unresolved_relations"])
    assert not any(node["kind"] == "dedup_key" for node in composite["dependency_graph"]["nodes"])
