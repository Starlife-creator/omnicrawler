"""An optional local targeting example, not a change to generic link previews."""
from __future__ import annotations

import hashlib
import json
import runpy
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from omnicrawler.cli import main

_SCRIPT = Path(__file__).resolve().parents[2] / "examples/revision_links/review_subject.py"


class _ReadClock(datetime):
    @classmethod
    def now(cls, tz=None):
        assert tz is UTC
        return datetime(2026, 9, 13, 0, 0, tzinfo=UTC)


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _write(path, value):
    # Noncanonical bytes including UTF-8 CRLF must survive every reader.
    raw = (json.dumps(value, ensure_ascii=False, indent=2).replace("\n", "\r\n") + "\r\n").encode()
    path.write_bytes(raw)
    return _sha(raw)


def _case(root, issue="", *, counts=False):
    original = ["portal-a", "doc-007", "v01"]
    correction = ["portal-b", "corr-009", "v02"]
    key = ["district:authority-8", "2026", "project-42"]
    name, old, new = ("enrolled", "0", "39") if counts else ("deadline", "2026-10-01", "2026-10-09")
    stamp = "2026-09-11T10:00:00+01:00"
    before: dict[str, Any] = {"source": original[0], "document": original[1], "version": original[2], "kind": "original",
              "predecessor": None, "rows": [
                  {"key": [*key, slot], "parent_row": None, "values": {name: old, "issued": stamp}}
                  for slot in ("01", "02", "03")
              ]}
    row: dict[str, Any] = {"key": [*key, "02"], "parent_row": 2,
           "values": {name: new, "issued": "2026-09-12T07:00:00Z"}}
    after: dict[str, Any] = {"source": correction[0], "document": correction[1], "version": correction[2], "kind": "correction",
             "predecessor": list(original), "rows": [row]}
    match issue:
        case "future_publication":
            row["values"]["issued"] = "2199-02-03T19:22:00Z"
        case "future_deadline":
            row["values"][name] = "2199-02-03"
        case "time_only":
            row["values"][name] = old
        case "earlier":
            row["values"]["issued"] = "2026-09-11T11:00:00+03:00"
        case "equal":
            row["values"]["issued"] = "2026-09-11T09:00:00Z"
        case "unknown_zone":
            row["values"]["issued"] = "2026-09-12T10:00:00-00:00"
        case "no_zone":
            row["values"]["issued"] = "2026-09-12T10:00:00"
        case "mixed":
            before["rows"][0]["values"]["issued"] = "2026-09-01T10:00:00Z"
        case "repost":
            after["kind"] = "repost"
        case "previous_version":
            after["predecessor"][2] = "v05"
        case "wrong_row":
            row["parent_row"] = 3
        case "invalid":
            row["values"][name] = "039" if counts else "2026-02-30"
        case "additional_field":
            for item in [*before["rows"], row]:
                item["values"]["other"] = "secret-subject"
        case "mixed_scope":
            before["rows"][0]["key"][2] = "project-43"
    revisions, listing = [], {}
    for rev, doc, filename in (("a", before, "original.json"), ("b", after, "change.json")):
        digest = _write(root / filename, doc)
        listing[rev] = filename
        writes = [{"key": r["key"], "values": r["values"],
                   "locators": {field: f"/rows/{i}/values/{field}" for field in r["values"]}}
                  for i, r in enumerate(doc["rows"])]
        revisions.append({"revision": rev, "parent": "a" if rev == "b" else None, "writes": writes,
                          "evidence": {"source": doc["source"], "sha256": digest}})
    bundle: dict[str, Any] = {"schema_version": 1, "base_revision": "a", "revisions": revisions[::-1]}
    if issue == "filter":
        bundle["selection"] = {"keys": [[*key, "02"]]}
    _write(root / "files.json", listing)
    return {"version": 1, "revisions_sha256": _write(root / "revisions.json", bundle),
            "original": original, "correction": correction, "key": [*key, "02"],
            "field": name, "type": "count" if counts else "date", "published": "issued",
            "as_of": "2026-09-12T08:00:00+01:00"}


