"""Learn document IDs and relation fields without target-specific paths."""
from __future__ import annotations

import json

import pytest

from .test_transfer_pairs import _inputs, _invoke


@pytest.fixture(autouse=True)
def _local(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("unexpected network")
    monkeypatch.setattr("socket.socket.connect", unexpected)
    monkeypatch.setattr("socket.getaddrinfo", unexpected)


def _nested():
    training, test = _inputs()
    for row in training["pairs"] + test["pairs"]:
        a, b = row["original"], row["later"]
        row["original"] = {"doc": {"key": row["original_id"], "date": [[2025, 3, 1]]},
                           "partition": [a["section"], "global"]}
        row["later"] = {"ident": {"key": row["later_id"]}, "posted": b["date"],
                        "change": [{"target": b["ref"], "type": b["event"]}],
                        "part": ["global", b["part"]], "change.target": b["prior"]}
    pairs = test.pop("pairs")
    test["originals"] = [r["original"] for r in reversed(pairs)]
    test["updates"] = [r["later"] for r in pairs]
    return training, test


def test_learns_nested_ids_and_evidence_paths(tmp_path, capsys):
    training, test = _nested()
    assert _invoke(tmp_path, capsys, training, test, auto=True)["status"] == "unverified"
    result = _invoke(tmp_path, capsys, training, test, nested=True)
    assert result["counts"] == {"candidate": 2, "unknown": 2, "excluded": 2}
    assert result["paths"]["original_id"] == "/doc/key"
    assert result["paths"]["later_id"] == "/ident/key"
    assert result["paths"]["direct"] == "/change/0/target"
    hit = result["reviews"][0]
    assert hit["locators"]["original_date"] == "/originals/5/doc/date/0"
    assert hit["locators"]["original_scope"] == "/originals/5/partition"
    assert hit["locators"]["correction"] == "/updates/0/change/0/type"
    assert "doc-20" not in json.dumps(result)
    test["originals"].reverse()
    other = _invoke(tmp_path, capsys, training, test, nested=True)
    assert result["binding_sha256"] == other["binding_sha256"]
    assert other["reviews"][0]["locators"]["original_id"] == "/originals/0/doc/key"


@pytest.mark.parametrize("role", ["original_id", "later_id", "direct"])
def test_duplicate_path_needs_more_teaching_before_holdout(tmp_path, capsys, role):
    training, test = _nested()
    for row in training["pairs"]:
        if role == "direct":
            row["later"]["clone"] = row["later"]["change"][0]["target"]
        else:
            row["original" if role == "original_id" else "later"]["clone"] = row[role]
    r = _invoke(tmp_path, capsys, training, test, nested=True, corrupt="holdout")
    assert r["status"] == "needs_binding" and "/clone" in r["ambiguous"][role]
    assert "reviews" not in r


@pytest.mark.parametrize("problem", ["multiple", "partial", "scope_subset", "null", "path_collision", "invalid_day"])
def test_missing_or_ambiguous_evidence_never_uses_first_value(tmp_path, capsys, problem):
    training, test = _nested()
    b = test["updates"][0]
    if problem == "multiple":
        b["change"].append({"target": "elsewhere", "type": "fix"})
    elif problem == "partial":
        test["originals"][-1]["doc"]["date"] = [[2025, 3]]
    elif problem == "invalid_day":
        test["originals"][-1]["doc"]["date"] = [[2025, True, 1]]
    elif problem == "scope_subset":
        b["part"].pop()
    elif problem == "path_collision":
        del b["change"]
    else:
        b["change"][0]["type"] = None
    r = _invoke(tmp_path, capsys, training, test, nested=True)
    assert r["reviews"][0]["status"] == "unknown" and r["reviews"][1]["status"] == "candidate"
    if problem in {"multiple", "path_collision"}:
        assert "direct" not in r["reviews"][0]["locators"]
        assert r["reviews"][0]["unresolved_roles"] == ["direct"]
    elif problem in {"partial", "invalid_day"}:
        assert r["reviews"][0]["unresolved_roles"] == ["original_date"]


def test_untrained_event_points_to_its_evidence_without_echoing_values(tmp_path, capsys):
    training, test = _nested()
    test["updates"][0]["change"][0]["type"] = "withdrawn"
    r = _invoke(tmp_path, capsys, training, test, nested=True)
    first = r["reviews"][0]
    assert first["status"] == "unknown" and first["reason"] == "unseen_event"
    assert first["locators"]["correction"] == "/updates/0/change/0/type"
    assert "withdrawn" not in json.dumps(r)


def test_duplicate_array_members_and_order_are_irrelevant_for_set_scope(tmp_path, capsys):
    training, test = _nested()
    test["originals"][-1]["partition"].append("global")
    assert _invoke(tmp_path, capsys, training, test, nested=True)["reviews"][0]["status"] == "candidate"


@pytest.mark.parametrize("problem", ["leak", "missing_id", "label", "duplicate", "depth", "wrong_site", "digest"])
def test_rejects_contamination_or_invalid_envelope(tmp_path, capsys, problem):
    training, test = _nested()
    b = test["updates"][0]
    if problem == "leak":
        b["change"][0]["target"] = "doc-0"
    elif problem == "missing_id":
        del b["ident"]
    elif problem == "label":
        b["ident"]["ground_truth"] = True
    elif problem == "duplicate":
        test["updates"].append(b)
    elif problem == "depth":
        d = b
        for _ in range(20):
            d = d.setdefault("level", {})
    elif problem == "wrong_site":
        test["site"] = "other.example"
    r = _invoke(tmp_path, capsys, training, test, nested=True, corrupt="holdout" if problem == "digest" else "")
    assert r["status"] == "unverified" and "reviews" not in r
