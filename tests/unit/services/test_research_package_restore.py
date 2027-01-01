"""Shared result packages preview first and never publish a rejected or cancelled restore."""
from __future__ import annotations

import hashlib
import shutil
import zipfile
from pathlib import Path

import pytest
import yaml

from omnicrawler.core.archive_security import UnsafePackageError
from omnicrawler.core.config import load_config
from omnicrawler.services.research_package import (
    ShareRestoreCancelledError,
    create_research_package,
    preview_research_package,
    restore_package,
)
from omnicrawler.state import StateStore


def _package(tmp_path: Path) -> tuple[Path, Path, str]:
    sender = tmp_path / "sender"
    sender.mkdir()
    config_path = sender / "task.yaml"
    config_path.write_text(yaml.safe_dump({
        "project": {"name": "shared", "task_id": "sender-old", "root": ".", "workspace": "work"},
        "source": {"kind": "static_html", "seeds": ["https://example.org"]},
        "plugins": {"paths": [], "permission_grants": {}},
    }), encoding="utf-8")
    config = load_config(config_path)
    output = config.workspace / "output"
    output.mkdir(parents=True)
    (output / "records.jsonl").write_text('{"run_id":"old","data":{"value":"old-value"}}\n', encoding="utf-8")
    (output / "summary.json").write_text('{"records":1,"files":{}}', encoding="utf-8")
    with StateStore(config.workspace / "state.sqlite3") as state:
        run = state.start_run("shared", str(config_path))
        state.finish_run(run, "succeeded", {})
    package = tmp_path / "share.zip"
    create_research_package(config, package)
    return sender, package, config_path.read_text(encoding="utf-8")


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_preview_binds_bytes_mode_target_and_restore_rekeys_new_identity(tmp_path: Path) -> None:
    sender, package, _text = _package(tmp_path)
    destination = tmp_path / "receiver" / "project-copy"
    package_sha = _sha(package)
    preview = preview_research_package(package, destination, new_identity=True)
    assert preview["preview_only"] is True and preview["package_sha256"] == package_sha
    assert preview["mode"] == "shared_result" and preview["identity"] == "new"
    assert preview["target"] == str(destination.resolve()) and preview["target_state"] == "new"
    assert preview["state_included"] is True and preview["platform"] == "compatible"
    assert not destination.exists() and preview["redaction"] == {
        "plugins_paths_empty": True, "permission_grants_empty": True, "market_plugins_disabled": True}
    with pytest.raises(ValueError, match="已变化"):
        restore_package(package, destination, expected_sha256="0" * 64)
    assert not destination.exists()
    result = restore_package(package, destination, new_identity=True, expected_sha256=package_sha)
    assert result["verified"] is True and result["package_sha256"] == package_sha and _sha(package) == package_sha
    restored = destination / "project"
    configs = [yaml.safe_load((restored / name).read_text(encoding="utf-8")) for name in (
        "config.redacted.yaml", "config.source.redacted.yaml")]
    new_id = configs[0]["project"]["task_id"]
    assert new_id and new_id != "sender-old" and configs[1]["project"]["task_id"] == new_id
    import sqlite3
    with sqlite3.connect(restored / "state.sqlite3") as connection:
        keys = [row[0] for row in connection.execute("SELECT task_key FROM run_identities")]
        paths = [row[0] for row in connection.execute("SELECT config_path FROM runs")]
    assert keys == ["id:" + new_id]
    assert paths and all(str(destination) in path for path in paths)
    assert str(sender).encode() not in (restored / "state.sqlite3").read_bytes()


def _rewrite_zip(package: Path, target: Path, mutate) -> None:
    with zipfile.ZipFile(package) as source:
        entries = [(info, source.read(info.filename)) for info in source.infolist()]
    entries = mutate(entries)
    with zipfile.ZipFile(target, "w") as output:
        for info, payload in entries:
            output.writestr(info, payload)


@pytest.mark.parametrize("variant", ["tampered", "missing", "duplicate"])
def test_bad_share_package_is_rejected_without_creating_target(tmp_path: Path, variant: str) -> None:
    _sender, package, _text = _package(tmp_path)
    bad = tmp_path / (variant + ".zip")
    if variant == "tampered":
        def mutate(entries):
            return [(info, payload + (b"x" if info.filename == "project/output/records.jsonl" else b""))
                    for info, payload in entries]
    elif variant == "missing":
        def mutate(entries):
            return [(info, payload) for info, payload in entries if info.filename != "project/output/records.jsonl"]
    else:
        def mutate(entries):
            return [*entries, entries[0]]
    _rewrite_zip(package, bad, mutate)
    package_sha = _sha(bad)
    destination = tmp_path / ("target-" + variant)
    with pytest.raises(UnsafePackageError if variant != "tampered" else ValueError):
        restore_package(bad, destination, expected_sha256=package_sha)
    assert not destination.exists() and not list(tmp_path.glob(".omnicrawler-share-*"))
    assert _sha(bad) == package_sha


def test_cancel_during_extract_leaves_no_target_or_stage(tmp_path: Path) -> None:
    _sender, package, _text = _package(tmp_path)
    package_sha = _sha(package)
    destination = tmp_path / "cancelled" / "target"
    checks = {"count": 0}
    def cancel() -> bool:
        checks["count"] += 1
        return checks["count"] > 1
    with pytest.raises(ShareRestoreCancelledError):
        restore_package(package, destination, cancel=cancel, expected_sha256=package_sha)
    assert not destination.exists(), list(tmp_path.rglob("*"))
    assert not list(destination.parent.glob(".omnicrawler-share-*")) if destination.parent.exists() else True
    assert _sha(package) == package_sha
    # A later retry still succeeds on the unchanged source package.
    assert restore_package(package, destination, expected_sha256=package_sha)["verified"] is True
    assert (destination / "project" / "output" / "records.jsonl").is_file()
    shutil.rmtree(destination.parent, ignore_errors=True)
