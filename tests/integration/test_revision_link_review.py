"""Opt-in local, evidence-backed review, independent of the ordinary projection."""
from __future__ import annotations

import hashlib
import json
from copy import deepcopy

import pytest

from omnicrawler.cli import main


def documents():
    common = ["district:authority-8", "2026", "project-42"]
    source = {"source": "portal-a", "document": "doc-007", "version": "v01", "kind": "original",
              "predecessor": None,
              "rows": [{"key": [*common, lot], "parent_row": None, "values": {"deadline": "2026-10-01"}}
                       for lot in ("01", "02", "03")]}
    correction = {"source": "portal-b", "document": "corr-009", "version": "v02", "kind": "correction",
                  "predecessor": ["portal-a", "doc-007", "v01"],
                  "rows": [{"key": [*common, "02"], "parent_row": 2, "values": {"deadline": "2026-10-09"}}]}
    return source, correction


def encode(root, pair):
    revisions, manifest = [], {}
    for name, parent, material in zip(("r0", "r1"), (None, "r0"), pair, strict=True):
        data = json.dumps(material, ensure_ascii=False).encode("utf-8")
        manifest[name] = f"receipt-{name}.json"
        (root / manifest[name]).write_bytes(data)
        writes = [{"key": row["key"], "values": row["values"],
                   "locators": {field: f"/rows/{i}/values/{field}" for field in row["values"]}}
                  for i, row in enumerate(material["rows"])]
        revisions.append({"revision": name, "parent": parent, "writes": writes,
                          "evidence": {"source": material["source"], "sha256": hashlib.sha256(data).hexdigest()}})
    return {"schema_version": 1, "base_revision": "r0", "revisions": revisions}, manifest


def cli(root, capsys, bundle, manifest, *extra, review=True):
    fixture, paths = root / "history.json", root / "manifest.json"
    fixture.write_text(json.dumps(bundle), encoding="utf8")
    paths.write_text(json.dumps(manifest), encoding="utf8")
    args = ["delivery", "revision-preview", str(fixture), "--materials", str(paths)]
    snapshot = {p.name: p.read_bytes() for p in root.iterdir() if p.is_file()}
    main([*args, *extra, *(["--review-links"] if review else [])])
    captured = capsys.readouterr()
    assert snapshot == {p.name: p.read_bytes() for p in root.iterdir() if p.is_file()}
    if review:
        for private in ("portal-a", "project-42", "authority-8", "doc-007", "2026-10", "receipt-r", "private-key"):
            assert private not in captured.out + captured.err
    return json.loads(captured.out)


def test_link_points_only_to_second_lot_and_does_not_replace_default_projection(tmp_path, capsys):
    bundle, manifest = encode(tmp_path, documents())
    plain = cli(tmp_path, capsys, bundle, manifest, review=False)
    assert plain["status"] == "ready_for_review" and plain["source_bytes_verified"]
    assert len(plain["records"]) == 3 and "links" not in plain
    report = cli(tmp_path, capsys, bundle, manifest)
    assert report["status"] == "candidates_for_review" and not report["unresolved"]
    assert report["links"] == [{"parent_row": 2, "child_row": 1, "changed_fields": 1}]
    assert report["evidence"] == [{"sha256": r["evidence"]["sha256"], "rows": len(r["writes"])}
                                   for r in bundle["revisions"]]
    assert not report["source_identity_authenticated"] and not report["applied"] and not report["published"]
    assert cli(tmp_path, capsys, bundle, manifest, review=False) == plain


def test_repeat_reorder_and_split_keep_independent_receipts(tmp_path, capsys):
    pair = documents()
    second = pair[1]["rows"][0]
    first = deepcopy(second)
    first["key"][-1], first["parent_row"] = "01", 1
    pair[1]["rows"].append(first)
    bundle, manifest = encode(tmp_path, pair)
    report = cli(tmp_path, capsys, bundle, manifest)
    assert [row["parent_row"] for row in report["links"]] == [2, 1]
    bundle["revisions"] = list(reversed(bundle["revisions"] * 2))
    repeated = cli(tmp_path, capsys, bundle, manifest)
    for field in ("unresolved", "evidence", "status", "links"):
        assert report[field] == repeated[field]
    first["parent_row"] = None
    divided = cli(tmp_path, capsys, *encode(tmp_path, pair))
    assert divided["links"] == report["links"][:1]
    assert divided["status"] == "partial" and divided["unresolved"] == [
        {"child_row": 2, "reason": "parent_row_unknown"}]
    assert len(divided["evidence"]) == 2 and divided["evidence"][0] == report["evidence"][0]


