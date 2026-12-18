"""The new mandatory pair must not be hidden by successful optional pairs."""
from __future__ import annotations

from pathlib import Path

import pytest

from tools.gates import check_cross_repo_copies as gate


def _roots(tmp_path: Path) -> tuple[Path, tuple[Path, ...]]:
    main = tmp_path / "OmniCrawler"
    market = tmp_path / "OmniCrawler-market"
    checkers = (main / "tools/gates/check_component_recipes.py", market / "tools/check_component_recipes.py")
    helpers = (main / "tools/market/component_wheel_policy.py", market / "tools/component_wheel_policy.py")
    locks = (main / "tools/market/component_deps_lock.py", market / "tools/component_deps_lock.py")
    for item in (*checkers, *helpers, *locks):
        item.parent.mkdir(parents=True, exist_ok=True)
    for p in checkers:
        p.write_bytes(b"tags = ('windows', 'linux', 'macos', 'aarch64', 'x86_64')\n")
    for p in helpers:
        p.write_bytes(b"policy_revision = 1\n")
    for p in locks:
        p.write_bytes(b"fields = ('deps.lock.json', 'requires_dist', 'python_version')\n")
    return main, (*checkers, *helpers)


def test_required_companion_reports_exact_provenance(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    main, _ = _roots(tmp_path)
    assert gate.main(["--root", str(main)]) == 0
    assert "required wheel companion SHA-256:" in capsys.readouterr().out


@pytest.mark.parametrize("missing", [0, 1, 2, 3])
def test_missing_required_file_cannot_be_hidden_by_legacy_pair(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], missing: int,
) -> None:
    main, members = _roots(tmp_path)
    members[missing].unlink()
    assert gate.main(["--root", str(main)]) == 1
    assert "required shared wheel policy is unavailable or different" in capsys.readouterr().out


def test_equal_line_count_does_not_hide_policy_drift(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    main, members = _roots(tmp_path)
    members[-1].write_bytes(b"policy_revision = 2\n")
    assert gate.main(["--root", str(main)]) == 1
    assert "required wheel companions differ" in capsys.readouterr().out


def test_required_policy_read_failure_fails_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    main, members = _roots(tmp_path)
    original = Path.lstat

    def guarded_lstat(path: Path, *args, **kwargs):
        if path == members[-1]:
            raise PermissionError("owned simulated inspection failure")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", guarded_lstat)
    assert gate.main(["--root", str(main)]) == 1
    output = capsys.readouterr().out
    assert "PermissionError" in output and "owned simulated inspection failure" not in output
