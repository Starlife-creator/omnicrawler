"""Compare only declared, independent local evidence. No new discovery or writeback."""

from __future__ import annotations

import hashlib
import io
import json
import sqlite3
from contextlib import closing, redirect_stdout
from pathlib import Path
from typing import Any

import pytest

from omnicrawler.cli import main
from omnicrawler.services.application_service import ApplicationService


def _row(origin: str, group: str, member: str, participation: str = "included") -> dict[str, Any]:
    return {
        "scope_key": "private-event", "period_key": "2026", "entity_grain": "exhibitor",
        "lineage_key": origin, "group_key": group, "member_key": member, "participation": participation,
    }


def _pair() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    primary = [_row("roster", "A", "one"), _row("roster", "A", "two")]
    reference = [
        _row("association", "A", "one"), _row("association", "B", "private-three"),
        _row("association", "B", "private-three"), _row("association", "C", "", "excluded"),
        _row("association", "D", "four", "unknown"), _row("association", "E", "five", "excluded"),
        _row("association", "F", "one"),
    ]
    return primary, reference


def _run(tmp: Path, primary: list[dict[str, Any]], reference: list[dict[str, Any]],
         *, repeated_key: bool = False) -> str:
    config = tmp / "task.yaml"
    files = ["primary.json", "reference.json"]
    config.write_text(json.dumps({
        "project": {"name": "lists", "task_id": "review-lists", "workspace": "work"},
        "source": {"kind": "file", "local_files": files},
        "crawl": {"max_pages": 2, "concurrency": 1, "max_depth": 0},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": {}},
        "incremental": {"archive_raw": True},
        "outputs": {"jsonl": True, "csv": False, "xlsx": False},
    }), encoding="utf-8")
    for name, rows in zip(files, (primary, reference), strict=True):
        text = json.dumps(rows)
        if repeated_key and name == files[1]:
            text = text.replace('"group_key": "B"', '"group_key":"A","group_key":"B"', 1)
        (tmp / name).write_text(text, encoding="utf-8")
    result = ApplicationService(config).run()
    assert result["status"] == "succeeded"
    return result["run_id"]


def _report(tmp: Path, run: str, *extra: str) -> dict[str, Any]:
    args = ["recovery", "-c", str(tmp / "task.yaml"), "coverage"]
    if run:
        args += ["--run-id", run]
    with redirect_stdout(io.StringIO()) as out:
        main([*args, *extra])
    return json.loads(out.getvalue())


def _snapshot(tmp: Path) -> dict[str, str]:
    return {p.relative_to(tmp).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in tmp.rglob("*") if p.is_file()}


_CHECK = ("--independent-lists", "1", "2")


def test_group_review_with_exhausted_links_and_changed_inputs(tmp_path: Path) -> None:
    run = _run(tmp_path, *_pair())
    default = _report(tmp_path, run)
    assert default["site_coverage"] == "unknown"
    assert default["observed_traversal"] == "observed_paths_exhausted"
    assert default["known_discovery_gaps"] == 0
    assert "group_check" not in default
    (tmp_path / "primary.json").rename(tmp_path / "moved.json")
    (tmp_path / "reference.json").write_text("[]", encoding="utf-8")
    before = _snapshot(tmp_path)
    report = _report(tmp_path, run, *_CHECK)
    check = report.pop("group_check")
    assert report == default and _snapshot(tmp_path) == before
    assert check["status"] == "pending_review"
    assert check["independence"] == "declared_only"
    assert [item["reference_row"] for item in check["groups"] if item["state"] == "pending"] == [2]
    assert [item["reference_row"] for item in check["groups"] if item["state"] == "unknown"] == [4, 5, 6, 7]
    assert check["groups"][-1]["reason"] == "membership_elsewhere"
    assert check["primary"] == 1 and check["reference"] == 2 and not check["truncated"]
    serial = json.dumps(check)
    assert all(token not in serial for token in ("private-", "association", "roster", "file:", ".json", "exhibitor"))
    assert _report(tmp_path, run, *_CHECK)["group_check"] == check


