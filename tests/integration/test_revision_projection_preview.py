"""Receipt-only revision preview across procurement, statistics and product fields."""
from __future__ import annotations

import hashlib
import json

import pytest

from omnicrawler.cli import main
from omnicrawler.review.revision_projection import preview_revisions


def _row(key, **fields):
    return {"key": list(key), "values": fields, "locators": {name: f"record/{name}" for name in fields}}


def _revision(name, parent, *rows):
    return {"revision": name, "parent": parent, "evidence": {
        "source": f"https://public.example/{name}", "sha256": hashlib.sha256(name.encode()).hexdigest()},
        "writes": list(rows)}


def _input(*revs, **selection):
    return {"schema_version": 1, "base_revision": "base", "revisions": list(revs), "selection": selection}


def test_reordered_chain_with_repeated_input_projects_only_selected_field_through_cli(tmp_path, capsys):
    a, b = ("call-01", "LOT-01"), ("call-01", "LOT-02")
    base = _revision("base", None, _row(a, deadline="2030-02-01T14:00", note="one"),
                     _row(b, deadline="2030-02-02T14:00", note="two"))
    first = _revision("first", "base", _row(b, deadline="2030-02-15T14:00"), _row(a, note="different"))
    second = _revision("second", "first", _row(b, note="later"))
    selection = {"keys": [list(b)], "fields": ["deadline"]}
    fixture = _input(second, first, base, first, **selection)
    source = tmp_path / "revisions.json"
    source.write_text(json.dumps(fixture), encoding="utf-8")
    before = source.read_bytes()
    main(["delivery", "revision-preview", str(source)])
    report = json.loads(capsys.readouterr().out)
    assert report.pop("input_sha256") == hashlib.sha256(before).hexdigest()
    assert report == preview_revisions(_input(base, first, second, **selection))
    assert report["change_counts"] == {"total_on_prefix": 3, "selected": 1}
    assert report["head_revision"] == "second"
    assert report["status"] == "ready_for_review" and report["published"] is False
    assert report["source_bytes_verified"] is False
    change, = report["changes"]
    assert change["key"] == list(b) and change["field"] == "deadline"
    assert change["before"]["value"] == "2030-02-02T14:00"
    assert change["after"]["value"] == "2030-02-15T14:00"  # no assumed timezone
    assert change["after"]["revision"] == "first"
    assert report["records"] == [{"key": list(b), "fields": {"deadline": change["after"]}}]
    assert source.read_bytes() == before and list(tmp_path.iterdir()) == [source]


def test_missing_predecessor_and_fork_leave_prior_fields_untouched():
    key = ("city", "energy-use")
    base = _revision("base", None, _row(key, amount=15))
    first = _revision("first", "base", _row(key, amount=17))
    left = _revision("a", "first", _row(key, amount=600))
    right = _revision("b", "first", _row(key, amount=700))
    broken = _revision("gap", "unknown", _row(key, amount=900))
    report = preview_revisions(_input(right, broken, base, left, first))
    assert report["status"] == "competing_successors"
    assert report["applied_to_preview"] == ["base", "first"]
    assert report["records"][0]["fields"]["amount"]["value"] == 17
    assert report["unresolved"] == [{"revision": "a", "reason": "competing_successor"},
                                   {"revision": "b", "reason": "competing_successor"},
                                   {"revision": "gap", "reason": "missing_predecessor"}]


def test_identical_id_with_conflicting_payload_cannot_choose_last_file():
    key = ("series", "2025-Q4")
    base = _revision("base", None, _row(key, estimate=15))
    first = _revision("first", "base", _row(key, estimate=17))
    conflict = _revision("first", "base", _row(key, estimate=17.0))
    assert preview_revisions(_input(base, first, conflict)) == preview_revisions(_input(conflict, first, base))
    report = preview_revisions(_input(base, first, conflict))
    assert report["head_revision"] == "base" and report["status"] == "conflicting_revision"


