"""A config backup is restored to a task, not run from the backup shelf."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.runtime.recovery import RecoveryCenter
from tools.child_env import utf8_env


@pytest.mark.parametrize("template_location", ["project", "backups"])
def test_cli_rollback_validates_relative_dependencies_at_destination(tmp_path: Path, template_location: str) -> None:
    project = tmp_path / "project"
    backups = tmp_path / "backups"
    operator = tmp_path / "operator"
    for directory in (project, backups, operator):
        directory.mkdir()
    current = project / "task.yaml"
    backup = backups / "task.yaml"
    original = (
        b"project: {name: current, root: ., workspace: work}\n"
        b"source: {kind: file, local_files: [items.json]}\n"
    )
    # Restoring the exact bytes also retains comments, non-ASCII text and CRLF.
    candidate = (
        "# 归档副本\r\n"
        "project: {name: restored, root: ., workspace: work}\r\n"
        "source: {kind: file, local_files: [items.json]}\r\n"
        "download: {enabled: true, extensions: [.pdf]}\r\n"
        "processors: {pdf: {enabled: true, project_config: settings/papers.yaml}}\r\n"
    ).encode()
    current.write_bytes(original)
    backup.write_bytes(candidate)
    (project / "items.json").write_text("[]", encoding="utf-8")
    resource = tmp_path / template_location / "settings" / "papers.yaml"
    resource.parent.mkdir()
    resource.write_text("project: {name: papers}\n", encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "omnicrawler", "recovery", "rollback-config",
         "-c", str(current), "--backup", str(backup), "--apply", "--json"],
        cwd=operator, capture_output=True, encoding="utf-8", timeout=30, check=False,
        env=utf8_env({"PYTHONPATH": str(Path(__file__).resolve().parents[3] / "src")}),
    )
    result = json.loads(proc.stdout)
    assert backup.read_bytes() == candidate
    if template_location == "project":
        assert proc.returncode == 0, result
        assert Path(result["config"]) == current
        assert current.read_bytes() == candidate
        assert Path(result["previous_config"]).read_bytes() == original
    else:
        assert proc.returncode == 2 and result["ok"] is False, result
        assert str(project / "settings" / "papers.yaml") in result["error"]["message"]
        assert current.read_bytes() == original
        assert not list(project.glob("*.before-rollback-*"))
    assert not list(project.glob(".pending-rollback-*"))


def test_rollback_publication_failure_keeps_both_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    current, backup = tmp_path / "task.yaml", tmp_path / "backup.yaml"
    original = b"source: {kind: file, local_files: [items.json]}\n"
    candidate = b"# saved revision\n" + original
    current.write_bytes(original)
    backup.write_bytes(candidate)

    def busy(staged: Path, destination: Path) -> None:
        assert destination == current and staged.read_bytes() == candidate
        raise PermissionError("destination busy")

    monkeypatch.setattr(Path, "replace", busy)
    with pytest.raises(PermissionError, match="destination busy"):
        RecoveryCenter(load_config(current)).rollback_config(backup)
    assert current.read_bytes() == original and backup.read_bytes() == candidate
    assert not list(tmp_path.glob(".pending-rollback-*"))
