from __future__ import annotations

import json
import socket
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
import yaml

from omnicrawler.cli import main
from omnicrawler.core.config import AppConfig, load_config
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.getting_started import create_starter
from omnicrawler.services.run_revision_preview import preview_finished_impact


def test_closed_run_changes_choose_different_recompute_start_points(tmp_path: Path, capsys):
    path = create_starter(tmp_path)
    run = ApplicationService(path).run()["run_id"]
    base = load_config(path)

    def proposed(name, section, attr, value):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        data[section][attr] = value
        config_path = path.parent / f"{name}.yaml"
        config_path.write_text(yaml.safe_dump(data), encoding="utf-8")
        return load_config(config_path)

    changed_formats = proposed("format", "outputs", "xlsx", False)
    main(["plan", "-c", str(path), "--impact-run", run, "--compare", str(changed_formats.path)])
    report = json.loads(capsys.readouterr().out)
    assert report["start_from"] == "delivery"
    assert report["applied"] is False and report["network_requests"] == 0

    raw_fields = yaml.safe_load(path.read_text(encoding="utf-8"))["extract"]["fields"]
    raw_fields["price"] = {"path": "cost"}
    report = preview_finished_impact(base, proposed("field", "extract", "fields", raw_fields), run)
    assert report["start_from"] == "verify_source_before_projection"
    assert report["source_scope"] == {"distinct_seen": 1, "records_seen": 3, "scan_truncated": False}
    assert report["reuse_verified"] is False
    assert report["dependency_scope"]["auth_verified"] is False
    assert "<redacted>" not in json.dumps(report)

    report = preview_finished_impact(base, proposed("scope", "crawl", "max_pages", 2), run)
    assert report["start_from"] == "review_full_scope"
    with pytest.raises(ValueError, match="原任务不匹配"):
        preview_finished_impact(changed_formats, base, run)


def _finished_local(tmp_path: Path, *, sources: int = 1) -> tuple[AppConfig, AppConfig, str]:
    # All task inputs here are generated in the test's own workspace.
    path = create_starter(tmp_path)
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if sources > 1:
        for index in range(1, sources):
            other = path.parent / f"other-{index}.json"
            payload = {"items": [{"name": other.stem, "price": 3}]}
            other.write_text(json.dumps(payload), encoding="utf-8")
            raw["source"]["local_files"].append(other.name)
            raw["source"]["seeds"].append(other.as_uri())
        raw["updates"] = {"identity_fields": ["name"]}
        raw["crawl"]["max_pages"] = sources
        path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    run = ApplicationService(path).run()
    assert (run["status"], run["records"]) == ("succeeded", sources + 2)
    raw["extract"]["fields"]["price"] = {"path": "cost"}
    proposed = path.with_name("proposal.yaml")
    proposed.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return load_config(path), load_config(proposed), run["run_id"]


def _no_reuse(report: dict) -> None:
    assert report["reuse_verified"] is report["dependency_index_complete"] is report["applied"] is False
    assert report["network_requests"] == 0


