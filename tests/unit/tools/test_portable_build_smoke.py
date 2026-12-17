"""Synthetic-only build staging tests: no frozen binaries, installers or sockets."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from tools.portable import portable_build_smoke as build
from tools.portable import portable_smoke_test as smoke


@pytest.fixture
def stage(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "release" / "OmniCrawler"
    (root / "data" / "input").mkdir(parents=True)
    for name in ("data/pdfs", "logs", "output", "work"):
        (root / name).mkdir()
    exe = root / "omnicrawler-cli.exe"
    exe.write_bytes(b"synthetic inert file")
    vendor = root / "_internal" / "vendor" / "data" / "logs"
    vendor.mkdir(parents=True)
    (vendor / "schema.json").write_bytes(b"{}")
    vendor_history = root / "_internal" / "vendor" / ".config_history"
    vendor_history.mkdir()
    (vendor_history / "example.txt").write_bytes(b"public synthetic example")
    return root, tmp_path


def test_build_and_verify_keep_state_outside_payload(
    stage: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, scratch = stage
    profiles: set[Path] = set()
    calls = []

    def fake_subprocess(argv, **kwargs):
        cwd = Path(kwargs["cwd"])
        env = kwargs["env"]
        profile = Path(env["OMNICRAWL_INSTALL_ROOT"])
        profiles.add(profile)
        assert (profile / "PORTABLE.flag").exists()
        assert not cwd.is_relative_to(root.parent)
        assert not profile.is_relative_to(root.parent)
        assert Path(env["TMP"]).parent == cwd.parent
        assert env["OMNICRAWL_TEMP_ROOT"] == env["TMP"]
        assert Path(env["OMNICRAWL_SECRET_STORE_PATH"]) == profile / "secrets.bin"
        assert not Path(env["OMNICRAWL_SECRET_STORE_PATH"]).exists()
        assert env["OMNICRAWL_KEYRING_DISABLE"] == "1"
        assert env["PYTHON_KEYRING_BACKEND"] == "keyring.backends.null.Keyring"
        assert not {"OMNICRAWL_MASTER_PASSWORD", "OMNICRAWL_SECRET_FIXTURE", "OMNICRAW_SECRET_FIXTURE"} & env.keys()
        assert env["APPDATA"] != "builder-profile"
        assert "PLAYWRIGHT_BROWSERS_PATH" not in env
        assert cwd.parent == profile.parent
        (cwd / "relative.log").touch()
        (profile / "settings.ini").touch()
        calls.append(tuple(argv[1:]))
        output = '{"ok": true}\n' if argv[1] == "capabilities" else None
        return subprocess.CompletedProcess(argv, 0, output)

    def fake_smoke(release, edition, *, cwd, env, work_root):
        assert release == root.resolve()
        assert edition == "Standard"
        assert work_root == Path(env["TMP"])
        assert (cwd / "relative.log").exists()
        assert not (release / "CAPABILITIES.json").exists()
        calls.append(("browser-and-worker",))

    monkeypatch.setenv("OMNICRAWL_INSTALL_ROOT", "builder-install-root")
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", "builder-browser")
    monkeypatch.setenv("APPDATA", "builder-profile")
    monkeypatch.setenv("OMNICRAWL_TEMP_ROOT", "synthetic-external-temp")
    monkeypatch.setenv("OMNICRAWL_SECRET_STORE_PATH", "synthetic-external-store")
    monkeypatch.setenv("OMNICRAWL_MASTER_PASSWORD", "synthetic-do-not-inherit")
    monkeypatch.setenv("OMNICRAWL_SECRET_FIXTURE", "synthetic-do-not-inherit")
    monkeypatch.setenv("OMNICRAW_SECRET_FIXTURE", "synthetic-do-not-inherit")
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "synthetic-external-backend")
    monkeypatch.setattr(build.subprocess, "run", fake_subprocess)
    monkeypatch.setattr(build, "run_smoke_test", fake_smoke)
    build.run_build_smoke(root, scratch, "Standard", verify=False, macos_dmg=False)
    build.run_build_smoke(root, scratch, "Standard", verify=True, macos_dmg=False)
    assert calls == [
        ("--version",), ("templates", "validate"),
        ("capabilities", "--verify-imports", "--portable-paths"), ("browser-and-worker",),
        ("runtime-verify", "--root", str(root.resolve())),
    ]
    assert len(profiles) == 2 and not any(p.parent.exists() for p in profiles)
    assert (root / "CAPABILITIES.json").read_bytes() == b'{"ok": true}\n'
    assert (root / "_internal/vendor/data/logs/schema.json").read_bytes() == b"{}"
    assert (root / "_internal/vendor/.config_history/example.txt").read_bytes() == b"public synthetic example"
    assert not (root / "settings.ini").exists()
    assert os.environ["OMNICRAWL_TEMP_ROOT"] == "synthetic-external-temp"
    assert os.environ["OMNICRAWL_SECRET_STORE_PATH"] == "synthetic-external-store"
    assert os.environ["PYTHON_KEYRING_BACKEND"] == "synthetic-external-backend"


@pytest.mark.parametrize("path", (".omnicrawler/state", "settings.ini", "logs/run.log", "data/input/user.txt",
                                  "output/delivery.json", "data/saved.yaml", "work/project.yaml",
                                  ".config_history/snapshot.yaml", "recycle/item", "plugins_installed/local/plugin.yaml",
                                  "components/local/receipt.json"))
def test_rejects_exact_release_state_without_removing_it(stage: tuple[Path, Path], path: str) -> None:
    root, _ = stage
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(b"synthetic state")
    with pytest.raises(RuntimeError):
        build.check_pristine_release(root, macos_dmg=False)
    assert file.read_bytes() == b"synthetic state"


@pytest.mark.parametrize("relative", (
    "OmniCrawler/OmniCrawler.app/Contents/MacOS/logs/run.log",
    "OmniCrawler/OmniCrawler.app/Contents/MacOS/.config_history/snapshot.yaml",
    "extra/sentinel",
))
def test_checks_macos_binary_location_and_full_image_extent(stage: tuple[Path, Path], relative: str) -> None:
    root, _ = stage
    (root / "OmniCrawler.app/Contents/MacOS").mkdir(parents=True)
    build.check_pristine_release(root, macos_dmg=True)
    contamination = root.parent / relative
    contamination.parent.mkdir(parents=True)
    contamination.touch()
    with pytest.raises(RuntimeError):
        build.check_pristine_release(root, macos_dmg=True)


def test_rejects_scratch_inside_image_before_any_runtime_call(stage: tuple[Path, Path]) -> None:
    root, _ = stage
    with pytest.raises(RuntimeError, match="outside"):
        build.run_build_smoke(root, root.parent, "Standard", verify=False, macos_dmg=False)


def test_post_smoke_writes_cannot_silently_become_release_input(
    stage: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, scratch = stage

    def fake_subprocess(argv, **kwargs):
        if kwargs["stdout"] is not None:
            return subprocess.CompletedProcess(argv, 0, '{"ok": true}')
        return subprocess.CompletedProcess(argv, 0)

    def fake_smoke(*_args, **_kwargs):
        (root / "logs" / "unexpected.log").touch()

    monkeypatch.setattr(build.subprocess, "run", fake_subprocess)
    monkeypatch.setattr(build, "run_smoke_test", fake_smoke)
    with pytest.raises(RuntimeError, match="empty runtime directory"):
        build.run_build_smoke(root, scratch, "Standard", verify=False, macos_dmg=False)
    assert not (root / "CAPABILITIES.json").exists()
    assert not list(scratch.glob("portable-build-smoke-*"))


def test_browser_process_uses_supplied_private_env_and_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cwd = tmp_path / "cwd"
    env = {"OMNICRAWL_INSTALL_ROOT": str(tmp_path / "profile")}

    def fake_subprocess(argv, **kwargs):
        assert kwargs["cwd"] == str(cwd) and kwargs["env"] == env
        assert argv[1] == "run"
        records = tmp_path / "playwright-work" / "records.jsonl"
        records.parent.mkdir()
        records.write_text("bundled browser ready", encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(smoke.subprocess, "run", fake_subprocess)
    smoke._run_browser(tmp_path / "inert", cwd, tmp_path, "http://127.0.0.1:1", "playwright", env)



def test_pristine_release_rejects_product_installed_template_state_only(stage: tuple[Path, Path]) -> None:
    root, _ = stage
    app_root = root / "OmniCrawler.app/Contents/MacOS"
    app_root.mkdir(parents=True)
    ordinary = (
        root / "templates" / "public" / "template.yaml",
        root / "_internal" / "vendor" / "templates_installed" / "example.txt",
        app_root / "assets" / "templates_installed" / "example.txt",
    )
    for path in ordinary:
        path.parent.mkdir(parents=True)
        path.write_bytes(b"public synthetic material")

    build.check_pristine_release(root, macos_dmg=False)
    build.check_pristine_release(root, macos_dmg=True)
    for product_root, macos_dmg in ((root, False), (app_root, True)):
        marker = product_root / "templates_installed" / "owned-placeholder.txt"
        marker.parent.mkdir()
        marker.touch()
        stamp = marker.stat().st_mtime_ns

        with pytest.raises(RuntimeError, match=r"runtime profile is not release input:.*templates_installed"):
            build.check_pristine_release(root, macos_dmg=macos_dmg)

        assert marker.is_file() and marker.stat().st_mtime_ns == stamp and marker.stat().st_size == 0
        marker.unlink()  # Remove only this test's own synthetic placeholder.
        marker.parent.rmdir()
        assert all(path.read_bytes() == b"public synthetic material" for path in ordinary)
