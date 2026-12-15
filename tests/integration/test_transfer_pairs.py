"""Cross-site field selection uses only calibration rows, never holdout labels."""
from __future__ import annotations

import hashlib
import json

import pytest

from omnicrawler.cli import main

from .test_reference_transfer import _lesson


def _pair(i, label):
    original = f"doc-{i}"
    return {"original_id": original, "later_id": f"update-{i}",
            "original": {"section": f"part-{i}", "issued": "2025-03-01"},
            "later": {"prior": original, "ref": original if label != "direct" else f"another-{i}",
                      "part": "unrelated" if label == "scope" else f"part-{i}",
                      "date": "2025-03-01" if label == "later" else "2025-03-02",
                      "event": "cites" if label == "correction" else "fix"}}


def _inputs():
    labels = ["match", "match", "direct", "scope", "later", "correction"]
    base = {"site": "archive.example", "family": "notice-v1"}
    calibration = {**base, "pairs": [{**_pair(i, v), "label": v} for i, v in enumerate(labels)]}
    holdout = {**base, "pairs": [_pair(i + 20, v) for i, v in enumerate(labels)]}
    return calibration, holdout


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    def fail(*args, **kwargs):
        pytest.fail("unexpected network")
    monkeypatch.setattr("socket.socket.connect", fail)
    monkeypatch.setattr("socket.getaddrinfo", fail)


def _invoke(tmp_path, capsys, calibration, holdout, *, corrupt="", lesson=None, auto=False, nested=False):
    cmd = ["delivery", "transfer-pairs"]
    if auto:
        cmd.append("--auto-pair")
    if nested:
        cmd.append("--nested")
    snapshots = {}
    for name, doc in [("examples", lesson or _lesson()), ("calibration", calibration), ("holdout", holdout)]:
        path = tmp_path / (name + ".json")
        data = json.dumps(doc).encode()
        path.write_bytes(data)
        snapshots[path] = data
        digest = "0" * 64 if corrupt == name else hashlib.sha256(data).hexdigest()
        cmd.extend(["--" + name, str(path), "--" + name + "-sha256", digest])
    main(cmd)
    result = json.loads(capsys.readouterr().out)
    assert all(path.read_bytes() == raw for path, raw in snapshots.items())
    return result


def test_bind_distinct_target_keys_and_review(tmp_path, capsys):
    cal, hold = _inputs()
    result = _invoke(tmp_path, capsys, cal, hold)
    assert result["status"] == "review" and result["binding"]["direct"] == "ref"
    assert result["applied"] is result["published"] is False
    assert result["counts"] == {"candidate": 2, "excluded": 4, "unknown": 0}
    assert [r["failed"] for r in result["reviews"]] == [[], [], ["direct"], ["scope"], ["later"], ["correction"]]
    assert result["reviews"][0]["locators"]["direct"] == "/pairs/0/later/ref"
    assert "10.1234" not in str(result) and "doc-20" not in str(result)
    assert result["holdout_sha256"] == hashlib.sha256((tmp_path / "holdout.json").read_bytes()).hexdigest()


def test_controlled_unknown_does_not_change_binding(tmp_path, capsys):
    cal, hold = _inputs()
    first = _invoke(tmp_path, capsys, cal, hold)
    hold["pairs"][0]["later"]["event"] = "withdraw"
    hold["pairs"][1]["later"]["date"] = "2025-02-31"
    result = _invoke(tmp_path, capsys, cal, hold)
    assert result["binding_sha256"] == first["binding_sha256"]
    assert result["counts"] == {"candidate": 0, "excluded": 4, "unknown": 2}


@pytest.mark.parametrize("case", ["ambiguous", "no_control", "inapplicable", "one_positive"])
def test_no_guess_before_holdout(tmp_path, capsys, case):
    cal, hold = _inputs()
    rows = cal["pairs"]
    if case == "ambiguous":
        for row in rows:
            row["later"]["alias"] = row["later"]["ref"]
    elif case == "no_control":
        rows.pop()
    elif case == "one_positive":
        rows.pop(0)
    else:
        rows[-1]["later"]["event"] = "fix"
    result = _invoke(tmp_path, capsys, cal, hold, corrupt="holdout")
    assert result["status"] == "needs_binding" and "reviews" not in result
    if case == "ambiguous":
        assert result["ambiguous"]["direct"] == ["alias", "ref"]


@pytest.mark.parametrize("case", ["examples", "calibration", "holdout", "leak", "reference_leak", "source_leak",
                                  "wrong_site", "family", "label", "duplicate", "schema"])
def test_bad_material_never_yields_candidates(tmp_path, capsys, case):
    cal, hold = _inputs()
    rows = hold["pairs"]
    if case == "leak":
        rows[0]["later_id"] = "doc-0"
    elif case == "reference_leak":
        rows[0]["later"]["ref"] = "doc-1"
    elif case == "source_leak":
        rows[0]["later_id"] = "10.1234/BASE"
    elif case == "wrong_site":
        hold["site"] = "other.example"
    elif case == "family":
        hold["family"] = "other"
    elif case == "label":
        rows[0]["label"] = "match"
    elif case == "duplicate":
        rows.append(rows[0])
    elif case == "schema":
        rows[0]["later"]["new"] = "unexpected"
    result = _invoke(tmp_path, capsys, cal, hold, corrupt=case)
    assert result["status"] in {"needs_teaching", "unverified"} and "reviews" not in result


