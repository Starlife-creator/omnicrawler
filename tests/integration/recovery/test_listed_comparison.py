"""A retrospective question about explicitly listed identities, never a crawl stop."""
from __future__ import annotations

import hashlib
import io
import json
import sqlite3
from contextlib import closing, redirect_stdout
from itertools import product
from pathlib import Path

import pytest

from omnicrawler.cli import main
from omnicrawler.services.application_service import ApplicationService

_OPTION = ("--fewer-listed", "1", "2")


def _entity(year, index):
    return {"scope_key": "private-expo", "method_key": "presence.v1", "entity_grain": "org",
            "period_key": str(year), "member_key": f"agency-{index}"}


def _fact(subject, state="included", **edits):
    return {**subject, "participation": state, "review": "verified", **edits}


def _bind(roster, facts):
    digest = hashlib.sha256(json.dumps(roster).encode()).hexdigest()
    return [{"roster_sha256": digest, **row} for row in facts]


def _run(tmp, roster, facts, *, reverse=False, duplicate=False):
    config = tmp / "task.yaml"
    files = ["roster.json", "obs.json"]
    config.write_text(json.dumps({
        "project": {"name": "local-domain", "task_id": "annual", "workspace": "work"},
        "source": {"kind": "file", "local_files": files[::-1] if reverse else files},
        "crawl": {"max_pages": 2, "max_depth": 0, "concurrency": 1},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": {}},
        "incremental": {"archive_raw": True}, "outputs": {"jsonl": True, "csv": False, "xlsx": False},
    }), encoding="utf8")
    for name, rows in zip(files, (roster, _bind(roster, facts)), strict=True):
        text = json.dumps(rows)
        if duplicate and name == "obs.json":
            text = text.replace('"review": "verified"', '"review": "failed", "review": "verified"', 1)
        (tmp / name).write_bytes(text.encode())
    result = ApplicationService(config).run()
    assert result["status"] == "succeeded"
    return result["run_id"]


def _read(tmp, run, *options):
    with redirect_stdout(io.StringIO()) as out:
        main(["recovery", "-c", str(tmp / "task.yaml"), "coverage", *(["--run-id", run] if run else []), *options])
    return json.loads(out.getvalue())


def _snapshot(tmp):
    return {p.relative_to(tmp): hashlib.sha256(p.read_bytes()).hexdigest() for p in tmp.rglob("*") if p.is_file()}


@pytest.mark.parametrize(("previous", "unknown_before", "current", "unseen", "status"), [
    (100, 0, 81, 18, "fewer_in_list"), (100, 0, 81, 19, "unresolved"),
    (100, 0, 100, 1, "not_fewer_in_list"), (99, 2, 100, 0, "unresolved"),
    (100, 5, 81, 18, "fewer_in_list"), (99, 1, 100, 3, "not_fewer_in_list"),
])
def test_finite_annual_question_is_not_a_site_claim_or_stop(tmp_path, previous, unknown_before, current, unseen, status):
    year_a = [_entity(2023, i) for i in range(previous + unknown_before)]
    year_b = [_entity(2024, i) for i in range(current + unseen)]
    facts = [_fact(row) for row in year_a[:previous] + year_b[:current]]
    run = _run(tmp_path, year_a + year_b, facts)
    plain = _read(tmp_path, run)
    assert plain["site_coverage"] == "unknown" and "listed_comparison" not in plain
    (tmp_path / "roster.json").rename(tmp_path / "moved.json")
    (tmp_path / "obs.json").write_bytes(b"[]")
    before = _snapshot(tmp_path)
    report = _read(tmp_path, run, *_OPTION)
    proof = report.pop("listed_comparison")
    assert report == plain and _read(tmp_path, run, *_OPTION)["listed_comparison"] == proof
    assert _snapshot(tmp_path) == before
    assert proof["status"] == status and proof["scope"] == "listed_ids_only"
    assert proof["source_review"] == "declared_only"
    assert proof["roster_sha256"] == before[Path("moved.json")]
    for side, start, possible in (("earlier", previous, unknown_before), ("later", current, unseen)):
        assert proof[side]["lower"] == start and proof[side]["upper"] == start + possible
        assert proof[side]["unresolved"] == possible and len(proof[side]["witnesses"]) == start + possible
    assert not any(token in json.dumps(proof) for token in (
        "private-expo", "agency-", "presence.v1", ".json", "file:", "cancel", "stop", "delete"))


