"""The target is held out until the paper examples isolate one method."""
from __future__ import annotations

import hashlib
import json
from typing import Any

import pytest

from omnicrawler.cli import main

from .test_dila_tender_review import _BASE, _xml
from .test_tender_lookup import _command, _receipt, _snapshot


def _lesson():
    base = {"doi": "10.1234/base", "section": "table-1", "published": "2025-03-01"}
    correction = {"doi": "10.1234/update", "section": "table-1", "published": "2025-03-02",
                  "kind": "correction", "links": {"prior": "10.1234/base", "related": "10.1234/base"}}
    rows = []
    changes: list[dict[str, Any]] = [{}, {"kind": "citation"}, {"section": "table-2"},
                                     {"published": "2025-03-01"},
                                     {"links": {"prior": "10.1234/else", "related": "10.1234/base"}}]
    for i, change in enumerate(changes):
        rows.append({"original": base, "later": {**correction, **change, "doi": f"10.1234/update{i}"}, "applies": i == 0})
    return {"version": 1, "examples": rows}


def _args(root, lesson, *, lot="LOT-0002", complete=True, after=None):
    url = _BASE + "01/31-102.xml" if after and "2031-07-01</DATE_PUBLICATION>" in after else None
    rows = [_receipt(root, 1, text=after, url=url), _receipt(root, 0)]
    cmd = _command(root, rows, complete=complete, lot=lot)
    path = root / "lesson.json"
    path.write_bytes(json.dumps(lesson).encode())
    return ["delivery", "transfer-reference", *cmd[2:], "--examples", str(path),
            "--examples-sha256", hashlib.sha256(path.read_bytes()).hexdigest()]


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    def fail(*args, **kwargs):
        pytest.fail("unexpected network")
    monkeypatch.setattr("socket.socket.connect", fail)
    monkeypatch.setattr("socket.getaddrinfo", fail)


def _run(args, capsys):
    main(args)
    return json.loads(capsys.readouterr().out)


def test_transfer_to_distinct_keys_no_source_evidence(tmp_path, capsys):
    args = _args(tmp_path, _lesson())
    frozen = _snapshot(tmp_path)
    result = _run(args, capsys)
    assert result["status"] == "candidates_for_review"
    assert result["teaching"]["binding"] == "prior"
    assert result["teaching"]["positive"] == 1 and result["teaching"]["negative"] == 4
    assert result["target"]["applied"] is result["target"]["published"] is False
    assert "10.1234" not in str(result) and "prior" not in str(result["target"])
    hit, = result["target"]["candidates"]
    assert hit["slot"] == 1 and hit["parent_locator"].endswith("ChangedNoticeIdentifier")
    assert result["target"]["time_evidence"]["later"] > result["target"]["time_evidence"]["original"]
    assert frozen == _snapshot(tmp_path)
    assert _run(_args(tmp_path, _lesson(), lot="LOT-0001"), capsys)["status"] == "no_match_in_index"


@pytest.mark.parametrize("failure", ["ambiguous", "missing", "wrong_label", "no_positive", "digest"])
def test_insufficient_teaching_never_reads_target(tmp_path, capsys, failure):
    lesson = _lesson()
    rows = lesson["examples"]
    if failure == "ambiguous":
        for row in rows:
            row["later"]["links"]["related"] = row["later"]["links"]["prior"]
    elif failure == "missing":
        rows.pop(1)
    elif failure == "wrong_label":
        rows[1]["applies"] = True
    elif failure == "no_positive":
        rows.pop(0)
    args = _args(tmp_path, lesson)
    if failure == "digest":
        args[-1] = "0" * 64
    (tmp_path / "index.json").unlink()
    result = _run(args, capsys)
    assert result["status"] == "needs_teaching" and "target" not in result
    if failure == "ambiguous":
        assert result["candidates"] == ["prior", "related"] and result["ask"] == "distinct_predecessors"
    elif failure == "missing":
        assert result["missing"] == ["correction"]


@pytest.mark.parametrize("problem", ["duplicate_id", "bad_date", "mixed_keys", "bad_label", "extra", "self_link"])
def test_malformed_lesson_fails_closed(tmp_path, capsys, problem):
    lesson = _lesson()
    rows = lesson["examples"]
    row = rows[1]
    if problem == "duplicate_id":
        row["later"]["doi"] = rows[0]["later"]["doi"].upper()
    elif problem == "bad_date":
        row["later"]["published"] = "2025-02-31"
    elif problem == "mixed_keys":
        row["later"]["links"].pop("prior")
    elif problem == "bad_label":
        row["applies"] = 0
    elif problem == "extra":
        row["selector"] = ".title"
    else:
        row["later"]["doi"] = row["original"]["doi"]
    result = _run(_args(tmp_path, lesson), capsys)
    assert result["reason"] == "lesson_unverified" and "target" not in result


def test_rebind_source_without_changing_target_method(tmp_path, capsys):
    first = _run(_args(tmp_path, _lesson()), capsys)
    lesson = _lesson()
    for row in lesson["examples"]:
        links = row["later"]["links"]
        row["later"]["links"] = {"local_id": links["prior"], "ref": links["related"]}
    second = _run(_args(tmp_path, lesson), capsys)
    assert second["teaching"]["binding"] == "local_id"
    assert first["method"] == second["method"] and first["target"] == second["target"]


@pytest.mark.parametrize("failure", ["incomplete", "broken", "same_day", "unknown"])
def test_unknown_or_unverified_is_not_negative(tmp_path, capsys, failure):
    after = _xml(1)
    if failure == "same_day":
        after = after.replace("2031-07-02", "2031-07-01")
    args = _args(tmp_path, _lesson(), complete=failure != "incomplete", after=after,
                 lot="LOT-9999" if failure == "unknown" else "LOT-0002")
    if failure == "broken":
        next((tmp_path / "raw").glob("*.xml")).write_bytes(b"broken")
    result = _run(args, capsys)
    assert result["status"] == "incomplete" and not result["target"]["candidates"]
    if failure == "same_day":
        assert result["target"]["reason"] == "relation_unverified"