@pytest.mark.parametrize(("part", "wrong"), [
    (0, "another:authority-8"), (0, "district:authority-9"), (0, "authority-8"), (1, "2025"),
    (1, "26"), (2, "project-43"), (2, "PROJECT-42"), (3, "2"), (3, "03"), (3, "unknown"), (3, "*"),
])
def test_wrong_or_incomplete_scope_is_not_a_cross_site_link(tmp_path, capsys, part, wrong):
    pair = documents()
    pair[1]["rows"][0]["key"][part] = wrong
    assert_unresolved(cli(tmp_path, capsys, *encode(tmp_path, pair)))


def assert_unresolved(report):
    assert report["status"] == "unresolved" and not report["links"] and not report["applied"]
    assert report["unresolved"]


@pytest.mark.parametrize("index", [0, 1, 2])
def test_another_named_source_document_or_version_does_not_link(tmp_path, capsys, index):
    pair = documents()
    pair[1]["predecessor"][index] = "different"
    assert_unresolved(cli(tmp_path, capsys, *encode(tmp_path, pair)))


@pytest.mark.parametrize("pointer", [None, 1, 3, 4, 0, -1, False, True, 2.0, "2"])
def test_explicit_original_row_is_required(tmp_path, capsys, pointer):
    pair = documents()
    pair[1]["rows"][0]["parent_row"] = pointer
    assert_unresolved(cli(tmp_path, capsys, *encode(tmp_path, pair)))


