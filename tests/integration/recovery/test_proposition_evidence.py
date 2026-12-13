"""Finite universal checks compare existing archives, never live channel state."""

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

_CHECK = ("--check-all", "1", "2")
_ROW = dict[str, Any]


def _context(channel: str) -> _ROW:
    return {"subject_key": "private-sku", "variant_key": "size-42", "region_key": "local-zone",
            "method_key": "ready.v1", "channel_key": channel}


def _claim(channel: str, **edits: Any) -> _ROW:
    return {**_context(channel), "quantifier": "all", "window_start": "2020-01-02T00:00:00Z",
            "as_of": "2020-01-02T12:00:00Z", "expected_value": "inactive",
            "counterexample_value": "ready", **edits}


def _fact(channel: str, value: str = "ready", **edits: Any) -> _ROW:
    return {**_context(channel), "lineage_key": "archive-" + channel, "observed_at": "2020-01-02T10:00:00Z",
            "valid_until": "2020-01-02T14:00:00Z", "review": "verified", "value": value, **edits}


def _run(tmp: Path, claims: list[_ROW], facts: list[_ROW], *, duplicate: bool = False) -> str:
    config = tmp / "task.yaml"
    files = ["claims.json", "readings.json"]
    config.write_text(json.dumps({
        "project": {"name": "proposition", "task_id": "review-condition", "workspace": "work"},
        "source": {"kind": "file", "local_files": files},
        "crawl": {"max_pages": 2, "max_depth": 0, "concurrency": 1},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": {}},
        "incremental": {"archive_raw": True}, "outputs": {"jsonl": True, "csv": False, "xlsx": False},
    }), encoding="utf-8")
    for name, rows in zip(files, (claims, facts), strict=True):
        text = json.dumps(rows)
        if duplicate and name == files[1]:
            text = text.replace('"value": "ready"', '"value": "inactive", "value": "ready"', 1)
        (tmp / name).write_text(text, encoding="utf-8")
    result = ApplicationService(config).run()
    assert result["status"] == "succeeded"
    return result["run_id"]


def _read(tmp: Path, run: str, *options: str) -> _ROW:
    args = ["recovery", "-c", str(tmp / "task.yaml"), "coverage"]
    with redirect_stdout(io.StringIO()) as out:
        main([*args, *(["--run-id", run] if run else []), *options])
    return json.loads(out.getvalue())


def _snapshot(tmp: Path) -> dict[str, str]:
    return {p.relative_to(tmp).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in tmp.rglob("*") if p.is_file()}


def test_specific_witness_survives_replica_and_unreachable_channel(tmp_path: Path) -> None:
    claims = [_claim(c) for c in "abc"]
    facts = [_fact("a", "inactive"), _fact("b", variant_key="size-43"), _fact("b", region_key="elsewhere"),
             _fact("b", valid_until=claims[0]["as_of"]), _fact("c", "", review="unavailable"),
             _fact("b"), _fact("b")]
    run = _run(tmp_path, claims, facts)
    plain = _read(tmp_path, run)
    assert plain["site_coverage"] == "unknown" and "proposition_check" not in plain
    (tmp_path / "claims.json").rename(tmp_path / "moved.json")
    (tmp_path / "readings.json").write_text("[]", encoding="utf-8")
    before = _snapshot(tmp_path)
    report = _read(tmp_path, run, *_CHECK)
    check = report.pop("proposition_check")
    assert report == plain and _snapshot(tmp_path) == before
    assert check["status"] == "refuted"
    assert check["channels"] == [
        {"claim_row": 1, "reason": "agreement", "observation_rows": [1]},
        {"claim_row": 2, "reason": "counterexample", "observation_rows": [6]},
        {"claim_row": 3, "reason": "inconclusive", "observation_rows": [5]},
    ]
    assert check["scope"] == "listed_channels_at_as_of" and check["source_review"] == "declared_only"
    assert _read(tmp_path, run, *_CHECK)["proposition_check"] == check
    assert not any(token in json.dumps(check) for token in (
        "private-", "size-42", "inactive", "ready", "2020-", "archive-", ".json", "file:"))
    assert _read(tmp_path, run, "--check-all", "2", "1")["proposition_check"]["status"] == "unresolved"


