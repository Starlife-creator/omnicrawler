"""Git-object and selection checks only: no real build or installer is run."""

from __future__ import annotations

import shutil
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools.builders.stage_portable_configs import (
    PUBLIC_CONFIGS,
    _plain_staging_root,
    stage_portable_configs,
)

_ROOT = Path(__file__).resolve().parents[3]


def _git(root: Path, *args: str, data: bytes | None = None) -> bytes:
    return subprocess.run(
        ["git", "-C", str(root), *args], input=data, capture_output=True, check=True,
    ).stdout.strip()


def _commit(root: Path, message: str = "owned test fixture") -> str:
    _git(root, "-c", "user.name=QA", "-c", "user.email=qa@example.invalid",
         "commit", "-q", "--no-gpg-sign", "-m", message)
    return _git(root, "rev-parse", "HEAD").decode("ascii")


@pytest.fixture
def repo(tmp_path):
    if shutil.which("git") is None:
        pytest.fail("Git is required for the portable configs contract")
    source = tmp_path / "source with spaces"
    release = tmp_path / "fresh release work"
    configs = source / "configs"
    release.mkdir()
    configs.mkdir(parents=True)
    _git(source, "init", "-q")
    _git(source, "config", "--local", "core.autocrlf", "true")
    _git(source, "config", "--local", "core.hooksPath", ".git/qa-no-hooks")
    (source / ".gitattributes").write_bytes(b"configs/** -text\n")
    expected = {}
    for name in PUBLIC_CONFIGS:
        payload = f"QA only: café {name}\r\nnext line\n".encode()
        (configs / name).write_bytes(payload)
        expected[name] = payload
    (configs / "committed-but-unlisted.json").write_text('{"fixture_only":true}', encoding="utf-8")
    _git(source, "add", ".gitattributes", "configs")
    return source, release, _commit(source), expected


def test_only_pinned_raw_public_blobs_are_staged(repo):
    source, release, commit, expected = repo
    (source / "configs" / "local-only-settings.json").write_bytes(b'{"fixture_only":true}')
    (source / "configs" / "project.yaml").write_bytes(b"owned modified checkout bytes")

    # A repository-local replace ref must not replace an allowed blob.
    original = _git(source, "rev-parse", f"{commit}:configs/project.yaml").decode()
    replacement = _git(source, "hash-object", "-w", "--stdin", data=b"owned replacement blob").decode()
    _git(source, "replace", original, replacement)

    assert stage_portable_configs(source, release, commit) == len(expected)
    assert {file.name: file.read_bytes() for file in (release / "configs").iterdir()} == expected


def test_pinned_tree_cannot_select_a_config_symbolic_link(repo):
    source, release, _, _ = repo
    oid = _git(source, "hash-object", "-w", "--stdin", data=b"owned-test-target.yaml").decode()
    _git(source, "update-index", "--cacheinfo", f"120000,{oid},configs/project.yaml")
    commit = _commit(source, "owned mode-only link fixture")
    with pytest.raises(ValueError, match="regular Git files"):
        stage_portable_configs(source, release, commit)
    assert not (release / "configs").exists()


def test_missing_public_config_cannot_be_filled_from_worktree(repo):
    source, release, _, _ = repo
    _git(source, "update-index", "--force-remove", "--", "configs/project.yaml")
    commit = _commit(source, "remove one allowed path from fixture tree")
    assert (source / "configs" / "project.yaml").is_file()
    with pytest.raises(ValueError, match="required public config is missing"):
        stage_portable_configs(source, release, commit)
    assert not (release / "configs").exists()


def test_moving_revision_or_git_subdirectory_cannot_override_pin(repo):
    source, release, commit, _ = repo
    with pytest.raises(ValueError, match="full pinned Git commit"):
        stage_portable_configs(source, release, "HEAD")
    with pytest.raises(ValueError, match="Git repository root"):
        stage_portable_configs(source / "configs", release, commit)
    (source / "another-source.txt").write_bytes(b"owned second commit")
    _git(source, "add", "another-source.txt")
    _commit(source, "advance fixture head")
    with pytest.raises(ValueError, match="Git HEAD changed"):
        stage_portable_configs(source, release, commit)
    assert not (release / "configs").exists()


def test_non_git_source_has_no_worktree_fallback(repo, tmp_path, monkeypatch):
    _, release, commit, _ = repo
    extracted = tmp_path / "exported source"
    (extracted / "configs").mkdir(parents=True)
    (extracted / "configs" / "project.yaml").write_bytes(b"do not copy this checkout file")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    with pytest.raises(ValueError, match="complete local Git checkout"):
        stage_portable_configs(extracted, release, commit)
    assert not (release / "configs").exists()


def test_config_destination_is_never_merged_or_overwritten(repo):
    source, release, commit, _ = repo
    destination = release / "configs"
    destination.mkdir()
    previous = destination / "project.yaml"
    previous.write_bytes(b"owned prior stage")
    with pytest.raises(FileExistsError):
        stage_portable_configs(source, release, commit)
    assert list(destination.iterdir()) == [previous]
    assert previous.read_bytes() == b"owned prior stage"


@pytest.mark.parametrize("which", ("leaf", "ancestor"))
@pytest.mark.parametrize(
    ("mode", "attributes"),
    [(stat.S_IFLNK, 0), (stat.S_IFDIR, stat.FILE_ATTRIBUTE_REPARSE_POINT)],
    ids=("symbolic-link", "windows-reparse"),
)
def test_config_staging_rejects_alias_at_each_level(tmp_path, monkeypatch, which, mode, attributes):
    parent = tmp_path.resolve() / "owned parent"
    release = parent / "release"
    release.mkdir(parents=True)
    flagged = release if which == "leaf" else parent
    original_lstat = Path.lstat

    def lstat(path):
        if path == flagged:
            return SimpleNamespace(st_mode=mode, st_file_attributes=attributes)
        return original_lstat(path)

    monkeypatch.setattr(Path, "lstat", lstat)
    with pytest.raises(ValueError, match="staging path is not a regular directory"):
        _plain_staging_root(release)
    assert not (release / "configs").exists()


def test_config_staging_rejects_parent_traversal(tmp_path):
    with pytest.raises(ValueError, match="must not contain"):
        _plain_staging_root(tmp_path / "untrusted" / ".." / "release")


@pytest.mark.parametrize("filename", ("build_windows.ps1", "build_linux.sh", "build_macos.sh"))
def test_portable_build_uses_the_pin_and_no_recursive_config_copy(filename):
    script = (_ROOT / filename).read_text(encoding="utf-8")
    repository_root = script.index("rev-parse --show-prefix")
    pin = script.index("rev-parse --verify 'HEAD^{commit}'")
    stage = script.index("stage_portable_configs.py")
    assert repository_root < pin < stage
    assert "root of a local Git checkout/worktree (not an extracted source ZIP)" in script
    if filename.endswith(".ps1"):
        assert "--commit $sourceCommit" in script
        assert "foreach ($directory in @('examples', 'market'))" in script
        assert "@('configs', 'examples', 'market')" not in script
    else:
        assert '--commit "$SOURCE_COMMIT"' in script
        assert "for directory in examples market; do" in script
        assert "for directory in configs examples market; do" not in script
