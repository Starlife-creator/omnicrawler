"""Keep build-time smoke state outside the portable release staging tree."""

from __future__ import annotations

import argparse
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from tools.portable.portable_smoke_test import _resolve_executable, run_smoke_test  # noqa: E402

_PROFILE_MARKERS = (
    ".omnicrawler", ".config_history", "settings.ini", "data-mode.json", "DATA_MODE.json",
    "plugins_installed", "templates_installed", "components", "recycle",
)


def _lstat(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _plain_dir(path: Path) -> bool:
    entry = _lstat(path)
    return entry is not None and stat.S_ISDIR(entry.st_mode) and not (
        getattr(entry, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _empty_dir(path: Path) -> bool:
    return _plain_dir(path) and next(path.iterdir(), None) is None


def _check_product_state(root: Path) -> None:
    # Check only product-owned locations, never a recursive basename search:
    # e.g. the third-party CloudWatch "logs" directory is a public asset.
    for name in _PROFILE_MARKERS:
        if _lstat(root / name) is not None:
            raise RuntimeError(f"runtime profile is not release input: {root / name}")
    for name in ("work", "output", "logs"):
        path = root / name
        if _lstat(path) is not None and not _empty_dir(path):
            raise RuntimeError(f"expected an empty runtime directory: {path}")
    data = root / "data"
    if _lstat(data) is not None:
        if not _plain_dir(data):
            raise RuntimeError(f"expected plain runtime data scaffolds: {data}")
        for child in data.iterdir():
            if child.name not in {"input", "pdfs"} or not _empty_dir(child):
                raise RuntimeError(f"expected only empty runtime data scaffolds: {child}")


def check_pristine_release(release_dir: Path, *, macos_dmg: bool) -> None:
    if not _plain_dir(release_dir) or not _plain_dir(release_dir.parent):
        raise RuntimeError("release staging must be a plain directory")
    _check_product_state(release_dir)
    if macos_dmg:
        # hdiutil packages the parent of OmniCrawler, not this directory alone.
        if {item.name for item in release_dir.parent.iterdir()} != {release_dir.name}:
            raise RuntimeError("macOS image staging contains an unexpected sibling")
        binary_root = release_dir
        for element in ("OmniCrawler.app", "Contents", "MacOS"):
            binary_root /= element
            if not _plain_dir(binary_root):
                raise RuntimeError(f"missing plain application directory: {binary_root}")
        _check_product_state(binary_root)


def _profile_env(private: Path) -> dict[str, str]:
    # Don't even fetch inherited values for project secrets or for tool paths
    # that would let the runner borrow installed assets.
    blocked = {
        "OMNICRAWL_MASTER_PASSWORD", "OMNICRAWL_TEMP_ROOT", "OMNICRAWL_KEYRING_DISABLE", "PYTHON_KEYRING_BACKEND",
        "PLAYWRIGHT_BROWSERS_PATH", "OMNICRAWL_SELENIUM_DRIVER", "OMNICRAWL_CHROME_BINARY",
        "TESSERACT_CMD", "TESSDATA_PREFIX", "PADDLE_PDX_CACHE_HOME", "PADDLE_HOME",
        "HF_HOME", "MODELSCOPE_CACHE",
    }
    env = {
        name: os.environ[name] for name in os.environ
        if name.upper() not in blocked and not name.upper().startswith(("OMNICRAWL_SECRET_", "OMNICRAW_SECRET_"))
    }
    # The existing versioned-install override controls only app data.
    # Frozen resource discovery still follows the packaged executable.
    for keys, dirname in (
        (("OMNICRAWL_INSTALL_ROOT",), "profile"),
        (("HOME", "USERPROFILE"), "home"),
        (("APPDATA",), "roaming"),
        (("LOCALAPPDATA",), "local"),
        (("OMNICRAWL_TEMP_ROOT", "TEMP", "TMP", "TMPDIR"), "temp"),
        (("XDG_CACHE_HOME",), "cache"),
        (("XDG_CONFIG_HOME",), "config"),
        (("XDG_DATA_HOME",), "data"),
        (("XDG_STATE_HOME",), "state"),
    ):
        directory = private / dirname
        directory.mkdir()
        env.update(dict.fromkeys(keys, str(directory)))
    (private / "profile" / "PORTABLE.flag").touch()
    env.update(
        # SecretsStore honors its own disable flag. The separate direct
        # credentials lookup uses python-keyring's shipped no-op backend.
        OMNICRAWL_SECRET_STORE_PATH=str(private / "profile" / "secrets.bin"),
        OMNICRAWL_KEYRING_DISABLE="1",
        PYTHON_KEYRING_BACKEND="keyring.backends.null.Keyring",
        PYTHONIOENCODING="utf-8",
        PYTHONUTF8="1",
    )
    return env


def run_build_smoke(release_dir: Path, scratch_root: Path, edition: str, *, verify: bool, macos_dmg: bool) -> None:
    check_pristine_release(release_dir, macos_dmg=macos_dmg)
    release_dir = release_dir.resolve(strict=True)
    scratch_root = scratch_root.resolve(strict=True)
    if scratch_root.is_relative_to(release_dir.parent):
        raise RuntimeError("smoke workspace must be outside the directory selected for packaging")
    executable = _resolve_executable(release_dir)
    if executable is None:
        raise FileNotFoundError(f"no staged CLI under {release_dir}")
    report_path = release_dir / "CAPABILITIES.json"
    if not verify and _lstat(report_path) is not None:
        raise RuntimeError("capabilities report already exists in release staging")
    with TemporaryDirectory(prefix="portable-build-smoke-", dir=scratch_root) as temp:
        private = Path(temp)
        env = _profile_env(private)
        cwd = private / "cwd"
        cwd.mkdir()

        def run(*args: str, capture: bool = False) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [str(executable), *args], check=True, timeout=180, cwd=cwd, env=env,
                stdout=subprocess.PIPE if capture else None, encoding="utf-8",
            )

        if verify:
            # The runtime-verify handler reads the real staging manifest/tree;
            # executable startup still uses the separate writable profile/cwd.
            run("runtime-verify", "--root", str(release_dir))
        else:
            run("--version")
            run("templates", "validate")
            result = run("capabilities", "--verify-imports", "--portable-paths", capture=True)
            if not isinstance(json.loads(result.stdout), dict):
                raise RuntimeError("expected a JSON capabilities object from the staged CLI")
            run_smoke_test(release_dir, edition, cwd=cwd, env=env, work_root=private / "temp")
            check_pristine_release(release_dir, macos_dmg=macos_dmg)
            # The sole smoke-produced deliverable. Don't overwrite an existing
            # report or follow a stale link in the packaging tree.
            with report_path.open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(result.stdout)
        check_pristine_release(release_dir, macos_dmg=macos_dmg)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("release_dir", type=Path)
    parser.add_argument("--scratch-root", type=Path, required=True)
    parser.add_argument("--edition", default="Standard")
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--macos-dmg", action="store_true")
    args = parser.parse_args()
    run_build_smoke(
        args.release_dir.absolute(), args.scratch_root, args.edition,
        verify=args.verify, macos_dmg=args.macos_dmg,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