def test_role_order_follows_declaration_not_response_order(tmp_path: Path) -> None:
    primary, reference = _pair()
    run = _run(tmp_path, reference, primary)
    report = _report(tmp_path, run, "--independent-lists", "2", "1")
    assert report["group_check"]["groups"][0]["reference_row"] == 2
    assert report["group_check"]["status"] == "pending_review"
    reverse = _report(tmp_path, run, *_CHECK)
    assert reverse["group_check"]["status"] == "no_group_signal"
    assert reverse["group_check"]["groups"] == []


@pytest.mark.parametrize(("key", "value"), [
    ("scope_key", "elsewhere"), ("period_key", "2025"), ("entity_grain", "booth"),
    ("lineage_key", "roster"), ("lineage_key", ""), ("member_key", None), ("member_key", 1),
    ("member_key", True), ("member_key", " A "), ("group_key", " "), ("participation", "archived"),
])
def test_unknown_on_invalid_or_mixed_evidence(tmp_path: Path, key: str, value: Any) -> None:
    primary, reference = _pair()
    for item in reference if key == "lineage_key" else reference[1:3]:
        item[key] = value
    run = _run(tmp_path, primary, reference)
    report = _report(tmp_path, run, *_CHECK)
    assert report["group_check"]["status"] == "unknown"
    assert report["group_check"]["groups"] == [] and report["site_coverage"] == "unknown"


@pytest.mark.parametrize("problem", ["inactive", "conflict", "elsewhere", "already_seen", "unconfirmed"])
def test_no_promoted_member_or_group(tmp_path: Path, problem: str) -> None:
    primary, reference = _pair()
    if problem == "inactive":
        primary.append(_row("roster", "B", "private-three", "excluded"))
    if problem == "conflict":
        reference[2]["participation"] = "excluded"
    if problem == "elsewhere":
        primary.append(_row("roster", "A", "private-three"))
    if problem == "already_seen":
        primary.append(_row("roster", "B", "six"))
    if problem == "unconfirmed":
        primary.append(_row("roster", "B", "six", "unknown"))
    run = _run(tmp_path, primary, reference)
    result = _report(tmp_path, run, *_CHECK)["group_check"]
    assert result["status"] == "unknown"
    assert all(item["state"] == "unknown" for item in result["groups"])


@pytest.mark.parametrize("problem", ["config", "archive", "order", "missing", "version", "receipt", "duplicate_key"])
def test_invalid_or_missing_proof_does_not_fall_back_to_live_files(tmp_path: Path, problem: str) -> None:
    run = _run(tmp_path, *_pair(), repeated_key=problem == "duplicate_key")
    if problem == "config":
        path = tmp_path / "task.yaml"
        path.write_text(path.read_text(encoding="utf-8").replace('"max_pages": 2', '"max_pages": 3'), encoding="utf-8")
    with closing(sqlite3.connect(tmp_path / "work" / "state.sqlite3")) as db, db:
        fingerprint, archive = db.execute(
            "SELECT request_fingerprint, raw_path FROM responses WHERE run_id=? AND url LIKE '%reference.json'",
            (run,),
        ).fetchone()
        if problem == "archive":
            Path(archive).write_text("[]", encoding="utf-8")
        if problem == "receipt":
            db.execute("UPDATE responses SET status_code=304 WHERE request_fingerprint=?", (fingerprint,))
        sql = "WHERE run_id=? AND stage='record_observation' AND idempotency_key=?"
        args = run, fingerprint
        if problem == "missing":
            db.execute("DELETE FROM stage_checkpoints " + sql, args)
        if problem in {"order", "version"}:
            data = json.loads(db.execute("SELECT payload_json FROM stage_checkpoints " + sql, args).fetchone()[0])
            if problem == "order":
                data["records"].reverse()
            else:
                data["content_sha256"] = "0" * 64
            db.execute("UPDATE stage_checkpoints SET payload_json=? " + sql, (json.dumps(data), *args))
    check = _report(tmp_path, run, *_CHECK)["group_check"]
    assert check["status"] == "unknown" and not check["groups"]


