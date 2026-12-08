"""Synthetic fixtures for a locked updater preimage and portable workspace inputs."""
import os
import stat
import zipfile
from pathlib import Path

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.services import updater
from omnicrawler.services.workspace import WorkspaceManager, _workspace_zip_info


@pytest.mark.parametrize("partial", [False, True], ids=["missing-target", "partial-target"])
def test_only_preimage_survives_failed_restore_and_repeated_cleanup(tmp_path, monkeypatch, partial):
    original = tmp_path / "app.txt"
    original.write_bytes(b"ORIGINAL")
    stage = tmp_path / ".updates/staging/test"
    stage.mkdir(parents=True)
    (stage / original.name).write_bytes(b"replacement")
    manager = updater.UpgradeManager(tmp_path)
    replace = os.replace

    def fail_copy(source, destination):
        if partial:
            destination.write_bytes(b"partial")
        raise OSError("sample copy failed")

    def fail_restore(source, destination):
        if updater.ASIDE_MARKER in Path(source).name:
            raise PermissionError("simulated old file still in use")
        return replace(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(updater.shutil, "copy2", fail_copy)
        patch.setattr(updater.os, "replace", fail_restore)
        with pytest.raises(OSError, match="sample copy failed"):
            manager.apply(stage)
        [preimage] = tmp_path.glob("app.txt.old-*")
        assert manager.pending_cleanup() == []
        result = manager.run_pending_cleanup()
        assert result["pending_restore"] == [preimage.name]
        assert preimage.read_bytes() == b"ORIGINAL"
        with pytest.raises(OSError, match="回滚尚未完成"):
            manager.apply(stage)
    assert manager.run_pending_cleanup()["restored"] == [preimage.name]
    assert original.read_bytes() == b"ORIGINAL" and not preimage.exists()
    assert manager.run_pending_cleanup() == {"removed": 0, "remaining": []}


def test_rollback_does_not_overwrite_independent_edit_and_never_deletes_only_legacy_copy(tmp_path):
    manager = updater.UpgradeManager(tmp_path)
    aside = tmp_path / "app.txt.old-ab"
    old = tmp_path / "app.txt"
    aside.write_bytes(b"original")
    manager._record_restore(old, aside)
    old.write_bytes(b"independent edit")
    assert manager.run_pending_cleanup()["pending_restore"] == [aside.name]
    assert old.read_bytes() == b"independent edit" and aside.read_bytes() == b"original"
    legacy = tmp_path / "older-name.old-123"
    legacy.write_bytes(b"only copy in an old-format journal")
    manager.record_pending([legacy.name])
    assert manager.run_pending_cleanup()["remaining"] == [legacy.name]
    assert legacy.exists()


@pytest.mark.parametrize("kind", ["full", "complete"])
def test_declared_static_lock_roundtrips_but_runtime_and_undeclared_locks_do_not(tmp_path, kind):
    path = tmp_path / "task.yaml"
    data = tmp_path / "ws/raw"
    data.mkdir(parents=True)
    (data / "uv.lock").write_bytes(b"version = 1\n")
    (data / "ignore.lock").write_bytes(b"not an input")
    (data / "worker.sh").write_bytes(b"#!/bin/sh\nexit 0\n")
    if os.name == "posix":
        (data / "worker.sh").chmod(0o755)
    (tmp_path / "ws/.session-use.lock").write_bytes(b"runtime")
    path.write_text("project: {name: sample, workspace: ws}\n"
                    "source: {kind: file, local_root: ws, local_files: [raw/uv.lock, raw/worker.sh]}\n", encoding="utf8")
    manager = WorkspaceManager(load_config(path))
    archive = tmp_path / f"{kind}.zip"
    manager.package(archive, kind=kind)
    with zipfile.ZipFile(archive) as package:
        assert "project/workspace/raw/uv.lock" in package.namelist()
        assert not any(name.endswith(("ignore.lock", ".session-use.lock")) for name in package.namelist())
    destination = tmp_path / "imported"
    info = manager.import_package(archive, destination)
    assert info["unresolved_references"] == []
    restored = destination / "workspace/raw"
    assert (restored / "uv.lock").read_bytes() == b"version = 1\n"
    if os.name == "posix":
        assert stat.S_IMODE((restored / "worker.sh").stat().st_mode) == 0o755


def test_unix_archive_executable_mode_excludes_special_bits_on_any_host():
    info = _workspace_zip_info("raw/worker.sh", b"shell sample", posix_mode=stat.S_IFREG | 0o6755)
    assert info.create_system == 3 and info.external_attr >> 16 == stat.S_IFREG | 0o755


def test_cleanup_cli_preserves_version_with_pending_recovery_and_reports_what_to_fix(tmp_path):
    from omnicrawler.commands.self_update import cleanup

    package = tmp_path / "versions/old"
    package.mkdir(parents=True)
    manager = updater.UpgradeManager(tmp_path)
    aside = package / "app.old-ab"
    original = package / "app"
    aside.write_bytes(b"original")
    manager._record_restore(original, aside)
    original.write_bytes(b"independent")
    preview, _ = cleanup(app_root=tmp_path)
    assert preview["pending_restore_receipts"] and not preview["stale_version_dirs"]
    result, _ = cleanup(app_root=tmp_path, yes=True)
    assert result["status"] == "recovery_pending" and result["pending_restore"] == ["versions/old/app.old-ab"]
    assert not result["version_dirs_removed"] and aside.read_bytes() == b"original"
