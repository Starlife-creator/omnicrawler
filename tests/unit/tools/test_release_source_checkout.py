"""Only synthetic Git sources and workflow structure; never build a release here."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Iterator, Mapping
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from tools.builders import release_source_checkout as source


def _git(root: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-c", "core.autocrlf=false", "-c", "user.name=CI fixture",
         "-c", "user.email=fixture@example.invalid", "-C", str(root), *args],
        text=True,
    ).strip()


def test_git_child_reads_only_explicit_os_runtime_values(tmp_path: Path) -> None:
    permitted = {
        "PATH": "/fixture/tools",
        "SYSTEMROOT": "C:/FixtureWindows",
        "WINDIR": "C:/FixtureWindows",
        "PATHEXT": ".EXE;.BAT",
        "TEMP": "/fixture/temp",
        "LC_ALL": "C.UTF-8",
    }
    blocked = {
        "GH_TOKEN", "GITHUB_TOKEN", "ACTIONS_RUNTIME_TOKEN", "SSH_AUTH_SOCK",
        "PYTHON_KEYRING_BACKEND", "AWS_SESSION_TOKEN", "GIT_CONFIG_COUNT",
        "OMNICRAWL_SECRET_STORE_PATH", "HOME", "USERPROFILE", "XDG_CONFIG_HOME",
        "GITHUB_OUTPUT", "UV_CACHE_DIR",
    }

    class SentinelEnviron(Mapping[str, str]):
        def __getitem__(self, name: str) -> str:
            if name in blocked:
                raise AssertionError(f"read disallowed environment name {name}")
            return permitted[name]

        def __iter__(self) -> Iterator[str]:
            raise AssertionError("do not enumerate the inherited environment")

        def __len__(self) -> int:
            raise AssertionError("do not copy the inherited environment")

    env = source._git_env(tmp_path, SentinelEnviron())
    assert all(env[key] == value for key, value in permitted.items())
    assert env["HOME"] == env["USERPROFILE"] == env["XDG_CONFIG_HOME"] == str(tmp_path)
    assert env["GIT_CONFIG_GLOBAL"] == str(tmp_path / "empty-config")
    assert env["GIT_NO_LAZY_FETCH"] == env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert not (blocked - {"HOME", "USERPROFILE", "XDG_CONFIG_HOME"}) & env.keys()


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, str]:
    root = tmp_path / "original"
    root.mkdir()
    _git(root, "init", "--quiet", "--template=")
    committed = {
        ".gitattributes": b"*.bat text eol=crlf\n*.sh text eol=lf\n*.sig binary\n*.md text eol=lf\n",
        ".gitignore": b".config_history/\n",
        "src/omnicrawler/__init__.py": b"VERSION = 1\n",
        "src/omnicrawler/gui/branding/new-public-brand.svg": b"<svg/>\n",
        "src/omnicrawler/templates/extra-public-template.yaml": b"public: true\n",
        "locale/language/messages.mo": b"compiled public language file",
        "docs/current-public.md": b"public docs\n",
        "examples/plugins/official_example.py": b"# official public plugin\n",
        "market/keys/public-key.pub.pem": b"public fixture",
        "market/catalog.json.sig": b"\x00\xa8\r\n",
        "packaging/launcher.bat": b"@echo off\r\n",
        "packaging/entry.sh": b"#!/bin/sh\nexit 0\n",
    }
    for name, contents in committed.items():
        item = root / name
        item.parent.mkdir(parents=True, exist_ok=True)
        item.write_bytes(contents)
    _git(root, "add", ".")
    _git(root, "update-index", "--chmod=+x", "packaging/entry.sh")
    _git(root, "commit", "--quiet", "-m", "public fixture")
    return root, _git(root, "rev-parse", "HEAD")


def test_release_source_reads_only_committed_bytes_and_keeps_public_resources(
    repo: tuple[Path, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, pin = repo
    (root / "src/omnicrawler/__init__.py").write_bytes(b"# staged private variant\n")
    _git(root, "add", "src/omnicrawler/__init__.py")
    (root / "src/omnicrawler/extra_local.py").write_bytes(b"# never staged or committed\n")
    (root / "docs/current-public.md").write_bytes(b"dirty private variant\n")
    (root / ".config_history").mkdir()
    (root / ".config_history/synthetic.txt").write_bytes(b"synthetic app state")
    (root / ".git/info").mkdir(exist_ok=True)
    (root / ".git/info/attributes").write_bytes(b"*.md text eol=crlf\n")
    original_status = _git(root, "status", "--porcelain", "--ignored")
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "nonexistent"))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path / "not-the-project"))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.autocrlf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "true")

    tree, actual = source.materialize(root, pin, tmp_path / "ci-source")

    assert actual == pin
    assert (tree / "src/omnicrawler/__init__.py").read_bytes() == b"VERSION = 1\n"
    assert not (tree / "src/omnicrawler/extra_local.py").exists()
    assert not (tree / ".config_history").exists()
    assert (tree / "docs/current-public.md").read_bytes() == b"public docs\n"
    assert (tree / "src/omnicrawler/gui/branding/new-public-brand.svg").is_file()
    assert (tree / "src/omnicrawler/templates/extra-public-template.yaml").is_file()
    assert (tree / "locale/language/messages.mo").is_file()
    assert (tree / "examples/plugins/official_example.py").is_file()
    assert (tree / "market/keys/public-key.pub.pem").is_file()
    assert (tree / "market/catalog.json.sig").read_bytes() == b"\x00\xa8\r\n"
    assert (tree / "packaging/launcher.bat").read_bytes() == b"@echo off\r\n"
    assert (tree / "packaging/entry.sh").read_bytes() == b"#!/bin/sh\nexit 0\n"
    if os.name != "nt":
        assert (tree / "packaging/entry.sh").stat().st_mode & 0o111
    assert "remote" not in (tree / ".git/config").read_text(encoding="utf-8")
    assert os.environ["GIT_DIR"] == str(tmp_path / "nonexistent")
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0"):
        monkeypatch.delenv(name)
    assert _git(root, "status", "--porcelain", "--ignored") == original_status


def test_refuses_wrong_commit_missing_objects_and_existing_target(repo: tuple[Path, str], tmp_path: Path) -> None:
    root, pin = repo
    with pytest.raises(ValueError, match="exact Git object ID"):
        source.materialize(root, "HEAD", tmp_path / "ref")
    with pytest.raises(subprocess.CalledProcessError):
        source.materialize(root, "0" * len(pin), tmp_path / "missing")
    _git(root, "commit", "--allow-empty", "--quiet", "-m", "different event")
    with pytest.raises(ValueError, match="event commit"):
        source.materialize(root, pin, tmp_path / "mismatch")
    with pytest.raises(ValueError, match="outside"):
        source.materialize(root, _git(root, "rev-parse", "HEAD"), root / "cannot-be-inside")
    reused = tmp_path / "reused"
    reused.mkdir()
    sentinel = reused / "existing.txt"
    sentinel.write_bytes(b"leave intact")
    with pytest.raises(FileExistsError):
        source.materialize(root, _git(root, "rev-parse", "HEAD"), reused)
    assert sentinel.read_bytes() == b"leave intact"


@pytest.mark.parametrize("mode", ("120000", "160000"))
def test_nonregular_git_inputs_fail_before_checkout(
    repo: tuple[Path, str], tmp_path: Path, mode: str,
) -> None:
    root, pin = repo
    oid = pin if mode == "160000" else _git(root, "rev-parse", "HEAD:docs/current-public.md")
    _git(root, "update-index", "--add", "--cacheinfo", f"{mode},{oid},synthetic-entry")
    _git(root, "commit", "--quiet", "-m", "non-regular input")
    with pytest.raises(ValueError, match="non-regular"):
        source.materialize(root, _git(root, "rev-parse", "HEAD"), tmp_path / "non-regular")
    assert not (tmp_path / "non-regular/checkout").exists()


def test_verify_python_requires_module_and_editable_metadata_from_private_tree(
    repo: tuple[Path, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, pin = repo
    private, _ = source.materialize(root, pin, tmp_path / "ci-source")
    origin = private / "src/omnicrawler/__init__.py"
    monkeypatch.setattr(source.importlib.util, "find_spec", lambda name: SimpleNamespace(origin=str(origin)))

    def editable(project_root, editable_flag=True):
        metadata = {"url": project_root.as_uri(), "dir_info": {"editable": editable_flag}}
        return SimpleNamespace(read_text=lambda name: json.dumps(metadata))

    monkeypatch.setattr(source.importlib.metadata, "distribution", lambda name: editable(private))
    source.verify_python_source(private)
    monkeypatch.setattr(source.importlib.metadata, "distribution", lambda name: editable(root))
    with pytest.raises(RuntimeError, match="editable metadata"):
        source.verify_python_source(private)
    monkeypatch.setattr(source.importlib.metadata, "distribution", lambda name: editable(private, False))
    with pytest.raises(RuntimeError, match="editable metadata"):
        source.verify_python_source(private)
    origin = root / "src/omnicrawler/__init__.py"
    with pytest.raises(RuntimeError, match="does not resolve"):
        source.verify_python_source(private)


@pytest.mark.parametrize("platform", ("windows", "linux", "macos"))
def test_workflows_only_build_from_private_source_before_upload(platform: str) -> None:
    root = Path(__file__).resolve().parents[3]
    path = root / ".github/workflows" / f"reusable-build-{platform}.yml"
    job = yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]["build"]
    steps = job["steps"]
    checkout = next(step for step in steps if str(step.get("uses", "")).startswith("actions/checkout"))
    assert checkout["with"]["persist-credentials"] is False
    prepare = next(step for step in steps if "release_source_checkout.py checkout" in step.get("run", ""))
    main_build = next(step for step in steps if "verify-python --source-root" in step.get("run", ""))
    upload = next(step for step in steps if str(step.get("uses", "")).startswith("actions/upload-artifact"))
    assert steps.index(checkout) < steps.index(prepare) < steps.index(main_build) < steps.index(upload)
    assert "GITHUB_SHA" in prepare["run"]
    assert "PYTHONNOUSERSITE" in main_build["run"] and "PYTHONPATH" in main_build["run"]
    assert "PLAYWRIGHT_BROWSERS_PATH" in main_build["run"]
    if platform == "linux":
        assert "portable-prepare-source" in prepare["run"]
        assert "portable-offline-source" in prepare["run"]
        assert any('bash "$prepare_source/build_linux.sh" --prepare-cache-only' in step.get("run", "") for step in steps)
        assert "sudo unshare --net" in main_build["run"]
        assert 'bash "$offline_source/build_linux.sh" --offline' in main_build["run"]
        assert '--baseline-cache-path "$RUNNER_TEMP/release-baselines"' in main_build["run"]
    elif platform == "windows":
        assert "Join-Path $source 'build_windows.ps1'" in main_build["run"]
        assert "Join-Path $env:TEMP 'OmniCrawler-build-standard-venv/Scripts/python.exe'" in main_build["run"]
        assert '-ReleaseOutputPath "$env:RUNNER_TEMP/artifacts"' in main_build["run"]
    else:
        assert 'bash "$source/build_macos.sh"' in main_build["run"]
        assert '--release-output "$RUNNER_TEMP/artifacts-macos"' in main_build["run"]