@pytest.mark.parametrize("args", [(), ("1", "1"), ("0", "2"), ("1", "3")])
def test_reject_missing_run_and_ambiguous_selection(tmp_path: Path, args: tuple[str, ...]) -> None:
    run = _run(tmp_path, *_pair())
    with pytest.raises(SystemExit) as exc:
        _report(tmp_path, run if args else "", "--independent-lists", *(args or ("1", "2")))
    assert exc.value.code != 0


def test_truncation_cannot_hide_a_decisive_link(tmp_path: Path) -> None:
    primary, reference = _pair()
    rows = reference[:1] + [
        _row("association", f"empty-{i}", "", "excluded") for i in range(100)
    ] + [_row("association", "B", "six")]
    run = _run(tmp_path, primary, rows)
    check = _report(tmp_path, run, *_CHECK)["group_check"]
    assert check["status"] == "pending_review" and check["truncated"] and len(check["groups"]) == 100
    assert check["groups"][0] == {"state": "pending", "reference_row": 102, "reason": "group_not_observed"}
    assert [g["reference_row"] for g in check["groups"][1:]] == list(range(2, 101))


def test_group_links_point_at_the_decisive_rows(tmp_path: Path) -> None:
    primary, reference = _pair()
    primary.append(_row("roster", "E", "five", "unknown"))
    rows = reference[:1] + [
        _row("association", "B", "one"), _row("association", "C", "six"),
        _row("association", "B", "three"), _row("association", "D", "seven"),
        _row("association", "D", "eight", "unknown"), _row("association", "E", "five"),
    ]
    run = _run(tmp_path, primary, rows)
    groups = _report(tmp_path, run, *_CHECK)["group_check"]["groups"]
    assert [(item["reference_row"], item["reason"]) for item in groups] == [
        (3, "group_not_observed"), (4, "group_not_observed"), (6, "participation_unresolved"),
        (7, "primary_unresolved"),
    ]
    assert groups[-1]["primary_row"] == 3


@pytest.mark.parametrize("issue", ["task", "run", "config_hash", "scope_hash", "different_version", "no_anchor"])
def test_receipts_must_belong_to_a_common_observed_task(tmp_path: Path, issue: str) -> None:
    primary, reference = _pair()
    if issue == "no_anchor":
        reference[0]["member_key"] = "other"
    run = _run(tmp_path, primary, reference)
    with closing(sqlite3.connect(tmp_path / "work" / "state.sqlite3")) as db, db:
        if issue == "task":
            db.execute("UPDATE run_identities SET task_key='id:other' WHERE run_id=?", (run,))
        if issue == "run":
            db.execute("UPDATE runs SET status='paused',finished_at=NULL WHERE run_id=?", (run,))
        if issue in {"config_hash", "scope_hash"}:
            name = "$.config_sha256" if issue == "config_hash" else "$.comparison_scope"
            db.execute("UPDATE stage_checkpoints SET payload_json=json_remove(payload_json,?) "
                       "WHERE stage='setup' AND run_id=?", (name, run))
        if issue == "different_version":
            db.execute("UPDATE responses SET content_sha256=? WHERE run_id=? AND url LIKE '%reference.json'",
                       ("f" * 64, run))
    check = _report(tmp_path, run, *_CHECK)["group_check"]
    assert check["status"] == "unknown" and not check["groups"]


def test_newer_run_cannot_backfill_a_missing_original_receipt(tmp_path: Path) -> None:
    primary, reference = _pair()
    earlier = _run(tmp_path, primary, reference)
    reference.append(_row("association", "C", "six"))
    later = _run(tmp_path, primary, reference)
    assert earlier != later
    with closing(sqlite3.connect(tmp_path / "work" / "state.sqlite3")) as db, db:
        db.execute("DELETE FROM stage_checkpoints WHERE run_id=? AND stage='record_observation'", (earlier,))
    check = _report(tmp_path, earlier, *_CHECK)["group_check"]
    assert check["status"] == "unknown" and not check["groups"]