def _run(root, capsys, pin, ok=False, extra=()):
    def snapshot():
        return {p.name: (_sha(p.read_bytes()), p.stat().st_mtime_ns) for p in root.iterdir()}

    before = snapshot()
    args = [str(_SCRIPT), str(root / "binding.json"), pin, *extra]
    with patch.object(sys, "argv", args), pytest.raises(SystemExit) as stop:
        with patch("datetime.datetime", _ReadClock):
            runpy.run_path(str(_SCRIPT), run_name="__main__")
    captured = capsys.readouterr()
    assert stop.value.code == (0 if ok else 2)
    assert not captured.err and snapshot() == before
    for private in ("secret-subject", "project-42", "district:", "portal-", "2026-09-", "binding.json"):
        assert private not in captured.out
    result = json.loads(captured.out)
    assert result["scope"] == "local_materials_only"
    assert result["source_identity_authenticated"] is result["applied"] is result["published"] is False
    if not ok:
        assert result["status"] == "abstain" and not {"evidence", "parent_row", "child_row"}.intersection(result)
    return result


def _plain(root, capsys):
    main(["delivery", "revision-preview", str(root / "revisions.json"), "--review-links",
          "--materials", str(root / "files.json")])
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("counts", [False, True])
def test_bound_subject_has_exact_cli_evidence_and_affected_row(tmp_path, capsys, counts):
    spec = _case(tmp_path, counts=counts)
    pin = _write(tmp_path / "binding.json", spec)
    normal = _plain(tmp_path, capsys)
    report = _run(tmp_path, capsys, pin, ok=True)
    assert report["status"] == "candidate_for_review" and report["binding_sha256"] == pin
    assert report["parent_row"] == 2 and report["child_row"] == 1
    assert report["revisions_sha256"] == normal["input_sha256"] == spec["revisions_sha256"]
    assert report["evidence"] == normal["evidence"] == [
        {"sha256": _sha((tmp_path / name).read_bytes()), "rows": rows}
        for name, rows in (("original.json", 3), ("change.json", 1))
    ]


@pytest.mark.parametrize(("issue", "reason"), [
    ("time_only", "subject_unchanged"), ("earlier", "not_later"), ("equal", "not_later"),
    ("outside", "outside_target"), ("role", "outside_target"), ("field", "unexpected_fields"),
    ("no_zone", "ambiguous_publication"), ("unknown_zone", "ambiguous_publication"),
    ("mixed", "ambiguous_publication"), ("additional_field", "unexpected_fields"),
    ("mixed_scope", "outside_target"),
])
def test_generic_text_change_is_not_necessarily_a_target_change(tmp_path, capsys, issue, reason):
    spec = _case(tmp_path, issue)
    if issue == "outside":
        spec["key"][-1] = "2"  # not 02
    elif issue == "role":
        spec["correction"][2] = "v03"
    elif issue == "field":
        spec["field"] = "other"
    pin = _write(tmp_path / "binding.json", spec)
    generic = _plain(tmp_path, capsys)
    assert generic["status"] == "candidates_for_review" and len(generic["links"]) == 1
    assert _run(tmp_path, capsys, pin)["reason"] == reason
    assert _plain(tmp_path, capsys) == generic


