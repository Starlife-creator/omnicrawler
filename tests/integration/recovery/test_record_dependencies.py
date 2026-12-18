"""K17 read-only dependency report: honest edges and explicit missing-edge scope."""
from __future__ import annotations

import hashlib
import json

import pytest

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
    after = {p.name: (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
             for p in work.iterdir() if p.is_file() and p.name.startswith("state.sqlite3")}
    assert after == before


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
    assert report["recompute_scope"] == {"task_key": report["task_key"]}
    assert report["task_key"] is not None


def test_unknown_run_is_refused(tmp_path, monkeypatch):
    monkeypatch.delenv("OMNICRAWL_LOCAL_RESPONSE_OCCURRENCES", raising=False)
    folder = tmp_path / "owned"
    config = _task(folder)
    ApplicationService(config).run()
    with pytest.raises(ValueError, match="运行不存在"):
        ApplicationService(config).record_dependencies("0" * 32)