@pytest.mark.parametrize(("field", "value"), [
    ("method_key", "ready.v2"), ("variant_key", "size-43"), ("subject_key", "other"), ("region_key", "different"),
    ("channel_key", "other"), ("review", "unverified"), ("value", "preorder"), ("value", True),
    ("value", 1), ("value", None), ("value", " ready"), ("lineage_key", "unknown"),
    ("observed_at", "2020-01-02T12:00:01Z"), ("observed_at", "2020-01-01T23:59:59Z"),
    ("valid_until", "2020-01-02T12:00:00Z"), ("valid_until", "2020-01-02T09:59:59Z"),
    ("valid_until", "2020-01-02T12:00:01"), ("valid_until", "2020-02-30T12:00:00Z"),
])
def test_no_match_is_not_support(tmp_path: Path, field: str, value: Any) -> None:
    row = _fact("b")
    row[field] = value
    run = _run(tmp_path, [_claim("a"), _claim("b")], [_fact("a", "inactive"), row])
    assert _read(tmp_path, run, *_CHECK)["proposition_check"]["status"] == "unresolved"


@pytest.mark.parametrize(("edit", "value"), [
    ("quantifier", "some"), ("channel_key", "a"), ("channel_key", "A"), ("channel_key", "a "),
    ("expected_value", "ready"), ("as_of", "2999-01-01T00:00:00Z"), ("method_key", "wrong"),
    ("window_start", "2020-01-03T00:00:00Z"), ("counterexample_value", "different"),
])
def test_cannot_mix_propositions_or_duplicate_channels(tmp_path: Path, edit: str, value: str) -> None:
    claims = [_claim("a"), _claim("b")]
    for claim in claims if edit in {"window_start", "as_of", "expected_value"} else claims[1:]:
        claim[edit] = value
    run = _run(tmp_path, claims, [_fact("a")])
    check = _read(tmp_path, run, *_CHECK)["proposition_check"]
    assert check["status"] == "unresolved" and not check["channels"]


@pytest.mark.parametrize("same_origin", [True, False])
@pytest.mark.parametrize("other_refutes", [True, False])
def test_conflicts_do_not_hide_an_unrelated_refutation(tmp_path: Path, same_origin: bool, other_refutes: bool) -> None:
    rows = [_fact("a"), _fact("a", "inactive", lineage_key="archive-a" if same_origin else "another")]
    if other_refutes:
        rows.append(_fact("b"))
    run = _run(tmp_path, [_claim("a"), _claim("b")], rows)
    check = _read(tmp_path, run, *_CHECK)["proposition_check"]
    assert check["status"] == ("refuted" if other_refutes else "conflict")
    assert check["channels"][0] == {"reason": "conflict", "observation_rows": [1, 2], "claim_row": 1}


@pytest.mark.parametrize("case", ["missing", "mirror", "review", "only_duplicates", "all", "inactive_plus_unknown"])
def test_only_fully_supported_explicit_list(tmp_path: Path, case: str) -> None:
    rows = [_fact("a", "inactive", observed_at=_claim("a")["window_start"])]
    if case == "only_duplicates":
        rows.append(rows[0])
    if case == "mirror":
        rows.append(_fact("b", "inactive", lineage_key="archive-a"))
    if case == "review":
        rows.append(_fact("b", "inactive", review="unverified"))
    if case in {"all", "inactive_plus_unknown"}:
        rows.append(_fact("b", "inactive", observed_at=_claim("a")["as_of"]))
    if case == "inactive_plus_unknown":
        rows.append(_fact("b", "preorder"))
    run = _run(tmp_path, rows, [_claim("a"), _claim("b")])
    check = _read(tmp_path, run, "--check-all", "2", "1")["proposition_check"]
    assert check["status"] == ("supported_in_list" if case == "all" else "unresolved")
    assert check["claims"] == 2 and check["observations"] == 1