@pytest.mark.parametrize("defect", [
    "repost", "same_origin", "unknown_origin", "alias", "same_id_version", "no_parent", "no_change",
    "no_scope", "extra_field", "empty", "non_text", "blank", "invalid_common_year", "invalid_common_authority",
    "unknown_common_lot", "duplicate", "ambiguous_parent", "broken", "stale",
    "different_bytes", "wrong_evidence_source", "wrong_locator", "wrong_cell", "wrong_type", "wrong_key",
    "missing_manifest_entry", "duplicate_json", "extra_manifest", "bad_material", "bad_digest", "oversize",
])
def test_unverified_or_competing_claims_do_not_create_links(tmp_path, capsys, defect):
    pair = documents()
    original, follow = pair
    after = follow["rows"][0]
    if defect == "repost":
        follow["kind"] = "repost"
    if defect in ("same_origin", "unknown_origin", "alias"):
        follow["source"] = {"same_origin": "portal-a", "unknown_origin": "unknown", "alias": "PORTAL-A"}[defect]
    if defect == "same_id_version":
        follow.update(document=original["document"], version=original["version"])
    if defect == "no_parent":
        follow["predecessor"] = None
    if defect == "no_change":
        after["values"] = original["rows"][1]["values"]
    if defect == "no_scope":
        after["key"].pop()
    if defect == "extra_field":
        after["values"]["other"] = "new"
    if defect in ("empty", "non_text", "blank"):
        after["values"]["deadline"] = {"empty": None, "non_text": 3, "blank": "  "}[defect]
    if defect in ("invalid_common_year", "invalid_common_authority", "unknown_common_lot"):
        i, val = {"invalid_common_year": (1, "26"), "invalid_common_authority": (0, "name"),
                  "unknown_common_lot": (3, "unknown")}[defect]
        original["rows"][1]["key"][i] = after["key"][i] = val
    if defect == "duplicate":
        follow["rows"].append(deepcopy(after))
    bundle, manifest = encode(tmp_path, pair)
    current = bundle["revisions"][1]
    write = current["writes"][0]
    path = tmp_path / manifest["r1"]
    if defect == "ambiguous_parent":
        bundle["revisions"].append({**current, "parent": None})
    if defect == "broken":
        current["parent"] = "absent"
    if defect == "stale":
        path.unlink()
    if defect == "different_bytes":
        path.write_bytes(path.read_bytes() + b" ")
    if defect == "wrong_evidence_source":
        current["evidence"]["source"] = "portal-c"
    if defect == "wrong_locator":
        write["locators"]["deadline"] = "/rows/2/values/deadline"
    if defect == "wrong_cell":
        write["values"]["deadline"] = "other"
    if defect == "wrong_type":
        write["values"]["deadline"] = True
    if defect == "wrong_key":
        write["key"][3] = "01"
    if defect == "missing_manifest_entry":
        del manifest["r1"]
    if defect == "extra_manifest":
        manifest["other"] = manifest["r1"]
    if defect in ("bad_material", "duplicate_json", "oversize"):
        raw = {"bad_material": b"[]", "duplicate_json": b'{"private-key":1,"private-key":2}'}.get(defect)
        path.write_bytes(raw if raw is not None else path.read_bytes().ljust(2 * 1024 * 1024 + 1))
        current["evidence"]["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    if defect == "bad_digest":
        current["evidence"]["sha256"] = "0" * 64
    assert_unresolved(cli(tmp_path, capsys, bundle, manifest))


def test_cannot_silently_override_a_material_manifest(tmp_path, capsys):
    bundle, manifest = encode(tmp_path, documents())
    again = str(tmp_path / "manifest.json")
    assert_unresolved(cli(tmp_path, capsys, bundle, manifest, "--materials", again))
    assert cli(tmp_path, capsys, bundle, manifest, "--materials", again, review=False)["source_bytes_verified"]


def test_selection_withdraws_one_local_link_without_touching_either_source(tmp_path, capsys):
    pair = documents()
    extra = deepcopy(pair[1]["rows"][0])
    extra["key"][-1], extra["parent_row"] = "03", 3
    pair[1]["rows"].append(extra)
    bundle, manifest = encode(tmp_path, pair)
    full = cli(tmp_path, capsys, bundle, manifest)
    assert [row["parent_row"] for row in full["links"]] == [2, 3]
    bundle["selection"] = {"keys": [extra["key"]]}
    filtered = cli(tmp_path, capsys, bundle, manifest)
    assert filtered["links"] == full["links"][1:] and filtered["evidence"] == full["evidence"]
    assert not filtered["unresolved"] and filtered["excluded"] == [{"child_row": 1, "parent_row": 2}]
    bundle["selection"] = {"keys": []}
    empty = cli(tmp_path, capsys, bundle, manifest)
    assert not empty["links"] and len(empty["excluded"]) == 2 and not empty["unresolved"]
    del bundle["selection"]
    assert cli(tmp_path, capsys, bundle, manifest) == full


@pytest.mark.parametrize("selection", [
    {"fields": ["deadline"]}, {"keys": [["another", "year", "id", "lot"]]},
    {"keys": [["district:authority-8", "2026", "project-42", "03"]]},
    {"keys": [["district:authority-8", "2026", "project-42", lot] for lot in ("02", "03")]},
    {"keys": [["district:authority-8", "2026", "project-42", "02"]] * 2},
])
def test_unsupported_or_inapplicable_selection_is_never_widened(tmp_path, capsys, selection):
    bundle, manifest = encode(tmp_path, documents())
    bundle["selection"] = selection
    assert_unresolved(cli(tmp_path, capsys, bundle, manifest))


@pytest.mark.parametrize("case", ["alias", "unknown_value", "ambiguous_year", "origin_pointer", "changed_scope"])
def test_ambiguity_refused_even_with_matching_material_hash(tmp_path, capsys, case):
    before, after = documents()
    if case == "alias":
        after["source"] = "portal-a."
    if case == "unknown_value":
        after["rows"][0]["values"]["deadline"] = "unknown"
    if case == "ambiguous_year":
        before["rows"][1]["key"][1] = after["rows"][0]["key"][1] = "２０２６"
    if case == "origin_pointer":
        before["rows"][0]["parent_row"] = 2
    if case == "changed_scope":
        before["rows"].reverse()
        after["rows"][0]["parent_row"] = 1
    assert_unresolved(cli(tmp_path, capsys, *encode(tmp_path, (before, after))))


def test_source_files_are_verified_from_the_same_read_and_manifest_is_required(tmp_path, capsys, monkeypatch):
    from pathlib import Path

    bundle, manifest = encode(tmp_path, documents())
    inputs = {tmp_path / name: 0 for name in manifest.values()}
    original = Path.open

    def counted(path, *args, **kwargs):
        if path in inputs and args[:1] == ("rb",):
            inputs[path] += 1
        return original(path, *args, **kwargs)

    (tmp_path / "input.json").write_text(json.dumps(bundle), encoding="utf8")
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf8")
    monkeypatch.setattr(Path, "open", counted)
    args = ["delivery", "revision-preview", str(tmp_path / "input.json"), "--review-links"]
    main(args)
    assert_unresolved(json.loads(capsys.readouterr().out))
    assert not any(inputs.values())
    main([*args, "--materials", str(tmp_path / "manifest.json")])
    assert json.loads(capsys.readouterr().out)["status"] == "candidates_for_review"
    assert list(inputs.values()) == [1, 1]


@pytest.mark.parametrize("first", [True, False])
def test_repeated_revision_with_other_row_order_never_selects_the_last_copy(tmp_path, capsys, first):
    bundle, manifest = encode(tmp_path, documents())
    reordered = deepcopy(bundle["revisions"][0])
    reordered["writes"].reverse()
    bundle["revisions"].insert(0 if first else 2, reordered)
    assert_unresolved(cli(tmp_path, capsys, bundle, manifest))


@pytest.mark.parametrize("file", ["history.json", "manifest.json", "receipt-r1.json"])
def test_local_review_declines_ambiguous_file_origins(tmp_path, capsys, monkeypatch, file):
    from pathlib import Path

    bundle, manifest = encode(tmp_path, documents())
    original = Path.is_junction
    monkeypatch.setattr(Path, "is_junction", lambda self: self.name == file or original(self))
    assert_unresolved(cli(tmp_path, capsys, bundle, manifest))


def test_unselected_unsupported_pointer_is_still_reported(tmp_path, capsys):
    pair = documents()
    invalid = deepcopy(pair[1]["rows"][0])
    invalid["key"][-1] = "03"
    pair[1]["rows"].append(invalid)
    bundle, manifest = encode(tmp_path, pair)
    bundle["selection"] = {"keys": [pair[1]["rows"][0]["key"]]}
    report = cli(tmp_path, capsys, bundle, manifest)
    assert len(report["links"]) == 1 and not report["excluded"]
    assert report["unresolved"] == [{"child_row": 2, "reason": "scope_mismatch"}]


@pytest.mark.parametrize("value", ["N/A", "\u3000n/A\t", " - "])
@pytest.mark.parametrize("position", ["original", "correction", "outside_selection", "empty_selection"])
def test_link_review_rejects_placeholder_text_before_selection(tmp_path, capsys, position, value):
    before, after = documents()
    row = before["rows"][1] if position == "original" else after["rows"][0]
    if position == "outside_selection":
        row = deepcopy(row)
        row["key"][-1], row["parent_row"] = "03", 3
        after["rows"].append(row)
    row["values"]["deadline"] = value
    bundle, manifest = encode(tmp_path, (before, after))
    if position == "outside_selection":
        bundle["selection"] = {"keys": [after["rows"][0]["key"]]}
    elif position == "empty_selection":
        bundle["selection"] = {"keys": []}
    review = cli(tmp_path, capsys, bundle, manifest)
    assert_unresolved(review)
    assert review["unresolved"] == [{"reason": "unsupported_or_mismatched_receipt"}]
    assert not review["excluded"] and not review["published"]


@pytest.mark.parametrize("value", ["N/A-1", "north/south", "phase-2", "-1"])
def test_link_review_preserves_real_text_with_punctuation(tmp_path, capsys, value):
    pair = documents()
    pair[1]["rows"][0]["values"]["deadline"] = value
    report = cli(tmp_path, capsys, *encode(tmp_path, pair))
    assert report["status"] == "candidates_for_review"
    assert report["links"] == [{"child_row": 1, "parent_row": 2, "changed_fields": 1}]
    assert not report["applied"] and not report["published"]


def test_ordinary_revision_preview_still_preserves_placeholder_text(tmp_path, capsys):
    pair = documents()
    pair[1]["rows"][0]["values"]["deadline"] = "N/A"
    bundle, manifest = encode(tmp_path, pair)
    plain = cli(tmp_path, capsys, bundle, manifest, review=False)
    assert plain["status"] == "ready_for_review" and plain["source_bytes_verified"]
    assert plain["changes"][0]["after"]["value"] == "N/A"
    assert not plain["published"] and "links" not in plain