def test_local_projection_counts_only_same_run_links_without_opening_sources(tmp_path: Path, capsys, monkeypatch):
    base, proposal, run = _finished_local(tmp_path, sources=2)
    # Historical edges only. Even an unavailable original is not a reason to claim reuse.
    for name in base.section("source")["local_files"]:
        (base.path.parent / name).rename(tmp_path / name)
    original_open = Path.open

    def guarded_open(path, *args, **kwargs):
        assert "raw" not in path.parts and path.name not in {"items.json", "other-1.json"}
        return original_open(path, *args, **kwargs)

    def forbidden(*args, **kwargs):
        raise AssertionError("read-only preview cannot perform work")

    monkeypatch.setattr(Path, "open", guarded_open)
    monkeypatch.setattr(ApplicationService, "run", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    main(["plan", "-c", str(base.path), "--impact-run", run, "--compare", str(proposal.path)])
    text = capsys.readouterr().out
    assert all(value not in text for value in (str(tmp_path), "other-1.json", "items.json", "file://"))
    report = json.loads(text)
    assert report["start_from"] == "verify_source_before_projection"
    assert report["source_scope"] == {"distinct_seen": 2, "records_seen": 4, "scan_truncated": False}
    assert report["local_request_links"] == "consistent_receipts"
    _no_reuse(report)


@pytest.mark.parametrize("damage", [
    pytest.param("UPDATE records SET request_fingerprint=''", id="blank-key"),
    pytest.param("UPDATE records SET source_url='file:///other.json'", id="record-source"),
    pytest.param("UPDATE records SET data_json=json_set(data_json,'$.price',json('false')) "
                 "WHERE json_extract(data_json,'$.price')=0", id="bool-not-zero"),
    pytest.param("DELETE FROM records WHERE rowid=(SELECT min(rowid) FROM records)", id="dropped-row"),
    pytest.param("UPDATE runs SET summary_json=json_set(summary_json,'$.run_id','unrelated')",
                 id="wrong-finished-run"),
    pytest.param("UPDATE stage_checkpoints SET payload_json='{\"config_sha256\":\"unrelated\",'||substr(payload_json,2) "
                 "WHERE stage='setup'", id="ambiguous-setup"),
    pytest.param("DELETE FROM responses", id="missing-response"),
    pytest.param("UPDATE responses SET size_bytes=0", id="empty-body"),
    pytest.param("UPDATE responses SET status_code=304", id="not-a-fresh-body"),
    pytest.param("UPDATE responses SET content_sha256=lower(hex(zeroblob(32)))", id="different-digest"),
    pytest.param("UPDATE responses SET final_url='file:///unrelated.json'", id="different-final-url"),
    pytest.param("INSERT INTO responses(run_id,request_fingerprint,url,final_url,status_code,content_type,"
                 "size_bytes,content_sha256,changed,fetched_at) SELECT run_id,request_fingerprint,url,final_url,"
                 "status_code,content_type,size_bytes,content_sha256,changed,fetched_at FROM responses",
                 id="duplicate-response"),
    pytest.param("UPDATE stage_checkpoints SET status='failed' WHERE stage='fetch'", id="failed-fetch"),
    pytest.param("UPDATE stage_checkpoints SET payload_json=json_set(payload_json,'$.status',404) "
                 "WHERE stage='fetch'", id="fetch-receipt"),
    pytest.param("DELETE FROM stage_checkpoints WHERE stage='record_observation'", id="missing-observation"),
    pytest.param("UPDATE stage_checkpoints SET payload_json='{\"records\":[],'||substr(payload_json,2) "
                 "WHERE stage='record_observation'", id="duplicate-json-member"),
    pytest.param("UPDATE stage_checkpoints SET payload_json=json_set(payload_json,'$.records[0].source_url',"
                 "'file:///other.json') WHERE stage='record_observation'", id="unrelated-row"),
    pytest.param("UPDATE stage_checkpoints SET payload_json=payload_json||printf('%1048576s','') "
                 "WHERE stage='record_observation'", id="receipt-byte-limit"),
    pytest.param("WITH RECURSIVE nums(x) AS (VALUES(1) UNION ALL SELECT x+1 FROM nums WHERE x<9998) "
                 "INSERT INTO records SELECT 'extra-'||x,run_id,request_fingerprint,source_url,record_type,"
                 "data_json,evidence_json,created_at FROM (SELECT * FROM records LIMIT 1),nums", id="scan-limit"),
])
def test_uncertain_local_projection_requires_scope_review(tmp_path: Path, damage: str) -> None:
    base, proposal, run = _finished_local(tmp_path)
    with closing(sqlite3.connect(base.workspace / "state.sqlite3")) as db, db:
        db.execute(damage)
        assert db.total_changes > 0
    report = preview_finished_impact(base, proposal, run)
    assert report["start_from"] == "review_full_scope"
    assert report["local_request_links"] == "review_required"
    assert report["source_scope"]["scan_truncated"] is ("RECURSIVE" in damage)
    _no_reuse(report)


def test_sibling_task_receipts_cannot_fill_a_gap(tmp_path: Path) -> None:
    base, proposal, run = _finished_local(tmp_path)
    raw = yaml.safe_load(base.path.read_text(encoding="utf-8"))
    raw["project"]["task_id"] = "different-task"
    sibling = base.path.with_name("other.yaml")
    sibling.write_text(yaml.safe_dump(raw), encoding="utf-8")
    other = ApplicationService(sibling).run()
    assert other["status"] == "succeeded"
    with closing(sqlite3.connect(base.workspace / "state.sqlite3")) as db, db:
        assert db.execute("SELECT count(DISTINCT request_fingerprint),count(*) FROM responses").fetchone() == (1, 2)
        # Keep the old count: only the sibling task still owns a matching observation.
        db.execute("UPDATE stage_checkpoints SET idempotency_key=lower(hex(zeroblob(32))) "
                   "WHERE run_id=? AND stage='record_observation'", (run,))
        assert db.total_changes == 1
    report = preview_finished_impact(base, proposal, run)
    assert report["start_from"] == "review_full_scope"
    _no_reuse(report)


def test_finished_impact_reports_cost_interval_and_refuses_scope_extrapolation(tmp_path: Path) -> None:
    path = create_starter(tmp_path)
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    raw["http"] = {"headers": {"X-Klive": "baseline"}}
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    run = ApplicationService(path).run()["run_id"]
    base = load_config(path)

    changed = yaml.safe_load(path.read_text(encoding="utf-8"))
    changed["http"]["headers"]["X-Klive"] = "changed"
    proposal_path = path.with_name("http-change.yaml")
    proposal_path.write_text(yaml.safe_dump(changed), encoding="utf-8")
    report = preview_finished_impact(base, load_config(proposal_path), run)
    assert report["start_from"] == "review_full_scope"
    estimate = report["cost_estimate"]
    assert estimate["same_scope_assumed"] is True and estimate["scope_changed"] is False
    assert estimate["sample_count"] >= 1 and estimate["verified"] is False
    seconds = estimate["seconds"]
    assert seconds["low"] <= seconds["estimate"] <= seconds["high"]
    with closing(sqlite3.connect(base.workspace / "state.sqlite3")) as db:
        observed = db.execute("SELECT COUNT(*) FROM responses WHERE run_id=?", (run,)).fetchone()[0]
    assert estimate["requests"] == {"low": observed, "high": observed}

    scoped = yaml.safe_load(path.read_text(encoding="utf-8"))
    scoped["crawl"]["max_pages"] = 2
    scope_path = path.with_name("scope-change.yaml")
    scope_path.write_text(yaml.safe_dump(scoped), encoding="utf-8")
    scope_estimate = preview_finished_impact(base, load_config(scope_path), run)["cost_estimate"]
    assert scope_estimate["scope_changed"] is True
    assert scope_estimate["requests"] == {"low": None, "high": None}
    assert scope_estimate["seconds"]["estimate"] is None

    with closing(sqlite3.connect(base.workspace / "state.sqlite3")) as db, db:
        db.execute("DELETE FROM responses WHERE run_id=?", (run,))
    no_sample = preview_finished_impact(base, load_config(proposal_path), run)["cost_estimate"]
    assert no_sample["sample_count"] == 0 and no_sample["seconds"]["estimate"] is None



def test_local_link_inspection_stays_in_preview_snapshot(tmp_path: Path, monkeypatch) -> None:
    base, proposal, run = _finished_local(tmp_path)
    connect = sqlite3.connect
    writes: list[int] = []

    class PreviewConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if not writes and "FROM responses" in sql:
                assert self.in_transaction
                with closing(connect(base.workspace / "state.sqlite3", timeout=1)) as writer, writer:
                    assert writer.execute("PRAGMA journal_mode").fetchone() == ("wal",)
                    writer.execute("DELETE FROM responses WHERE run_id=?", (run,))
                    writes.append(writer.total_changes)
            return super().execute(sql, *args, **kwargs)

    def reader(database, **kwargs):
        assert database.endswith("?mode=ro")
        return connect(database, factory=PreviewConnection, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", reader)
    first = preview_finished_impact(base, proposal, run)
    assert writes == [1] and first["start_from"] == "verify_source_before_projection"
    second = preview_finished_impact(base, proposal, run)
    assert second["start_from"] == "review_full_scope"
    _no_reuse(first)
    _no_reuse(second)


def test_inferred_identity_change_remains_manual(tmp_path: Path) -> None:
    base, proposal, run = _finished_local(tmp_path)
    proposal.section("extract")["fields"]["name"] = {"path": "label"}
    report = preview_finished_impact(base, proposal, run)
    assert report["start_from"] == "review_full_scope"
    _no_reuse(report)


def test_projection_edges_are_local_only(tmp_path: Path) -> None:
    from omnicrawler.templates.capture import config_digest

    base, proposal, run = _finished_local(tmp_path)
    # Simulate a historical non-file receipt without any real remote task or request.
    for task in (base, proposal):
        task.raw["source"] = {"kind": "rest", "seeds": ["https://example.invalid/"]}
    with closing(sqlite3.connect(base.workspace / "state.sqlite3")) as db, db:
        db.execute("UPDATE stage_checkpoints SET payload_json=json_set(payload_json,'$.config_sha256',?) "
                   "WHERE stage='setup'", (config_digest(base),))
        db.execute("DELETE FROM responses")
    report = preview_finished_impact(base, proposal, run)
    assert report["start_from"] == "verify_source_before_projection"
    assert "local_request_links" not in report
    _no_reuse(report)


def test_local_consistent_but_incomplete_page_does_not_erase_finished_counts(tmp_path: Path) -> None:
    base, proposal, run = _finished_local(tmp_path)
    with closing(sqlite3.connect(base.workspace / "state.sqlite3")) as db, db:
        db.execute("DELETE FROM records WHERE json_extract(data_json,'$.price')=0")
        db.execute("UPDATE stage_checkpoints SET payload_json=json_remove(payload_json,'$.records[0]') "
                   "WHERE stage='record_observation'")
        assert db.total_changes == 2
    report = preview_finished_impact(base, proposal, run)
    assert report["source_scope"]["records_seen"] == 2
    assert report["start_from"] == "review_full_scope"
    _no_reuse(report)


@pytest.mark.parametrize("count", [8, 9])
def test_local_file_receipt_budget_is_all_or_review(tmp_path: Path, count: int) -> None:
    base, proposal, run = _finished_local(tmp_path, sources=count)
    report = preview_finished_impact(base, proposal, run)
    assert report["source_scope"]["distinct_seen"] == count
    assert report["start_from"] == ("verify_source_before_projection" if count == 8 else "review_full_scope")
    _no_reuse(report)


def test_switch_to_implicit_projection_is_not_a_known_non_key_edit(tmp_path: Path) -> None:
    base, proposal, run = _finished_local(tmp_path)
    proposal.section("extract")["fields"] = {}
    report = preview_finished_impact(base, proposal, run)
    assert report["start_from"] == "review_full_scope"
    _no_reuse(report)


def test_same_project_proposal_cannot_rebind_relative_input(tmp_path: Path) -> None:
    path = create_starter(tmp_path)
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    raw["project"]["root"] = str(path.parent)
    raw["source"] = {"kind": "file", "local_files": ["items.json"]}
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    run = ApplicationService(path).run()
    assert run["status"] == "succeeded"
    raw["extract"]["fields"]["price"] = {"path": "cost"}
    shadow = tmp_path / "elsewhere"
    shadow.mkdir()
    (shadow / "items.json").write_text('{"items":[{"name":"wrong file"}]}', encoding="utf-8")
    proposal = shadow / "candidate.yaml"
    proposal.write_text(yaml.safe_dump(raw), encoding="utf-8")
    base, other = load_config(path), load_config(proposal)
    assert base.root == other.root and base.workspace == other.workspace
    report = preview_finished_impact(base, other, run["run_id"])
    assert report["start_from"] == "review_full_scope"
    _no_reuse(report)


@pytest.mark.parametrize(("value", "sources", "eligible"), [
    ("  ", 1, False), ({}, 1, False), ("  ", 2, False), ({}, 2, False), (0, 1, True), (False, 2, True),
])
def test_matching_receipts_still_need_unambiguous_identity(tmp_path: Path, value, sources: int, eligible: bool) -> None:
    base, proposal, run = _finished_local(tmp_path, sources=sources)
    with closing(sqlite3.connect(base.workspace / "state.sqlite3")) as db, db:
        key, = db.execute("SELECT request_fingerprint FROM records WHERE json_extract(data_json,'$.price')=0").fetchone()
        db.execute("UPDATE records SET data_json=json_set(data_json,'$.name',json(?)) "
                   "WHERE json_extract(data_json,'$.price')=0", (json.dumps(value),))
        db.execute("UPDATE stage_checkpoints SET payload_json=json_set(payload_json,'$.records[0].data.name',json(?)) "
                   "WHERE stage='record_observation' AND idempotency_key=?", (json.dumps(value), key))
        assert db.total_changes == 2
    report = preview_finished_impact(base, proposal, run)
    assert report["start_from"] == ("verify_source_before_projection" if eligible else "review_full_scope")
    _no_reuse(report)


@pytest.mark.parametrize("option", ["deduplicate_by", "unique_by", "enrich"])
def test_extra_extraction_dependencies_require_full_review(tmp_path: Path, option: str) -> None:
    from omnicrawler.templates.capture import config_digest

    base, proposal, run = _finished_local(tmp_path)
    for task in (base, proposal):
        task.section("extract")[option] = ["price"]
    with closing(sqlite3.connect(base.workspace / "state.sqlite3")) as db, db:
        db.execute("UPDATE stage_checkpoints SET payload_json=json_set(payload_json,'$.config_sha256',?) "
                   "WHERE stage='setup'", (config_digest(base),))
    report = preview_finished_impact(base, proposal, run)
    assert report["start_from"] == "review_full_scope"
    _no_reuse(report)
