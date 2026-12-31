from __future__ import annotations

from pathlib import Path

import pytest

from omnicrawler.services.revision_table import LiveTable
from omnicrawler.services.run_revision_preview import preview_selected_patch


def _digest_kwargs(preview: dict[str, object]) -> dict[str, object]:
    return {key: preview[key] for key in ("rule_sha256", "input_sha256", "scope_sha256", "lock_sha256")}


def test_selected_patch_only_approved_fields_preserves_zero(tmp_path: Path) -> None:
    table = LiveTable(tmp_path / "live.sqlite3")
    table.init({"entity": f"e-{i:03d}",
                "fields": {"group": "a" if i < 18 else "b", "score": i,
                           "stock": 0 if i % 3 == 0 else 7, "note": ""}} for i in range(36))
    ids = [f"e-{i:03d}" for i in range(30)]
    selection = table.freeze(ids=ids)
    assert selection["ids"] == ids
    approved = ids[:20]
    patches = {entity: {"price": 0 if index % 2 == 0 else (index + 1) * 1.5}
               for index, entity in enumerate(ids)}
    before = table.digest()
    preview = preview_selected_patch(
        table, selection["token"], patches, approved=approved, field_scope=["price"],
        lock_spec={"lock": 1}, input_spec={"input": "v1"},
    )
    assert preview["approved_count"] == 20 and preview["changed_count"] == 20
    assert len(preview["skipped_unapproved"]) == 10 and preview["applied"] is False
    assert table.digest() == before

    changed_lock = preview_selected_patch(
        table, selection["token"], patches, approved=approved, field_scope=["price"],
        lock_spec={"lock": 2}, input_spec={"input": "v1"},
    )
    args = _digest_kwargs(preview)
    args["lock_sha256"] = changed_lock["lock_sha256"]
    with pytest.raises(ValueError, match="旧预览已失效"):
        table.apply_preview(preview["preview_token"], **args)
    assert table.digest() == before

    applied = table.apply_preview(preview["preview_token"], **_digest_kwargs(preview))
    assert applied["applied"] == 20
    for index, entity in enumerate(approved):
        fields = table.history(entity)[-1]["fields"]
        assert fields["price"] == (0 if index % 2 == 0 else (index + 1) * 1.5)
        assert fields["stock"] == (0 if index % 3 == 0 else 7)
        assert fields["note"] == ""
    for entity in ids[20:]:
        assert "price" not in table.history(entity)[-1]["fields"]
    with pytest.raises(ValueError, match="预览后发生变化"):
        table.apply_preview(preview["preview_token"], **_digest_kwargs(preview))
    assert len(table.history(approved[0])) == 2

    later = table.freeze(ids=ids[20:])
    with pytest.raises(ValueError, match="未选字段"):
        preview_selected_patch(
            table, later["token"], {ids[20]: {"price": 1, "stock": 3}}, approved=[ids[20]],
            field_scope=["price"], lock_spec={"lock": 1}, input_spec={"input": "v1"},
        )
    outsider = "e-035"
    with pytest.raises(ValueError, match="不在冻结选区"):
        preview_selected_patch(
            table, later["token"], {outsider: {"price": 1}}, approved=[outsider],
            field_scope=["price"], lock_spec={"lock": 1}, input_spec={"input": "v1"},
        )


def test_selected_patch_stops_when_selected_entity_changed(tmp_path: Path) -> None:
    table = LiveTable(tmp_path / "live.sqlite3")
    table.init({"entity": f"e-{i:03d}", "fields": {"group": "x", "score": i}} for i in range(4))
    selection = table.freeze(ids=["e-000", "e-001"])
    table.apply([{"entity": "e-001", "version": 2, "fields": {"group": "x", "score": 99}}])
    with pytest.raises(ValueError, match="冻结后已变化"):
        preview_selected_patch(
            table, selection["token"], {"e-001": {"price": 1}}, approved=["e-001"],
            field_scope=["price"], lock_spec={"lock": 1}, input_spec={"input": "v1"},
        )
