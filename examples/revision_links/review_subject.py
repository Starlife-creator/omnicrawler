"""Review one locally declared subject change. No network, automatic application or source authentication.

Usage (from the repository, with src on PYTHONPATH):
    python -B examples/revision_links/review_subject.py /path/to/binding.json SHA256_OF_CHECKED_BINDING

Use a private, quiescent local directory. Supply the original UTF-8 materials described in
docs/DATA_DELIVERY.md (revision-preview --review-links). Use a as base and b as correction,
no selection, files.json = {"a":"original.json","b":"change.json"}. revisions.json binds
their exact bytes, keys, values and locators. Do not generate new receipts from titles or URLs.
Each row has exactly two text values: a calendar date (YYYY-MM-DD) or nonnegative count
(no leading zeroes, at most 12 digits), and publication time (YYYY-MM-DDThh:mm:ssZ or
an explicit +/-hh:mm offset). 1-32 original rows in one project, one corrected row.

Check the map, roles, publication semantics and evidence independently before pinning:
{"version":1,"revisions_sha256":"<sha256 of revisions.json>",
 "original":["portal-a","doc-007","v01"],"correction":["portal-b","corr-009","v02"],
 "key":["district:authority-8","2026","project-42","02"],
 "field":"deadline","type":"date","published":"issued_at","as_of":"2026-09-13T10:00:00+08:00"}
Use type "count" for integer counts. Field names are distinct lowercase identifiers.
The operator-approved as_of (same timestamp format) bounds both publication instants,
not a future delivery deadline. The system clock only rejects an as_of in the future.
An approved cutoff does not authenticate a publisher or confirm real-world publication.
Limits: binding 4 KiB, revisions 64 KiB, files 512 B, each original 32 KiB. Ordinary files only.
A candidate (exit 0) still needs review; otherwise abstain (exit 2). No real-world effect,
publisher identity, absence of other revisions or completeness can be inferred.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from omnicrawler.services.coverage_inputs import _read
from omnicrawler.services.delivery_views import load_unique_json
from omnicrawler.services.revision_links import review_revision_links

_FILES = {"a": "original.json", "b": "change.json"}
_FIELDS = {"version", "revisions_sha256", "original", "correction", "key", "field", "type", "published", "as_of"}
_ISO = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
                  r"(?:Z|[+-](?:(?:0[0-9]|1[0-3]):[0-5][0-9]|14:00))")


class _AbstainError(ValueError):
    pass


def _require(ok: object, reason: str) -> None:
    if not ok:
        raise _AbstainError(reason)


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _material(path: Path, cap: int) -> bytes:
    _require(path.lstat().st_nlink == 1, "linked_input")
    return _read(str(path), cap).encode("utf-8")


def _binding(name: str, pin: str) -> dict[str, Any]:
    _require(Path(name).name == "binding.json" and re.fullmatch("[a-f0-9]{64}", pin), "binding_required")
    # Validate the original path spelling and local drive before inspecting any sibling.
    raw = _read(name, 4096).encode("utf-8")
    _require(Path(name).lstat().st_nlink == 1 and _sha(raw) == pin, "binding_mismatch")
    spec = load_unique_json(raw)
    _require(isinstance(spec, dict) and set(spec) == _FIELDS and type(spec["version"]) is int
             and spec["version"] == 1 and re.fullmatch("[a-f0-9]{64}", spec["revisions_sha256"]),
             "invalid_binding")
    for role, size in (("original", 3), ("correction", 3), ("key", 4)):
        _require(isinstance(spec[role], list) and len(spec[role]) == size
                 and all(isinstance(part, str) for part in spec[role]), "invalid_binding")
    _require(spec["type"] in ("date", "count") and spec["field"] != spec["published"]
             and all(re.fullmatch("[a-z][a-z0-9_]{0,31}", spec[k]) for k in ("field", "published")),
             "invalid_binding")
    return spec


def _instant(text: str) -> datetime:
    _require(_ISO.fullmatch(text) and not text.endswith("-00:00"), "ambiguous_publication")
    return datetime.fromisoformat(text)


def _check_subject(spec: dict[str, Any], before: dict[str, Any], after: dict[str, Any], row: int) -> None:
    field, stamp = spec["field"], spec["published"]
    for role, material in (("original", before), ("correction", after)):
        _require(material["kind"] == role and [material[k] for k in ("source", "document", "version")]
                 == spec[role], "outside_target")
        for item in material["rows"]:
            values = item["values"]
            _require(item["key"][:3] == spec["key"][:3], "outside_target")
            _require(set(values) == {field, stamp}, "unexpected_fields")
            if spec["type"] == "date":
                _require(date.fromisoformat(values[field]).isoformat() == values[field], "invalid_date")
            else:
                _require(re.fullmatch("0|[1-9][0-9]{0,11}", values[field]), "invalid_count")
    _require(before["predecessor"] is None and after["predecessor"] == spec["original"], "wrong_prior")
    prior, change = before["rows"][row - 1], after["rows"][0]
    _require(change["parent_row"] == row and change["key"] == prior["key"] == spec["key"], "outside_target")
    _require(len({item["values"][stamp] for item in before["rows"]}) == 1, "ambiguous_publication")
    old, new = prior["values"], change["values"]
    issued = _instant(new[stamp])
    _require(_instant(old[stamp]) < issued, "not_later")
    _require(issued <= _instant(spec["as_of"]), "after_cutoff")
    _require(old[field] != new[field], "subject_unchanged")


def _review(name: str, pin: str) -> dict[str, Any]:
    spec = _binding(name, pin)
    _require(_instant(spec["as_of"]) <= datetime.now(UTC), "future_cutoff")
    root = Path(name).absolute().parent
    revisions, manifest = root / "revisions.json", root / "files.json"
    raw = _material(revisions, 64 * 1024)
    _require(_sha(raw) == spec["revisions_sha256"], "revision_mismatch")
    plan = load_unique_json(raw)
    _require(set(plan) == {"schema_version", "base_revision", "revisions"} and plan["base_revision"] == "a"
             and isinstance(plan["revisions"], list) and len(plan["revisions"]) == 2
             and {r["revision"] for r in plan["revisions"]} == {"a", "b"}, "single_pair_required")
    listing = _material(manifest, 512)
    _require(load_unique_json(listing) == _FILES, "fixed_manifest_required")
    expected = {rev["revision"]: rev["evidence"]["sha256"] for rev in plan["revisions"]}
    pair = [_material(root / f, 32 * 1024) for f in _FILES.values()]
    _require([_sha(doc) for doc in pair] == [expected["a"], expected["b"]], "material_mismatch")
    # Same source service as delivery revision-preview --review-links --materials.
    # Bind the result to our exact pre-read bytes, never to caller-supplied labels alone.
    report = review_revision_links(revisions, manifest)
    _require(report["input_sha256"] == spec["revisions_sha256"] and report["status"] == "candidates_for_review"
             and not report["unresolved"] and not report["excluded"] and len(report["links"]) == 1
             and report["source_identity_authenticated"] is report["applied"] is report["published"] is False,
             "unresolved_link")
    before, after = map(load_unique_json, pair)
    evidence = [{"sha256": _sha(body), "rows": len(doc["rows"])}
                for body, doc in zip(pair, (before, after), strict=True)]
    _require(report["evidence"] == evidence, "material_mismatch")
    link = report["links"][0]
    row = link["parent_row"]
    _require(1 <= row <= len(before["rows"]) <= 32 and len(after["rows"]) == link["child_row"] == 1,
             "single_pair_required")
    _check_subject(spec, before, after, row)
    _require(_binding(name, pin) == spec and _material(revisions, 64 * 1024) == raw
             and _material(manifest, 512) == listing
             and all(_material(root / f, 32 * 1024) == body
                     for f, body in zip(_FILES.values(), pair, strict=True)), "input_changed")
    return {"status": "candidate_for_review", "parent_row": row, "child_row": 1,
            "binding_sha256": pin, "revisions_sha256": spec["revisions_sha256"], "evidence": evidence}


def main(args: list[str]) -> int:
    try:
        _require(len(args) == 2, "binding_required")
        result = _review(args[0], args[1])
    except _AbstainError as exc:
        result = {"status": "abstain", "reason": str(exc)}
    except (OSError, ValueError, TypeError, KeyError, IndexError, RecursionError, OverflowError):
        result = {"status": "abstain", "reason": "invalid_local_input"}
    print(json.dumps({**result, "scope": "local_materials_only", "source_identity_authenticated": False,
                      "applied": False, "published": False}))
    return 0 if result["status"] == "candidate_for_review" else 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
