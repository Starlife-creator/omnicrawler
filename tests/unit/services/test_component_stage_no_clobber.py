from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from omnicrawler.services import component_manager
from omnicrawler.services.component_manager import ComponentManager


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def test_completed_stage_is_kept_and_can_be_read_cold(tmp_path: Path) -> None:
    manager = ComponentManager(tmp_path / "store")
    first = tmp_path / "one" / "fixed.ocp"
    second = tmp_path / "two" / first.name
    for source, payload in ((first, b"same name A"), (second, b"same name B")):
        source.parent.mkdir()
        source.write_bytes(payload)

    response = manager.stage_resumable(first, _sha(first.read_bytes()))
    completed = Path(response["package"])
    old = completed.read_bytes(), completed.stat().st_mtime_ns
    with pytest.raises(FileExistsError, match="不会覆盖"):
        ComponentManager(manager.root).stage_resumable(second, _sha(second.read_bytes()))
    assert (completed.read_bytes(), completed.stat().st_mtime_ns) == old

    first.unlink()
    cold = ComponentManager(manager.root).stage_resumable(first, _sha(old[0]))
    assert cold["resumed_from"] == len(old[0])
    assert (completed.read_bytes(), completed.stat().st_mtime_ns) == old
    assert not manager.manifest_path.exists()


def test_complete_partial_is_verified_after_restart_without_source(tmp_path: Path) -> None:
    manager = ComponentManager(tmp_path / "store")
    partial = manager.root / ".downloads" / "fixed.ocp.partial"
    partial.parent.mkdir()
    partial.write_bytes(b"previously received complete bytes")
    expected = partial.read_bytes()
    result = ComponentManager(manager.root).stage_resumable(tmp_path / "fixed.ocp", _sha(expected))
    assert result["resumed_from"] == len(expected)
    assert Path(result["package"]).read_bytes() == expected
    assert not partial.exists()
    assert not manager.manifest_path.exists()


def test_foreign_partial_prefix_is_not_changed(tmp_path: Path) -> None:
    source = tmp_path / "fixed.ocp"
    source.write_bytes(b"wanted payload")
    manager = ComponentManager(tmp_path / "store")
    partial = manager.root / ".downloads" / "fixed.ocp.partial"
    partial.parent.mkdir()
    partial.write_bytes(b"unrelated")
    original = partial.read_bytes(), partial.stat().st_mtime_ns
    with pytest.raises(ValueError, match="前缀"):
        manager.stage_resumable(source, _sha(source.read_bytes()), chunk_size=3)
    assert (partial.read_bytes(), partial.stat().st_mtime_ns) == original
    assert not partial.with_suffix("").exists()


def test_late_destination_is_not_replaced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "fixed.ocp"
    source.write_bytes(b"fully verified candidate")
    manager = ComponentManager(tmp_path / "store")
    publish = component_manager._publish_stage

    def create_late(stage: Path, target: Path) -> None:
        with target.open("xb") as marker:
            marker.write(b"late pre-existing file")
        publish(stage, target)

    monkeypatch.setattr(component_manager, "_publish_stage", create_late)
    with pytest.raises(FileExistsError):
        manager.stage_resumable(source, _sha(source.read_bytes()))
    downloads = manager.root / ".downloads"
    assert (downloads / source.name).read_bytes() == b"late pre-existing file"
    assert (downloads / f"{source.name}.partial").read_bytes() == source.read_bytes()
