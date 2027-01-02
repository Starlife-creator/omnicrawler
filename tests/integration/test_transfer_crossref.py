"""Review archived API pages without querying DOI resolvers or disclosing raw records."""
from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from pathlib import Path

import pytest

from omnicrawler.cli import main


def _work(number, year=2024):
    return {"DOI": f"10.5678/{number}", "ISSN": ["1475-9276"], "published": {"date-parts": [[year, 2, 1]]}}


def _change(number=2):
    return {**_work(number), "update-to": [{"DOI": "10.5678/1", "type": "correction", "source": "publisher"}]}


def _page(rows):
    return {"status": "ok", "message-type": "work-list", "message-version": "1.0.0",
            "message": {"total-results": len(rows), "items": rows}}


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    def fail(*args, **kwargs):
        pytest.fail("unexpected network")
    monkeypatch.setattr("socket.socket.connect", fail)
    monkeypatch.setattr("socket.getaddrinfo", fail)


def _run(root, capsys, pages, parents=None, *, broken=""):
    lesson = Path("docs/examples/paper-reference.json")
    files = {lesson: lesson.read_bytes()}
    args = ["delivery", "transfer-crossref", "--examples", str(lesson), "--examples-sha256",
            hashlib.sha256(files[lesson]).hexdigest()]
    for i, doc in enumerate([_page([_work(1, 2023)] if parents is None else parents), *pages]):
        key = "parents" if not i else "updates"
        path = root / f"page-{i}.json"
        data = json.dumps(doc).encode()
        path.write_bytes(data)
        files[path] = data
        args.extend(["--" + key, str(path), "0" * 64 if key == broken else hashlib.sha256(data).hexdigest()])
    main(args)
    result = json.loads(capsys.readouterr().out)
    assert all(path.read_bytes() == data for path, data in files.items())
    assert "10.5678" not in str(result)
    return result


def test_crossref_pages_preserve_locations_and_concordant_links(tmp_path, capsys):
    retracted = _change(3)
    link = retracted["update-to"][0]
    link["type"] = "retraction"
    retracted["update-to"].append({**link, "source": "retraction-watch"})
    report = _run(tmp_path, capsys, [_page([_change()]), _page([retracted])])
    assert report["counts"] == {"candidate": 1, "excluded": 1, "unknown": 0}
    assert report["published"] is report["applied"] is report["source_identity_authenticated"] is False
    hit, negative = report["reviews"]
    assert hit["status"] == "candidate" and hit["original"]["pointer"] == "/message/items/0"
    assert hit["original"]["sha256"] != hit["update"]["sha256"]
    assert negative["status"] == "excluded" and negative["assertions"] == 2
    assert negative["update"]["page"] == 2 and negative["reason"] == "not_correction"


@pytest.mark.parametrize("mode", ["same_day", "boolean", "bad_day", "bad_issn", "different_journal",
                                  "self", "missing", "unknown_kind", "no_publisher", "mixed_type", "mixed_doi",
                                  "bad_link", "source_overlap", "invalid_doi"])
def test_uncertain_rows_do_not_poison_valid_neighbours(tmp_path, capsys, mode):
    row = _change(3)
    link = row["update-to"][0]
    if mode in {"same_day", "partial", "boolean", "bad_day"}:
        row["published"]["date-parts"] = [{"same_day": [2023, 2, 1], "partial": [2024, 2],
                                            "boolean": [2024, True, 1], "bad_day": [2024, 2, 30]}[mode]]
    elif mode in {"bad_issn", "different_journal"}:
        row["ISSN"] = ["1475-9277" if mode == "bad_issn" else "2045-2322"]
    elif mode in {"self", "missing", "source_overlap"}:
        link["DOI"] = {"self": row["DOI"], "missing": "10.5678/88", "source_overlap": "10.1234/base"}[mode]
    elif mode == "unknown_kind":
        link["type"] = "new_version"
    elif mode == "no_publisher":
        link["source"] = "retraction-watch"
    elif mode in {"mixed_type", "mixed_doi"}:
        other = deepcopy(link)
        other["type" if mode == "mixed_type" else "DOI"] = "retraction" if mode == "mixed_type" else "10.5678/8"
        row["update-to"].append(other)
    elif mode == "bad_link":
        row["update-to"] = []
    else:
        row["DOI"] = "invalid"
    report = _run(tmp_path, capsys, [_page([row, _change()])])
    invalid, valid = report["reviews"]
    assert invalid["status"] == "unknown" and invalid["reason"]
    assert valid["status"] == "candidate" and valid["update"]["pointer"] == "/message/items/1"


