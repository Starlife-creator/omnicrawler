"""T7 measures exact delivery at a fixed budget. It deliberately never ranks speed."""
from __future__ import annotations

import copy
import json

import pytest

from tools.benchmarks import benchmark_audit_replay as replay


@pytest.fixture(scope="module")
def pair(tmp_path_factory):
    root = tmp_path_factory.mktemp("same-question")
    report = replay.same_question(1, root)
    assert report["status"] == "qualified", report
    return root, report


def test_same_question_not_same_responses_or_a_speed_rank(pair):
    _, report = pair
    a, b = report["samples"]
    assert report["qualified_attempts"] == report["attempts"] == 2
    assert a["arm"] == "legacy_fair" and b["arm"] == "detail_fair"
    assert a["common_config_sha256"] == b["common_config_sha256"]
    assert a["ordered_visits"] != b["ordered_visits"]
    assert a["requests"] == b["requests"] == 60
    assert (a["distinct_skus"], b["distinct_skus"]) == (6, 58)
    for row in report["samples"]:
        assert row["unvisited_skus"] + row["distinct_skus"] == row["sku_denominator"] == 77
        assert row["actual_provider"] == ["builtin.HTTPFetcher", "builtin.HTMLProcessor"]
    assert report["performance_ranking"] is None


@pytest.mark.parametrize("change", ["origin", "swap", "type", "empty", "missing", "evidence", "duplicate", "omission"])
def test_equal_count_or_equal_sku_set_is_not_proof(pair, change):
    root, _ = pair
    arm = root / "1-legacy_fair"
    output = arm / "workspace/output/records.jsonl"
    original = output.read_bytes()
    rows = [json.loads(line) for line in original.splitlines()]
    if change == "origin":
        rows[0]["source_url"] = rows[0]["source_url"].replace("127.0.0.1", "localhost")
    elif change == "swap":
        rows[0]["source_url"], rows[1]["source_url"] = rows[1]["source_url"], rows[0]["source_url"]
    elif change == "type":
        rows[0]["data"]["sku"] = 1
    elif change == "empty":
        rows[0]["data"]["sku"] = None
    elif change == "missing":
        del rows[0]["data"]["sku"]
    elif change == "evidence":
        rows[0]["evidence"]["sku"]["source_url"] = rows[1]["source_url"]
    elif change == "duplicate":
        rows.append(rows[0])
    else:
        rows.pop()
    try:
        output.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        with pytest.raises(ValueError, match="source|evidence|SQLite|omitted"):
            replay.detail_result(arm, 60)
    finally:
        output.write_bytes(original)


@pytest.mark.parametrize("fault", ["over_budget", "wrong_fetcher", "wrong_processor"])
def test_reject_unaccounted_request_and_false_provider(fault):
    base = "http://127.0.0.1:1234"
    paths = list(replay.GOLD)[:60]
    visits = ["/robots.txt", *paths]
    fetched = [("http", base + p) for p in paths]
    extracted = [("html", base + p, 1) for p in paths]
    if fault == "over_budget":
        visits.append("/books/61")
    elif fault == "wrong_fetcher":
        fetched[0] = ("browser", fetched[0][1])
    else:
        extracted[0] = ("other", extracted[0][1], 1)
    with pytest.raises(ValueError, match="budget|fetcher|processor"):
        replay._check_observations(base, visits, fetched, extracted, paths)


def test_failed_or_changed_arm_stays_in_denominator(pair, tmp_path, monkeypatch):
    _, report = pair
    samples = copy.deepcopy(report["samples"])
    samples[1]["common_config_sha256"] = "0" * 64

    def observation(*_args):
        return samples.pop(0)

    monkeypatch.setattr(replay, "_route_arm", observation)
    comparison = replay.same_question(1, tmp_path)
    assert comparison["status"] == "not_qualified"
    assert comparison["attempts"] == 2 and comparison["qualified_attempts"] == 1
    assert comparison["samples"][-1]["status"] == "failed"
    assert comparison["performance_ranking"] is None