def test_cross_domain_renaming_and_negative_transfer(tmp_path, capsys):
    cal, hold = _inputs()
    for doc in (cal, hold):
        doc["family"] = "lots"
        for pair in doc["pairs"]:
            a, b = pair["original"], pair["later"]
            pair["original"] = {"标段": a["section"], "发布时间": a["issued"]}
            pair["later"] = {"原公告": b["ref"], "标段编号": b["part"], "日期": b["date"],
                             "类别": "延期" if b["event"] == "fix" else "引用"}
    result = _invoke(tmp_path, capsys, cal, hold)
    assert result["binding"]["scope"] == "标段/标段编号"
    assert result["counts"] == {"candidate": 2, "excluded": 4, "unknown": 0}
    for pair in cal["pairs"]:
        pair["later"]["类别"] = "引用"
    assert _invoke(tmp_path, capsys, cal, hold)["missing"] == ["correction"]


def _unpaired():
    cal, hold = _inputs()
    rows = hold.pop("pairs")
    hold["originals"] = [{"id": r["original_id"], "fields": r["original"]} for r in reversed(rows)]
    hold["updates"] = [{"id": r["later_id"], "fields": r["later"]} for r in rows]
    return cal, hold


def test_join_uses_exact_reference_and_scope_with_original_locators(tmp_path, capsys):
    cal, hold = _unpaired()
    hold["originals"].append({"id": "doc-20", "fields": {"section": "other", "issued": "2025-03-01"}})
    result = _invoke(tmp_path, capsys, cal, hold, auto=True)
    assert result["counts"] == {"candidate": 2, "excluded": 2, "unknown": 2}
    first, _, missing, wrong_scope, same_day, ordinary = result["reviews"]
    assert first["locators"]["original_id"] == "/originals/5/id"
    assert first["locators"]["direct"] == "/updates/0/fields/ref"
    assert missing["reason"] == "original_not_found" and wrong_scope["reason"] == "scope_not_found"
    assert "original_id" not in missing["locators"] and "pair_sha256" not in wrong_scope
    assert same_day["failed"] == ["later"] and ordinary["failed"] == ["correction"]
    hold["originals"].reverse()
    second = _invoke(tmp_path, capsys, cal, hold, auto=True)
    assert second["reviews"][0]["pair_sha256"] == first["pair_sha256"]
    assert second["reviews"][0]["locators"]["original_scope"] == "/originals/1/fields/section"
    assert second["binding_sha256"] == result["binding_sha256"]
    assert result["published"] is result["applied"] is False


@pytest.mark.parametrize("case", ["duplicate", "duplicate_update", "ambiguous_date", "label", "overlap",
                                  "unused_overlap", "source", "family", "schema", "digest", "too_many"])
def test_join_rejects_ambiguous_or_contaminated_material(tmp_path, capsys, case):
    cal, hold = _unpaired()
    docs, updates = hold["originals"], hold["updates"]
    if case == "duplicate":
        docs.append(docs[0])
    elif case == "duplicate_update":
        updates.append(updates[0])
    elif case == "ambiguous_date":
        docs.append({"id": "doc-20", "fields": {"section": "other", "issued": "2025-02-01"}})
    elif case == "label":
        updates[0]["label"] = "match"
    elif case == "overlap":
        updates[0]["fields"]["ref"] = "DOC-1"
    elif case == "unused_overlap":
        docs.append({"id": "doc-2", "fields": docs[0]["fields"]})
    elif case == "source":
        updates[0]["id"] = "10.1234/base"
    elif case == "family":
        hold["family"] = "other"
    elif case == "schema":
        docs[0]["fields"].pop("section")
    elif case == "too_many":
        docs.extend([{"id": f"extra-{i}", "fields": docs[0]["fields"]} for i in range(129)])
    result = _invoke(tmp_path, capsys, cal, hold, auto=True, corrupt="holdout" if case == "digest" else "")
    assert result["status"] == "unverified" and "reviews" not in result


def test_join_is_opt_in_and_never_uses_a_similar_id(tmp_path, capsys):
    cal, hold = _unpaired()
    assert _invoke(tmp_path, capsys, cal, hold)["status"] == "unverified"
    for row, ref in zip(hold["updates"], ["DOC-20", None, "update-22", "update-20"], strict=False):
        row["fields"]["ref"] = ref
    result = _invoke(tmp_path, capsys, cal, hold, auto=True)
    assert [r["status"] for r in result["reviews"][:4]] == ["unknown"] * 4
    assert result["counts"]["candidate"] == 0


def test_multi_lot_update_uses_each_rows_own_explicit_scope_and_type(tmp_path, capsys):
    cal, hold = _unpaired()
    hold["originals"] = [{"id": "source", "fields": {"section": k, "issued": "2025-03-01"}}
                         for k in ("A", "B", "C")]
    hold["updates"] = [{"id": "update", "fields": {"prior": "unused", "ref": "source", "part": k,
                                                  "date": "2025-03-04", "event": kind}}
                       for k, kind in [("C", None), ("B", "fix"), ("A", "cites")]]
    result = _invoke(tmp_path, capsys, cal, hold, auto=True)
    assert [r["status"] for r in result["reviews"]] == ["unknown", "candidate", "excluded"]
    assert [r["locators"]["original_id"] for r in result["reviews"]] == [
        "/originals/2/id", "/originals/1/id", "/originals/0/id"]
    assert "source" not in json.dumps(result["reviews"])