@pytest.mark.parametrize("failure", ["parents", "updates", "status", "format", "too_many"])
def test_invalid_page_blocks_whole_batch(tmp_path, capsys, failure):
    bad = _page([_change(3)])
    if failure == "status":
        bad["status"] = "failed"
    elif failure == "format":
        bad["message-type"] = "work"
    elif failure == "too_many":
        bad = _page([_change(i + 3) for i in range(129)])
    report = _run(tmp_path, capsys, [_page([_change()]), bad], broken=failure)
    assert report["status"] == "unverified" and "reviews" not in report


def test_duplicate_identifiers_do_not_win_by_order(tmp_path, capsys):
    first, second = _change(), _change()
    second["update-to"][0]["type"] = "retraction"
    report = _run(tmp_path, capsys, [_page([first]), _page([second])])
    assert [r["reason"] for r in report["reviews"]] == ["duplicate_update"] * 2
    result = _run(tmp_path, capsys, [_page([first])], [_work(1, 2022), _work(1, 2023)])
    assert result["reviews"][0]["reason"] == "duplicate_original"


def test_multi_segment_doi_is_compared_as_one_identifier(tmp_path, capsys):
    parent = _work("1347-4065/abc001", 2023)
    update = _change("1347-4065/abc002")
    update["update-to"][0]["DOI"] = parent["DOI"].upper()
    report = _run(tmp_path, capsys, [_page([update])], [parent])
    assert report["reviews"][0]["status"] == "candidate"


@pytest.mark.parametrize("suffix", ["a//b", "a/../b", "a/./b", "a/", "/b", "a?b", "a%2fb", "a#b"])
def test_invalid_segment_is_never_resolved(tmp_path, capsys, suffix):
    report = _run(tmp_path, capsys, [_page([_change(suffix)])])
    assert report["reviews"][0]["reason"] == "invalid_update_doi"


def test_disagreeing_display_label_and_malformed_secondary_source_never_pass(tmp_path, capsys):
    first, second = _change(), _change(3)
    first["update-to"][0]["label"] = "Retraction"
    second["update-to"].append({"DOI": "10.5678/1", "type": "correction"})
    report = _run(tmp_path, capsys, [_page([first, second])])
    assert [r["reason"] for r in report["reviews"]] == ["conflicting_label", "malformed_assertion"]


def test_journal_match_uses_valid_overlap_not_position(tmp_path, capsys):
    parent = _work(1, 2023)
    parent["ISSN"] = ["2045-2322", "1475-9276"]
    row = _change()
    row["update-to"][0].update(type="erratum", label="Erratum")
    result = _run(tmp_path, capsys, [_page([row])], [parent])
    assert result["reviews"][0]["event"] == "erratum"
    assert result["counts"]["candidate"] == 1

def test_real_publisher_doi_with_parentheses_is_one_identifier(tmp_path, capsys):
    parent = _work("S0140-6736(20)31180-6", 2023)
    update = _change("S0140-6736(20)31324-6")
    update["update-to"][0]["DOI"] = parent["DOI"]
    report = _run(tmp_path, capsys, [_page([update])], [parent])
    assert report["status"] == "review"
    assert report["reviews"][0]["status"] == "candidate"
    assert report["reviews"][0]["event"] == "correction"


def test_partial_month_dates_are_compared_conservatively(tmp_path, capsys):
    parent = _work(1, 2024)
    parent["published"] = {"date-parts": [[2024, 2]]}
    row = _change()
    row["published"] = {"date-parts": [[2024, 3]]}
    report = _run(tmp_path, capsys, [_page([row])], [parent])
    assert report["reviews"][0]["status"] == "candidate"
    row["published"] = {"date-parts": [[2024, 2]]}
    ambiguous = _run(tmp_path, capsys, [_page([row])], [parent])
    assert ambiguous["reviews"][0]["status"] == "unknown"
    assert ambiguous["reviews"][0]["reason"] == "date_or_scope_unverified"
