"""Read-only checks for the intended filesystem, including conditions CI cannot enforce."""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from omnicrawler.core.workspace_storage import inspect_workspace_storage


@pytest.mark.parametrize("missing", [False, True])
def test_space_belongs_to_the_existing_target_or_nearest_ancestor(tmp_path, monkeypatch, missing):
    directory = tmp_path / "mount"
    directory.mkdir()
    target = directory / "first" / "second" if missing else directory
    checked = []

    def disk_usage(path):
        checked.append(path)
        return SimpleNamespace(free=12345)

    monkeypatch.setattr("shutil.disk_usage", disk_usage)
    result = inspect_workspace_storage(target)
    assert checked == [directory]
    assert result.directory == directory and result.free_bytes == 12345
    assert result.write_error is None
    assert not (directory / "first").exists()


def test_reports_target_permission_failure_even_when_parent_is_writable(tmp_path, monkeypatch):
    directory = tmp_path / "workspace"
    directory.mkdir()

    def access(path, mode):
        assert path == directory
        assert mode == os.W_OK | os.X_OK
        return False

    monkeypatch.setattr("os.access", access)
    assert "project.workspace" in inspect_workspace_storage(directory).write_error
