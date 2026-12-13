"""Workspace bytes must follow files, even if directory names and times do not."""
from __future__ import annotations

import gc
import os
import sqlite3
import weakref
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

from omnicrawler.core.config import AppConfig
from omnicrawler.runtime import resources


def _guard(root: Path, limit: int, interval: int = 0):
    cfg = AppConfig(root / "task.json", root, {"project": {"workspace": str(root)},
                    "resources": {"maximum_workspace_bytes": limit, "check_interval_seconds": interval}}, root)
    return resources.ResourceGuard(cfg)


@pytest.mark.parametrize("nested", [False, True])
def test_same_count_same_mtime_cannot_mask_growth_or_shrink(tmp_path, nested):
    parent = tmp_path / "child" if nested else tmp_path
    parent.mkdir(exist_ok=True)
    target = parent / "record"
    target.write_bytes(b"x")
    fixed = parent.stat().st_mtime_ns
    guard = _guard(tmp_path, 8)
    assert guard.check(force=True)["workspace_bytes"] == 1
    for size in (8, 1, 15, 3):
        target.write_bytes(b"y" * size)
        os.utime(parent, ns=(fixed, fixed))
        if size >= 8:
            with pytest.raises(resources.ResourceLimitError, match="limit 8 bytes"):
                guard.check(force=True)
        else:
            assert guard.check()["workspace_bytes"] == size
    target.rename(parent / "changed")
    (parent / "changed").write_bytes(b"a" * 7)
    os.utime(parent, ns=(fixed, fixed))
    assert guard.check()["workspace_bytes"] == 7


def test_live_wal_growth_and_checkpoint_match_current_logical_bytes(tmp_path):
    database = tmp_path / "local.sqlite"
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("CREATE TABLE data(x BLOB)")
        db.commit()
        idle = resources._directory_size(tmp_path)
        db.execute("INSERT INTO data VALUES(zeroblob(16384))")
        db.commit()
        active = sum(path.stat().st_size for path in tmp_path.iterdir())
        assert active > idle and resources._directory_size(tmp_path) == active
        guard = _guard(tmp_path, active)
        with pytest.raises(resources.ResourceLimitError):
            guard.check(force=True)
        assert db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
        reduced = sum(path.stat().st_size for path in tmp_path.iterdir())
        assert reduced < active and guard.check(force=True)["workspace_bytes"] == reduced


def test_no_root_history_or_second_metadata_walk(tmp_path, monkeypatch):
    class Root(type(tmp_path)):
        __slots__ = ("__weakref__",)

    refs = []
    for index in range(258):
        root = Root(tmp_path / str(index))
        root.mkdir()
        refs.append(weakref.ref(root))
        assert resources._directory_size(root) == 0
    del root
    gc.collect()
    assert not any(ref() is not None for ref in refs)

    real = resources.scandir
    scans = []

    def observe(path):
        scans.append(path)
        return real(path)

    monkeypatch.setattr(resources, "scandir", observe)
    assert resources._directory_size(tmp_path) == 0
    assert len(scans) == len(set(scans)) == 259


def test_force_cadence_and_disabled_hot_path(tmp_path, monkeypatch):
    original = resources._directory_size
    visits = []

    def measure(root, **kwargs):
        visits.append(root)
        return original(root, **kwargs)

    monkeypatch.setattr(resources, "_directory_size", measure)
    disabled = _guard(tmp_path, 0)
    assert disabled.check(force=True)["workspace_bytes"] == 0 and not visits
    guard = _guard(tmp_path, 15, interval=600)
    assert guard.check(force=True)["workspace_bytes"] == 0
    (tmp_path / "entry").write_bytes(b"z" * 15)
    assert set(guard.check()) == {"elapsed_seconds"} and visits == [tmp_path]
    with pytest.raises(resources.ResourceLimitError):
        guard.check(force=True)
    assert visits == [tmp_path] * 2


@pytest.mark.parametrize("mode", ["disappeared", "unreadable", "cutoff"])
def test_entry_errors_and_early_exit(tmp_path, monkeypatch, mode):
    (tmp_path / "sample").write_bytes(b"1234")
    observed = []

    class Entry:
        def stat(self, *, follow_symlinks):
            assert not follow_symlinks
            observed.append(True)
            if mode == "disappeared":
                raise FileNotFoundError("local-file-name")
            if mode == "unreadable":
                raise PermissionError("local-file-name")
            return (tmp_path / "sample").stat()

    @contextmanager
    def scan(path):
        yield iter((Entry(), Entry()))

    monkeypatch.setattr(resources, "scandir", scan)
    guard = _guard(tmp_path, 4)
    if mode == "disappeared":
        assert guard.check(force=True)["workspace_bytes"] == 0 and len(observed) == 2
    else:
        with pytest.raises(resources.ResourceLimitError) as caught:
            guard.check(force=True)
        assert len(observed) == 1 and "local-file-name" not in str(caught.value)


def test_does_not_follow_directory_or_file_links(tmp_path):
    outside = tmp_path / "other"
    outside.mkdir()
    (outside / "payload").write_bytes(b"x" * 200)
    work = tmp_path / "work"
    work.mkdir()
    (work / "regular").write_bytes(b"abc")
    try:
        (work / "dirlink").symlink_to(outside, target_is_directory=True)
        (work / "filelink").symlink_to(outside / "payload")
    except OSError as exc:
        pytest.skip(f"Local filesystem lacks symlink capability ({type(exc).__name__})")
    assert resources._directory_size(work) == 3


@pytest.mark.skipif(os.name != "nt", reason="Windows directories only")
def test_does_not_follow_windows_junctions(tmp_path):
    import _winapi

    other = tmp_path / "other"
    other.mkdir()
    (other / "payload").write_bytes(b"x" * 200)
    work = tmp_path / "work"
    work.mkdir()
    _winapi.CreateJunction(str(other), str(work / "bound"))
    assert resources._directory_size(work) == 0
