from __future__ import annotations

import sqlite3
import zipfile
from pathlib import Path

import yaml

from omnicrawler.core.config import load_config
from omnicrawler.services.research_package import create_research_package, restore_package
from omnicrawler.state import StateStore


def test_research_package_scrubs_paths_and_restores_with_new_identity(tmp_path: Path) -> None:
    sender = tmp_path / "sender"
    sender.mkdir()
    config_path = sender / "task.yaml"
    config_path.write_text(
        "project: {name: share, task_id: sender-old, workspace: work}\n"
        "source: {seeds: [https://example.org], headers: {Authorization: 'Bearer share-secret'}}\n"
        "plugins: {permission_grants: {demo: {version: 1.0.0, artifact_sha256: \"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\", creator_fingerprint: creator, permissions: [records:read]}}}\n",
        encoding="utf-8",
    )
    raw = yaml.safe_load(config_path.read_text(encoding="utf8"))
    raw["plugins"]["paths"] = [str(tmp_path / "external-plugin")]
    config_path.write_text(yaml.safe_dump(raw), encoding="utf8")
    config = load_config(config_path)
    output = config.workspace / "output"
    output.mkdir(parents=True)
    (output / "summary.json").write_text('{"path": ' + repr(str(sender / "work" / "output")) + '}', encoding="utf-8")
    with StateStore(config.workspace / "state.sqlite3") as state:
        run = state.start_run("share", str(config_path))
        state.finish_run(run, "succeeded", {})
    package = tmp_path / "share.zip"
    create_research_package(config, package)
    with zipfile.ZipFile(package) as archive:
        assert all(str(sender) not in archive.read(name).decode("utf-8", errors="ignore") for name in archive.namelist())
        source = yaml.safe_load(archive.read("project/config.source.redacted.yaml"))
        for name in ("project/config.source.redacted.yaml", "project/config.redacted.yaml"):
            assert yaml.safe_load(archive.read(name))["plugins"]["paths"] == []
    assert source["plugins"]["permission_grants"] == {}
    restored = tmp_path / "receiver"
    restore_package(package, restored, new_identity=True)
    restored_config = yaml.safe_load((restored / "project/config.redacted.yaml").read_text(encoding="utf-8"))
    assert load_config(restored / "project/config.redacted.yaml").section("plugins")["paths"] == []
    assert restored_config["project"]["task_id"] != "sender-old"
    assert restored_config["project"]["task_id"]
    assert restored_config["plugins"]["permission_grants"] == {}
    assert str(sender) not in (restored / "project/output/summary.json").read_text(encoding="utf-8")
    assert str(sender).encode() not in (restored / "project/state.sqlite3").read_bytes()
    connection = sqlite3.connect(restored / "project/state.sqlite3")
    try:
        rows = connection.execute("SELECT config_path FROM runs").fetchall()
    finally:
        connection.close()
    assert rows and all(str(sender) not in str(row[0]) for row in rows)