def test_null_preserves_explicit_presence_and_omitted_keys_are_not_removed():
    a, b = ("listing", "0007"), ("listing", "0008")
    base = _revision("base", None, _row(a, in_stock=False, price="£10"), _row(b, price="£12"))
    updated = _revision("next", "base", _row(a, in_stock=None))
    report = preview_revisions(_input(base, updated))
    rows = {tuple(row["key"]): row["fields"] for row in report["records"]}
    assert rows[a]["in_stock"]["value"] is None and rows[a]["price"]["revision"] == "base"
    assert rows[b]["price"]["value"] == "£12"
    change, = report["changes"]
    assert change["before"]["value"] is False and change["after"]["value"] is None


def test_absence_of_scope_is_not_explicit_empty_scope():
    base = _revision("base", None, _row(("product", "sku"), price=10))
    assert len(preview_revisions(_input(base))["records"]) == 1
    assert preview_revisions(_input(base, keys=[]))["records"] == []


@pytest.mark.parametrize("invalid", [
    {"key": [1], "values": {"x": 1}, "locators": {"x": "p"}},
    {"key": ["x"], "values": {"x": 1}, "locators": {"y": "p"}},
    {"key": ["x"], "values": {"x": float("inf")}, "locators": {"x": "p"}},
])
def test_invalid_patch_is_rejected_rather_than_partially_used(invalid):
    with pytest.raises(ValueError):
        preview_revisions(_input(_revision("base", None, invalid)))


def test_disconnected_cycle_is_visible_and_not_projected():
    key = ("city", "indicator")
    base = _revision("base", None, _row(key, estimate=15))
    a = _revision("a", "b", _row(key, estimate=25))
    b = _revision("b", "a", _row(key, estimate=35))
    report = preview_revisions(_input(base, a, b))
    assert report["status"] == "incomplete"
    assert report["head_revision"] == "base"
    assert report["unresolved"] == [{"revision": "a", "reason": "cyclic_predecessor"},
                                    {"revision": "b", "reason": "cyclic_predecessor"}]


def test_optional_materials_verify_local_bytes_without_claiming_authenticity(tmp_path, capsys):
    base_material = tmp_path / "base.txt"
    update_material = tmp_path / "update.txt"
    base_material.write_bytes(b"base")
    update_material.write_bytes(b"next")
    key = ("listing", "001")
    base = _revision("base", None, _row(key, price="£10"))
    update = _revision("next", "base", _row(key, price="£11"))
    fixture = tmp_path / "history.json"
    fixture.write_text(json.dumps(_input(base, update)), encoding="utf-8")
    manifest = tmp_path / "materials.json"
    manifest.write_text(json.dumps({"base": base_material.name, "next": update_material.name}), encoding="utf-8")
    args = ["delivery", "revision-preview", str(fixture), "--materials", str(manifest)]
    main(args)
    verified = json.loads(capsys.readouterr().out)
    assert verified["source_bytes_verified"] is True
    assert verified["material_verification"] == {"expected_revisions": 2, "verified_revisions": 2,
        "bytes_read": 8, "issues": [], "source_identity_authenticated": False}
    assert verified["published"] is False and verified["status"] == "ready_for_review"
    update_material.write_bytes(b"edited")
    main(args)
    invalid = json.loads(capsys.readouterr().out)
    assert invalid["status"] == "materials_unverified" and invalid["source_bytes_verified"] is False
    assert invalid["material_verification"]["issues"] == [{"revision": "next", "reason": "digest_mismatch"}]


def test_missing_material_is_not_fetched_from_the_source_url(tmp_path):
    from omnicrawler.services.revision_materials import verify_revision_materials

    bundle = _input(_revision("base", None, _row(("x",), price=10)))
    assert verify_revision_materials(bundle, {}, tmp_path)["issues"] == [
        {"revision": "base", "reason": "not_supplied"},
    ]
    with pytest.raises(ValueError, match="清单的目录"):
        verify_revision_materials(bundle, {"base": str(tmp_path / "source-absolute.txt")}, tmp_path)