def test_unseen_true_witness_after_many_duplicates_is_not_truncated(tmp_path: Path) -> None:
    rows = [_fact("a", "inactive")] * 120 + [_fact("b")]
    run = _run(tmp_path, [_claim("a"), _claim("b")], rows)
    check = _read(tmp_path, run, *_CHECK)["proposition_check"]
    assert check["status"] == "refuted" and check["channels"][1]["observation_rows"] == [121]


@pytest.mark.parametrize("problem", ["empty", "too_many", "duplicate", "inactive", "digest", "observation",
                                     "setup", "task", "run"])
def test_untrusted_or_missing_inputs_never_decide(tmp_path: Path, problem: str) -> None:
    claims = [_claim("a")]
    if problem == "empty":
        claims = []
    if problem == "too_many":
        claims += [_claim(f"channel-{i}") for i in range(100)]
    run = _run(tmp_path, claims, [_fact("a")], duplicate=problem == "duplicate")
    with closing(sqlite3.connect(tmp_path / "work" / "state.sqlite3")) as db, db:
        if problem == "inactive":
            db.execute("UPDATE runs SET status='paused'")
        if problem == "task":
            db.execute("UPDATE run_identities SET task_key='id:other'")
        if problem == "digest":
            db.execute("UPDATE responses SET content_sha256=?", ("0" * 64,))
        if problem in {"setup", "observation"}:
            db.execute("DELETE FROM stage_checkpoints WHERE stage=?",
                       ("record_observation" if problem == "observation" else "setup",))
        if problem == "run":
            db.execute("UPDATE runs SET finished_at='2019-01-01T00:00:00+00:00'")
    check = _read(tmp_path, run, *_CHECK)["proposition_check"]
    assert check["status"] == "unresolved" and check["channels"] == []


@pytest.mark.parametrize("args", [(), ("1", "1"), ("0", "2"), ("1", "3"),
                                  ("1", "2", *_CHECK), ("1", "2", "--independent-lists", "1", "2")])
def test_selection_requires_an_explicit_run_and_only_one_role_pair(tmp_path: Path, args: tuple[str, ...]) -> None:
    run = _run(tmp_path, [_claim("a")], [_fact("a")])
    with pytest.raises(SystemExit) as exc:
        _read(tmp_path, run if args else "", "--check-all", *(args or ("1", "2")))
    assert exc.value.code != 0


@pytest.mark.parametrize("noise", ["unavailable", "unverified", "preorder", "shared_lineage"])
def test_verified_counterexample_is_not_masked_by_inconclusive_rows(tmp_path: Path, noise: str) -> None:
    facts = [_fact("a", "inactive"), _fact("b", "preorder"), _fact("c", "", review="unavailable")]
    if noise == "unavailable":
        facts[1] = _fact("b", "", review="unavailable")
    if noise == "unverified":
        facts[1] = _fact("b", "inactive", review="unverified")
    if noise == "shared_lineage":
        facts[1] = _fact("b", lineage_key="archive-a")
    run = _run(tmp_path, [_claim(c) for c in "abc"], [*facts, _fact("b"), _fact("b")])
    result = _read(tmp_path, run, *_CHECK)["proposition_check"]
    assert result["status"] == "refuted"
    assert result["channels"][1] == {"claim_row": 2, "reason": "counterexample", "observation_rows": [4]}


def test_mirror_is_not_an_independent_refutation(tmp_path: Path) -> None:
    run = _run(tmp_path, [_claim("a"), _claim("b")], [_fact("a"), _fact("b", lineage_key="archive-a")])
    result = _read(tmp_path, run, *_CHECK)["proposition_check"]
    assert result["status"] == "unresolved"
    assert [item["reason"] for item in result["channels"]] == ["shared_lineage", "shared_lineage"]


def test_same_channel_opposite_cannot_be_hidden_by_duplicated_origin(tmp_path: Path) -> None:
    rows = [_fact("a"), _fact("a", "inactive", lineage_key="another"), _fact("b", "inactive", lineage_key="another")]
    run = _run(tmp_path, [_claim("a"), _claim("b")], rows)
    result = _read(tmp_path, run, *_CHECK)["proposition_check"]
    assert result["status"] == "conflict"
    assert result["channels"][0] == {"claim_row": 1, "reason": "conflict", "observation_rows": [1, 2]}
