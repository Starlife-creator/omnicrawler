"""Per-family shadow switching: approved candidates, read-only proof, single writer and rollback."""
from __future__ import annotations

from pathlib import Path

import pytest

from omnicrawler.services.benchmark_switch import BenchmarkSwitchBoard, workspace_digest


def _digest(char: str) -> str:
    return char * 64


def _arms():
    return [
        {"arm_id": "old", "role": "old", "package_digest": _digest("a"), "approved_by": "maintainer"},
        {"arm_id": "interaction", "role": "interaction", "package_digest": _digest("b"),
         "approved_by": "maintainer"},
        {"arm_id": "fullstack", "role": "fullstack", "package_digest": _digest("c"),
         "approved_by": "maintainer"},
    ]


def _board():
    board = BenchmarkSwitchBoard()
    board.register_family("tender", _arms(), active_arm="old", approved_by="maintainer")
    return board


def _proof(before="h1", after="h1", **overrides):
    value = {"workspace_before": before, "workspace_after": after, "writes": 0,
             "correctness_ok": True, "quality": 0.9, "cost": 1.5}
    value.update(overrides)
    return value


def test_register_requires_all_three_approved_roles_and_unique_arms():
    board = BenchmarkSwitchBoard()
    with pytest.raises(ValueError):
        board.register_family("x", _arms()[:2], active_arm="old", approved_by="maintainer")
    bad = _arms()
    bad[1]["approved_by"] = ""
    with pytest.raises(ValueError):
        board.register_family("y", bad, active_arm="old", approved_by="maintainer")
    with pytest.raises(ValueError):
        board.register_family("z", _arms(), active_arm="interaction", approved_by="maintainer")


@pytest.mark.parametrize("proof", [
    _proof(writes=1),
    _proof(before="a", after="b"),
    _proof(correctness_ok=False),
    _proof(quality=1.2),
    _proof(cost=-1),
    {"workspace_before": "h1", "workspace_after": "h1", "writes": 0, "correctness_ok": True},
])
def test_shadow_proof_must_be_read_only_correct_and_complete(proof):
    board = _board()
    with pytest.raises(ValueError):
        board.record_shadow("tender", "fullstack", proof)


def test_switch_needs_shadow_and_single_writer_then_independent_rollback():
    board = _board()
    with pytest.raises(ValueError):
        board.switch("tender", "fullstack", approved_by="maintainer", writer_id="writer-a")
    board.record_shadow("tender", "fullstack", _proof())
    record = board.switch("tender", "fullstack", approved_by="maintainer", writer_id="writer-a")
    assert record["from"] == "old" and record["to"] == "fullstack"
    assert board.snapshot()["families"]["tender"]["writer"] == "writer-a"
    with pytest.raises(ValueError):
        board.switch("tender", "interaction", approved_by="maintainer", writer_id="writer-b")
    with pytest.raises(ValueError):
        board.rollback("tender", actor="maintainer", writer_id="writer-c")
    rolled = board.rollback("tender", actor="independent-maintainer", writer_id="writer-c")
    assert rolled["to"] == "old" and rolled["rollback"] is True
    assert board.snapshot()["families"]["tender"]["active"] == "old"
    assert board.snapshot()["families"]["tender"]["history"][-1]["by"] == "independent-maintainer"


def test_rollback_actor_must_differ_from_switcher():
    board = _board()
    board.record_shadow("tender", "fullstack", _proof())
    board.switch("tender", "fullstack", approved_by="maintainer", writer_id="writer-a")
    with pytest.raises(ValueError):
        board.rollback("tender", actor="maintainer", writer_id="writer-c")


def test_retirement_requires_inactive_arm_and_zero_consumers():
    board = _board()
    with pytest.raises(ValueError):
        board.request_retirement("tender", "old", consumers=0)
    with pytest.raises(ValueError):
        board.request_retirement("tender", "fullstack", consumers=1)
    board.request_retirement("tender", "fullstack", consumers=0)
    assert board.snapshot()["families"]["tender"]["arms"]["fullstack"]["retirement_requested"] is True


def test_workspace_digest_is_stable_and_detects_content_changes(tmp_path: Path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "a.txt").write_text("one", encoding="utf-8")
    (tmp_path / "sub" / "b.txt").write_text("two", encoding="utf-8")
    first = workspace_digest(tmp_path)
    assert first == workspace_digest(tmp_path)
    (tmp_path / "a.txt").write_text("changed", encoding="utf-8")
    assert workspace_digest(tmp_path) != first


def test_isolated_shadow_writes_only_shadow_and_proves_active_unchanged(tmp_path: Path):
    active = tmp_path / "active"
    active.mkdir()
    (active / "state.txt").write_text("original", encoding="utf-8")
    shadow = tmp_path / "shadow"
    shadow.mkdir()
    board = _board()
    proof = board.make_shadow_proof(active, shadow, lambda root: (root / "new.txt").write_text("shadow"),
                                     correctness_ok=True, quality=0.95, cost=1.0)
    assert proof["writes"] == 0 and proof["workspace_before"] == proof["workspace_after"]
    assert (shadow / "new.txt").read_text(encoding="utf-8") == "shadow"
    board.record_shadow("tender", "fullstack", proof)
    assert board.snapshot()["families"]["tender"]["arms"]["fullstack"]["shadows"]


def test_shadow_touching_active_workspace_is_rejected(tmp_path: Path):
    active = tmp_path / "active"
    active.mkdir()
    (active / "state.txt").write_text("original", encoding="utf-8")
    shadow = tmp_path / "shadow"
    shadow.mkdir()
    board = _board()
    proof = board.make_shadow_proof(active, shadow,
                                     lambda _root: (active / "state.txt").write_text("mutated"),
                                     correctness_ok=True, quality=0.95, cost=1.0)
    assert proof["writes"] == 1 and proof["workspace_before"] != proof["workspace_after"]
    with pytest.raises(ValueError):
        board.record_shadow("tender", "fullstack", proof)
    with pytest.raises(ValueError):
        board.make_shadow_proof(active, active / "nested", lambda _root: None,
                                correctness_ok=True, quality=0.9, cost=1.0)


def test_switch_board_state_roundtrips_through_json(tmp_path: Path):
    board = _board()
    path = tmp_path / "switch.json"
    board.save(path)
    loaded = BenchmarkSwitchBoard.load(path)
    assert loaded.snapshot() == board.snapshot()
    path.write_text("{not-json", encoding="utf-8")
    with pytest.raises(ValueError):
        BenchmarkSwitchBoard.load(path)
    path.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError):
        BenchmarkSwitchBoard.load(path)