@pytest.mark.parametrize("issue", [
    "wrong_row", "repost", "previous_version", "filter", "invalid", "wrong_type", "field_alias", "version",
    "unexpected", "duplicate", "swapped", "changed", "missing", "oversize", "stale_binding", "stale_revision",
])
def test_declined_even_if_declared(tmp_path, capsys, issue):
    spec = _case(tmp_path, issue)
    if issue == "wrong_type":
        spec["type"] = "count"
    elif issue == "field_alias":
        spec["field"] = spec["published"]
    elif issue == "version":
        spec["version"] = True
    elif issue == "unexpected":
        spec["url"] = "https://example.invalid/secret-subject"
    pin = _write(tmp_path / "binding.json", spec)
    match issue:
        case "duplicate":
            raw = (tmp_path / "binding.json").read_bytes().replace(b"{", b'{"version":1,', 1)
            (tmp_path / "binding.json").write_bytes(raw)
            pin = _sha(raw)
        case "swapped":
            _write(tmp_path / "files.json", {"a": "change.json", "b": "original.json"})
        case "changed":
            old = tmp_path / "original.json"
            old.write_bytes(old.read_bytes() + b" ")
        case "missing":
            (tmp_path / "files.json").unlink()
        case "oversize":
            (tmp_path / "change.json").write_bytes(b" " * 32769)
        case "stale_binding":
            pin = "f" * 64
        case "stale_revision":
            _write(tmp_path / "revisions.json", {})
    _run(tmp_path, capsys, pin)


def test_invalid_count_and_extra_command_line_arguments(tmp_path, capsys):
    spec = _case(tmp_path, "invalid", counts=True)
    pin = _write(tmp_path / "binding.json", spec)
    assert _run(tmp_path, capsys, pin)["reason"] == "invalid_count"
    assert _run(tmp_path, capsys, pin, extra=("secret-subject",))["reason"] == "binding_required"


def test_material_replaced_during_review_is_not_reported_as_current(tmp_path, monkeypatch, capsys):
    from omnicrawler.services import revision_links

    spec = _case(tmp_path)
    pin = _write(tmp_path / "binding.json", spec)
    original = revision_links.review_revision_links

    def update_after_review(bundle, manifest):
        report = original(bundle, manifest)
        assert report["status"] == "candidates_for_review"
        (tmp_path / "change.json").write_text("{}", encoding="utf-8")
        return report

    monkeypatch.setattr(revision_links, "review_revision_links", update_after_review)
    with patch("datetime.datetime", _ReadClock):
        entry = runpy.run_path(str(_SCRIPT))["main"]
    assert entry([str(tmp_path / "binding.json"), pin]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["reason"] == "input_changed" and "evidence" not in result


@pytest.mark.parametrize("counts", [True, False])
def test_future_publication_is_not_a_present_candidate(tmp_path, capsys, counts):
    spec = _case(tmp_path, "future_publication", counts=counts)
    pin = _write(tmp_path / "binding.json", spec)
    assert _plain(tmp_path, capsys)["status"] == "candidates_for_review"
    assert _run(tmp_path, capsys, pin)["reason"] == "after_cutoff"
    spec["as_of"] = "2199-02-04T00:00:00Z"
    pin = _write(tmp_path / "binding.json", spec)
    assert _run(tmp_path, capsys, pin)["reason"] == "future_cutoff"


@pytest.mark.parametrize("cutoff", [
    "2026-09-12T08:59:59+02:00",  # one second before the 07:00Z publication
    "2026-09-12T07:00:00", "2026-09-12T07:00:00-00:00", "2026-09-12T23:00:01-01:00", None,
])
def test_missing_ambiguous_or_out_of_window_cutoff(tmp_path, capsys, cutoff):
    spec = _case(tmp_path)
    if cutoff is None:
        del spec["as_of"]
    else:
        spec["as_of"] = cutoff
    _run(tmp_path, capsys, _write(tmp_path / "binding.json", spec))


def test_bound_is_inclusive_and_not_a_cap_on_business_dates(tmp_path, capsys):
    spec = _case(tmp_path, "future_deadline")
    pin = _write(tmp_path / "binding.json", spec)
    _run(tmp_path, capsys, pin, ok=True)
    spec["as_of"] = "2026-09-13T08:00:00+08:00"  # exactly now
    latest = _write(tmp_path / "binding.json", spec)
    assert _run(tmp_path, capsys, pin)["reason"] == "binding_mismatch"
    _run(tmp_path, capsys, latest, ok=True)