def test_duplicate_ids_conflicts_unavailable_and_missing_are_distinct(tmp_path):
    a, b, c, d, e = [_entity(2023, i) for i in range(5)]
    f = _entity(2024, 0)
    facts = [_fact(a), _fact(b, "excluded"), _fact(a), _fact(c), _fact(c, "excluded"),
             _fact(d, "unknown", review="failed"), _fact(f, "unknown", review="inflight")]
    run = _run(tmp_path, [f, a, b, a, c, d, e, f], facts, reverse=True)
    result = _read(tmp_path, run, "--fewer-listed", "2", "1")["listed_comparison"]
    assert result["status"] == "unresolved"
    for key, name in (("roster_sha256", "roster.json"), ("observations_sha256", "obs.json")):
        assert result[key] == hashlib.sha256((tmp_path / name).read_bytes()).hexdigest()
    assert result["earlier"] == {"lower": 1, "upper": 4, "excluded": 1, "unresolved": 3, "witnesses": [
        {"roster_rows": [2, 4], "observation_rows": [1, 3], "state": "included"},
        {"roster_rows": [3], "observation_rows": [2], "state": "excluded"},
        {"roster_rows": [5], "observation_rows": [4, 5], "state": "conflict"},
        {"roster_rows": [6], "observation_rows": [6], "state": "uncertain"},
        {"roster_rows": [7], "observation_rows": [], "state": "unobserved"},
    ]}
    assert result["later"]["lower"] == 0 and result["later"]["upper"] == 1
    assert result["later"]["witnesses"][0]["roster_rows"] == [1, 8]
    assert _read(tmp_path, run, *_OPTION)["listed_comparison"]["status"] == "unresolved"


@pytest.mark.parametrize(("field", "value"), [
    ("member_key", ""), ("member_key", True), ("member_key", 1), ("member_key", "agency-01"),
    ("member_key", "agency-1 "), ("member_key", "AGENCY-1"), ("member_key", "unknown"),
    ("entity_grain", "stand"), ("period_key", "2025"), ("scope_key", "different"),
    ("method_key", "presence.v2"), ("roster_sha256", "0" * 64), ("review", "guess"),
    ("participation", "probably"), ("other", "unexpected"),
])
def test_wrong_snapshot_or_unlisted_observation_cannot_decide(tmp_path, field, value):
    a, b = _entity(2023, 1), _entity(2024, 1)
    run = _run(tmp_path, [a, b], [_fact(a), {**_fact(b, "excluded"), field: value}])
    result = _read(tmp_path, run, *_OPTION)["listed_comparison"]
    assert result["status"] == "unresolved" and "earlier" not in result and "later" not in result


@pytest.mark.parametrize("case", ["duplicate", "empty", "missing", "digest", "setup", "observation", "task",
                                  "paused", "wrong_run", "different_scope", "missing_year", "third_year",
                                  "not_adjacent", "year_ambiguous", "same_year", "mixed_grain", "blank_id"])
def test_no_bound_on_malformed_untrusted_or_open_inputs(tmp_path, case):
    a, b = _entity(2023, 1), _entity(2024, 2)
    roster = [a, b]
    if case == "different_scope":
        b["scope_key"] = "another"
    if case == "mixed_grain":
        a["entity_grain"] = "person"
    if case == "blank_id":
        a["member_key"] = ""
    if case in {"not_adjacent", "year_ambiguous", "same_year"}:
        b["period_key"] = {"not_adjacent": "2025", "year_ambiguous": "24", "same_year": "2023"}[case]
    if case == "missing_year":
        roster = [a]
    if case == "third_year":
        roster.append(_entity(2022, 10))
    if case == "empty":
        roster = []
    run = _run(tmp_path, roster, [_fact(a), _fact(b, "excluded")], duplicate=case == "duplicate")
    with closing(sqlite3.connect(tmp_path / "work" / "state.sqlite3")) as db, db:
        if case == "paused":
            db.execute("UPDATE runs SET status='paused'")
        if case == "task":
            db.execute("UPDATE run_identities SET task_key='id:another'")
        if case == "digest":
            db.execute("UPDATE responses SET content_sha256=?", ("0" * 64,))
        if case in {"setup", "observation"}:
            db.execute("DELETE FROM stage_checkpoints WHERE stage=?",
                       ("record_observation" if case == "observation" else "setup",))
        if case == "missing":
            path = db.execute("SELECT raw_path FROM responses ORDER BY id LIMIT 1").fetchone()[0]
            assert Path(path).resolve().is_relative_to(tmp_path)
            Path(path).rename(tmp_path / "moved-evidence.json")
    if case == "wrong_run":
        # The existing coverage command rejects a nonexistent run before comparing any inputs.
        with pytest.raises(SystemExit) as error:
            _read(tmp_path, "absent", *_OPTION)
        assert error.value.code != 0
        return
    check = _read(tmp_path, run, *_OPTION)["listed_comparison"]
    assert check["status"] == "unresolved" and "earlier" not in check and "later" not in check


@pytest.mark.parametrize("args", [(), ("1", "1"), ("0", "2"), ("1", "3"), ("1", "2", *_OPTION),
                                  ("1", "2", "--independent-lists", "1", "2"),
                                  ("1", "2", "--check-all", "1", "2")])
def test_explicit_annual_question_requires_run_and_distinct_roles(tmp_path, args):
    a, b = _entity(2023, 1), _entity(2024, 1)
    run = _run(tmp_path, [a, b], [_fact(a)])
    with pytest.raises(SystemExit) as exc:
        _read(tmp_path, run if args else "", "--fewer-listed", *(args or ("1", "2")))
    assert exc.value.code != 0


def test_every_small_interval_matches_independently_enumerated_outcomes():
    from omnicrawler.services.listed_comparison import _compare

    roster = [_entity(year, n) for year in (2023, 2024) for n in range(2)]
    digest = hashlib.sha256(json.dumps(roster).encode()).hexdigest()
    options = {"included": (1,), "excluded": (0,), "unknown": (0, 1)}
    for states in product(options, repeat=4):
        facts = _bind(roster, [_fact(row, status) for row, status in zip(roster, states, strict=True)])
        check = _compare(roster, facts, digest)
        outcomes = {sum(values[2:]) < sum(values[:2]) for values in product(*(options[s] for s in states))}
        expected = {frozenset({True}): "fewer_in_list", frozenset({False}): "not_fewer_in_list"}
        assert check["status"] == expected.get(frozenset(outcomes), "unresolved")


def test_version_change_and_ambiguous_evidence_do_not_get_fresh_certainty(tmp_path):
    a, b, more = _entity(2023, 1), _entity(2024, 1), _entity(2024, 2)
    stale = _bind([a, b], [_fact(a), _fact(b, "excluded")])
    first, second = tmp_path / "one", tmp_path / "two"
    first.mkdir()
    second.mkdir()
    old = _run(first, [a, b], stale)
    original = _read(first, old, *_OPTION)["listed_comparison"]
    assert original["status"] == "fewer_in_list"
    revised = _run(second, [a, b, more], stale)
    rejected = _read(second, revised, *_OPTION)["listed_comparison"]
    assert rejected["status"] == "unresolved" and "later" not in rejected
    assert _read(first, old, *_OPTION)["listed_comparison"] == original


def test_unreviewed_can_neither_include_nor_exclude_and_zero_can_be_proved(tmp_path):
    a, b, c = _entity(2023, 1), _entity(2024, 1), _entity(2024, 2)
    run = _run(tmp_path, [a, b, c], [
        _fact(a, "excluded"), _fact(b, review="unverified"), _fact(c, "excluded", review="unverified"),
    ])
    proof = _read(tmp_path, run, *_OPTION)["listed_comparison"]
    assert proof["earlier"]["lower"] == proof["earlier"]["upper"] == 0
    assert proof["later"]["lower"] == 0 and proof["later"]["upper"] == 2
    assert proof["status"] == "not_fewer_in_list"


@pytest.mark.parametrize("finished", ["2023-12-31T23:59:59+00:00", "2025-06-30T12:00:00", "2999-01-01T00:00:00Z"])
def test_unproven_annual_snapshot_time_is_not_a_bound(tmp_path, finished):
    a, b = _entity(2023, 1), _entity(2024, 2)
    run = _run(tmp_path, [a, b], [_fact(a), _fact(b, "excluded")])
    with closing(sqlite3.connect(tmp_path / "work" / "state.sqlite3")) as db, db:
        db.execute("UPDATE runs SET finished_at=?", (finished,))
    result = _read(tmp_path, run, *_OPTION)["listed_comparison"]
    assert result["status"] == "unresolved" and "earlier" not in result and "later" not in result


@pytest.mark.parametrize("review", ["failed", "inflight"])
def test_a_late_failed_repeat_weakens_but_never_inverts_the_bound(tmp_path, review):
    a, b = _entity(2023, 1), _entity(2024, 1)
    run = _run(tmp_path, [a] * 501 + [b], [_fact(a)] * 501 + [_fact(b, "excluded"), _fact(a, review=review)])
    proof = _read(tmp_path, run, *_OPTION, "--limit", "1")["listed_comparison"]
    assert proof["status"] == "unresolved"
    assert proof["earlier"]["lower"] == 0 and proof["earlier"]["upper"] == 1
    witness, = proof["earlier"]["witnesses"]
    assert witness["state"] == "uncertain" and witness["observation_rows"][-1] == 503
    assert witness["roster_rows"][-1] == 501 and proof["later"]["witnesses"][0]["roster_rows"] == [502]


def _set_annual_clock(tmp, run, start, roster, observation, end):
    with closing(sqlite3.connect(tmp / "work" / "state.sqlite3")) as db, db:
        assert db.execute("UPDATE runs SET started_at=?, finished_at=? WHERE run_id=?", (start, end, run)).rowcount == 1
        for filename, stamp in (("roster.json", roster), ("obs.json", observation)):
            assert db.execute("UPDATE responses SET fetched_at=? WHERE run_id=? AND url=?",
                              (stamp, run, (tmp / filename).as_uri())).rowcount == 1


@pytest.mark.parametrize(("previous", "current", "status"), [
    ("included", "excluded", "fewer_in_list"),
    ("excluded", "included", "not_fewer_in_list"),
    ("unknown", "unknown", "unresolved"),
])
def test_late_annual_receipt_withdraws_bounds_not_just_the_verdict(tmp_path, previous, current, status):
    a, b = _entity(2023, 1), _entity(2024, 1)
    run = _run(tmp_path, [a, b], [_fact(a, previous), _fact(b, current)], reverse=True)
    options = ("--fewer-listed", "2", "1", "--limit", "1")
    original = _read(tmp_path, run, *options)["listed_comparison"]
    assert original["status"] == status and "earlier" in original and "later" in original
    _set_annual_clock(tmp_path, run, "2024-01-01T00:00:00Z", "2024-01-01T00:00:01Z",
                      "2024-01-01T08:00:02.000001+08:00", "2024-01-01T00:00:02Z")
    plain = _read(tmp_path, run, "--limit", "1")
    before = _snapshot(tmp_path)
    report = _read(tmp_path, run, *options)
    proof = report.pop("listed_comparison")
    assert report == plain and report["site_coverage"] == "unknown" and _snapshot(tmp_path) == before
    assert proof == {"roster": 2, "observations": 1, "scope": "listed_ids_only", "source_review": "declared_only",
                     "status": "unresolved", "reason": "unverified_or_incomparable"}


@pytest.mark.parametrize(("index", "invalid"), [
    (0, "2024-02-01T00:00:00"), (0, "2024-02-01T00:00:04Z"),
    (1, "2024-01-31T23:59:59.999999Z"), (1, "2024-02-01T00:00:01-00:00"),
    (2, "2024-02-01T00:00:02"), (2, "invalid"),
    (3, "2024-02-01T00:00:03-00:00"),
    (2, "2024-02-01T01:00:01+00:60"), (2, "2024-02-01T00:00:03.0000001Z"),
    (2, "2024-02-01T00:00:01-0000"), (2, "2024-02-01x00:00:01Z"),
])
def test_invalid_annual_clock_cannot_support_a_numeric_bound(tmp_path, index, invalid):
    a, b = _entity(2023, 1), _entity(2024, 1)
    run = _run(tmp_path, [a, b], [_fact(a), _fact(b, "excluded")])
    stamps = [f"2024-02-01T00:00:0{i}Z" for i in range(4)]
    stamps[index] = invalid
    _set_annual_clock(tmp_path, run, *stamps)
    proof = _read(tmp_path, run, *_OPTION)["listed_comparison"]
    assert proof["status"] == "unresolved" and "earlier" not in proof and "later" not in proof


@pytest.mark.parametrize("stamps", [
    ("2023-12-31T23:59:59.999999Z", "2024-01-01T08:00:00+08:00",
     "2023-12-31T23:59:59.999999+00:00", "2023-12-31T19:00:00-05:00"),
    ("2024-01-01T00:00:00Z",) * 4,
    ("2024-02-01T00:00:00Z", "2024-01-31T23:30:01-00:30",
     "2024-02-01T05:45:02+05:45", "2024-02-01T00:00:03Z"),
])
def test_annual_receipt_window_includes_both_endpoints_in_any_file_order(tmp_path, stamps):
    a, b = _entity(2023, 1), _entity(2024, 1)
    run = _run(tmp_path, [a, b], [_fact(a), _fact(b, "excluded")])
    original = _read(tmp_path, run, *_OPTION)["listed_comparison"]
    assert original["status"] == "fewer_in_list"
    _set_annual_clock(tmp_path, run, *stamps)
    assert _read(tmp_path, run, *_OPTION)["listed_comparison"] == original


def test_annual_clock_uses_the_actual_utc_year_at_the_boundary(tmp_path):
    a, b = _entity(2023, 1), _entity(2024, 1)
    run = _run(tmp_path, [a, b], [_fact(a), _fact(b, "excluded")])
    _set_annual_clock(tmp_path, run, "2023-12-31T23:59:57Z", "2023-12-31T23:59:58Z",
                      "2023-12-31T23:59:59Z", "2024-01-01T07:59:59+08:00")
    proof = _read(tmp_path, run, *_OPTION)["listed_comparison"]
    assert proof["status"] == "unresolved" and "earlier" not in proof and "later" not in proof
