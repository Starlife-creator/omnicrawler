import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
import zipfile
from contextlib import closing
from pathlib import Path

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.core.database_lease import pending_restore_path
from omnicrawler.services.workspace import WorkspaceManager
from omnicrawler.state import StateStore
from omnicrawler.state.migrations import SCHEMA_VERSION


def manager(tmp_path):
    config = tmp_path / "task.yaml"
    config.write_text(f"project: {{name: original, workspace: '{tmp_path / '工作区 data'}'}}\n"
                      "source: {kind: static_html, seeds: [https://example.org/]}\n", encoding="utf-8")
    value = WorkspaceManager(load_config(config))
    value.initialize()
    return value


def test_rollback_restores_delivery_bytes_and_preserves_replaced_output(tmp_path):
    value = manager(tmp_path)
    output = value.root / "output"
    nested = output / "nested"
    nested.mkdir(parents=True, exist_ok=True)
    (output / "records.jsonl").write_bytes(b'{"id":"A"}\n')
    (nested / "page.txt").write_text("A page", encoding="utf-8")
    snapshot = value.snapshot("A accepted")
    (output / "records.jsonl").write_bytes(b'{"id":"B"}\n')
    (nested / "page.txt").write_text("B page", encoding="utf-8")
    restored = value.rollback(snapshot)
    assert (output / "records.jsonl").read_bytes() == b'{"id":"A"}\n'
    assert (nested / "page.txt").read_text(encoding="utf-8") == "A page"
    with zipfile.ZipFile(Path(restored["rollback_snapshot"])) as archive:
        assert archive.read("output/records.jsonl") == b'{"id":"B"}\n'
        assert archive.read("output/nested/page.txt") == b"B page"


def test_rollback_restores_current_dataset_and_preserves_replaced(tmp_path):
    value = manager(tmp_path)
    output = value.root / "output"
    current = value.root / "current" / "output"
    current.mkdir(parents=True)
    (output / "records.jsonl").write_bytes(b'A\n')
    (current / "records.jsonl").write_bytes(b'A current\n')
    (current / "summary.json").write_bytes(b'A summary\n')
    snapshot = value.snapshot("A accepted")
    (output / "records.jsonl").write_bytes(b'B\n')
    (current / "records.jsonl").write_bytes(b'B current\n')
    restored = value.rollback(snapshot)
    assert (output / "records.jsonl").read_bytes() == b'A\n'
    assert (current / "records.jsonl").read_bytes() == b'A current\n'
    assert (current / "summary.json").read_bytes() == b'A summary\n'
    with zipfile.ZipFile(Path(restored["rollback_snapshot"])) as archive:
        assert archive.read("output/records.jsonl") == b'B\n'
        assert archive.read("current/output/records.jsonl") == b'B current\n'


def test_snapshot_roundtrips_highly_compressible_delivery(tmp_path):
    value = manager(tmp_path)
    payload = b'{"region":"north","stock":0,"state":"unchanged"}\n' * 4000
    output = value.root / "output" / "records.jsonl"
    output.write_bytes(payload)
    snapshot = value.snapshot("repetitive delivery")
    output.write_bytes(b"changed\n")
    value.rollback(snapshot)
    assert output.read_bytes() == payload


def test_rollback_removes_current_created_after_snapshot(tmp_path):
    value = manager(tmp_path)
    snapshot = value.snapshot("no current yet")
    current = value.root / "current" / "output"
    current.mkdir(parents=True)
    (current / "records.jsonl").write_bytes(b'stale current\n')
    value.rollback(snapshot)
    assert not (value.root / "current").exists()


def test_tampered_snapshot_output_is_refused_before_publish(tmp_path):
    value = manager(tmp_path)
    output = value.root / "output"
    (output / "records.jsonl").write_bytes(b'{"id":"A"}\n')
    snapshot = value.snapshot("A accepted")
    (output / "records.jsonl").write_bytes(b'{"id":"B"}\n')
    bad = value.root / "snapshots" / "bad-output.zip"
    with zipfile.ZipFile(snapshot) as source, zipfile.ZipFile(bad, "w") as target:
        for info in source.infolist():
            data = source.read(info.filename)
            if info.filename == "output/records.jsonl":
                data = b'{"id":"tampered"}\n'
            target.writestr(info, data)
    with pytest.raises(ValueError, match="哈希"):
        value.rollback(bad)
    assert (output / "records.jsonl").read_bytes() == b'{"id":"B"}\n'


def test_invalid_snapshot_config_cannot_replace_current_config(tmp_path):
    value = manager(tmp_path)
    original = value.config.path.read_bytes()
    bad = value.root / "snapshots" / "invalid.zip"
    with zipfile.ZipFile(bad, "w") as archive:
        archive.writestr("config.yaml", "project: [invalid")
    with pytest.raises(ValueError):
        value.rollback(bad)
    assert value.config.path.read_bytes() == original


def test_invalid_database_cannot_be_published(tmp_path):
    value = manager(tmp_path)
    database = value.root / "state.sqlite3"
    with StateStore(database):
        pass
    original = value.config.path.read_bytes()
    bad = value.root / "snapshots" / "invalid-db.zip"
    with zipfile.ZipFile(bad, "w") as archive:
        archive.writestr("config.yaml", original)
        archive.writestr("state.sqlite3", b"invalid database")
    with pytest.raises((ValueError, sqlite3.DatabaseError)):
        value.rollback(bad)
    with sqlite3.connect(database) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def _set_user_version(database, version):
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute(f"PRAGMA user_version={version}")


def test_future_schema_with_valid_snapshot_hashes_is_refused_before_writes(tmp_path):
    value = manager(tmp_path)
    database = value.root / "state.sqlite3"
    with StateStore(database):
        pass
    _set_user_version(database, SCHEMA_VERSION + 1)
    future = value.snapshot("created by a newer app")
    _set_user_version(database, SCHEMA_VERSION)
    live_config = value.config.path.read_bytes().replace(b"original", b"current")
    value.config.path.write_bytes(live_config)
    with StateStore(database) as state:
        live_run = state.start_run("current", "current.yaml")

    with pytest.raises(ValueError, match="版本.*高于"):
        value.rollback(future)

    assert value.config.path.read_bytes() == live_config
    assert set(future.parent.iterdir()) == {future}
    assert not pending_restore_path(database).exists()
    with StateStore(database) as state:
        assert [row["run_id"] for row in state.rows("SELECT run_id FROM runs")] == [live_run]


@pytest.mark.parametrize("interrupted", [False, True], ids=["compensation", "restart"])
def test_failed_rollback_recovers_even_a_newer_original_database(tmp_path, monkeypatch, interrupted):
    value = manager(tmp_path)
    database = value.root / "state.sqlite3"
    with StateStore(database):
        pass
    supported = value.snapshot("supported target")
    live_config = value.config.path.read_bytes().replace(b"original", b"current")
    value.config.path.write_bytes(live_config)
    with StateStore(database) as state:
        live_run = state.start_run("current", "current.yaml")
    _set_user_version(database, SCHEMA_VERSION + 1)
    apply_pair = value._apply_staged

    def interrupt(config, staged_database):
        if config == live_config and interrupted:
            raise OSError("interrupted compensation")
        apply_pair(config, staged_database)
        if config != live_config:
            raise OSError("interrupted rollback")

    monkeypatch.setattr(value, "_apply_staged", interrupt)
    with pytest.raises(OSError, match="interrupted"):
        value.rollback(supported)
    if interrupted:
        assert pending_restore_path(database).is_file()
        WorkspaceManager(value.config).initialize()
    assert not pending_restore_path(database).exists()
    assert value.config.path.read_bytes() == live_config
    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION + 1
        assert connection.execute("SELECT run_id FROM runs").fetchall() == [(live_run,)]


def test_active_state_store_blocks_rollback_before_mutation(tmp_path):
    value = manager(tmp_path)
    database = value.root / "state.sqlite3"
    with StateStore(database):
        pass
    snapshot = value.snapshot("before")
    original = value.config.path.read_bytes()
    changed = original.replace(b"original", b"current")
    value.config.path.write_bytes(changed)
    with StateStore(database):
        with pytest.raises(RuntimeError, match="使用|占用"):
            value.rollback(snapshot)
    assert value.config.path.read_bytes() == changed


def test_full_package_contains_committed_database_without_live_wal(tmp_path):
    value = manager(tmp_path)
    with StateStore(value.root / "state.sqlite3") as state:
        run = state.start_run("test", "test.yaml")
        package = tmp_path / "full.zip"
        value.package(package)
        with zipfile.ZipFile(package) as archive:
            assert not any(name.endswith(("-wal", "-shm", ".lock")) for name in archive.namelist())
            payload = archive.read("project/workspace/state.sqlite3")
    restored = tmp_path / "restored.sqlite3"
    restored.write_bytes(payload)
    with sqlite3.connect(restored) as connection:
        assert connection.execute("SELECT run_id FROM runs").fetchone()[0] == run


def test_interrupted_rollback_restores_original_pair_before_store_open(tmp_path):
    value = manager(tmp_path)
    database = value.root / "state.sqlite3"
    with StateStore(database) as state:
        original_run = state.start_run("original", "test.yaml")
    original_config = value.config.path.read_bytes()
    preserved = value.snapshot("before interrupted rollback")
    value.config.path.write_bytes(original_config.replace(b"original", b"changed"))
    with StateStore(database) as state:
        state.start_run("changed", "test.yaml")
    pending = pending_restore_path(database)
    pending.write_text(json.dumps({"preserved": preserved.name,
                                   "sha256": hashlib.sha256(preserved.read_bytes()).hexdigest()}), encoding="utf-8")
    with pytest.raises(RuntimeError, match="回滚"):
        StateStore(database)
    assert value.health()["ok"]
    assert value.config.path.read_bytes() == original_config
    assert not pending.exists()
    with StateStore(database) as state:
        assert [row["run_id"] for row in state.rows("SELECT run_id FROM runs")] == [original_run]


def test_other_process_lease_blocks_then_releases_after_crash(tmp_path):
    value = manager(tmp_path)
    database = value.root / "state.sqlite3"
    with StateStore(database):
        pass
    snapshot = value.snapshot("original")
    ready = tmp_path / "ready"
    script = """from pathlib import Path
import sys
from omnicrawler.state import StateStore
with StateStore(Path(sys.argv[1])):
    Path(sys.argv[2]).write_text('ready')
    sys.stdin.readline()
"""
    process = subprocess.Popen([sys.executable, "-c", script, str(database), str(ready)],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0)
    try:
        deadline = time.monotonic() + 10
        while not ready.exists() and time.monotonic() < deadline and process.poll() is None:
            time.sleep(0.01)
        assert ready.exists(), "子进程未成功持有数据库"
        with pytest.raises(RuntimeError, match="使用|占用"):
            value.rollback(snapshot)
    finally:
        process.kill()
        process.communicate(timeout=10)
    assert value.rollback(snapshot)["restored"] == str(snapshot.resolve())


def test_failed_package_keeps_previous_archive(tmp_path, monkeypatch):
    value = manager(tmp_path)
    target = tmp_path / "full.zip"
    target.write_bytes(b"previous archive")

    def fail(archive, name, payload, *args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(zipfile.ZipFile, "writestr", fail)
    with pytest.raises(OSError, match="disk full"):
        value.package(target)
    assert target.read_bytes() == b"previous archive"


def test_rollback_does_not_restore_revoked_plugin_permission_grants(tmp_path):
    import yaml

    from omnicrawler.services.plugin_application import (
        PluginActivationPreview,
        PluginApplicationService,
    )

    path = tmp_path / "task.yaml"
    preview = PluginActivationPreview(
        plugin_id="demo-plugin", name="demo-plugin", version="1.0.0",
        artifact_sha256="a" * 64, creator_fingerprint="creator-1",
        permissions=("records:read", "artifacts:write"),
    )
    raw = {
        "project": {"name": "grants", "workspace": "work"},
        "source": {"kind": "static_html", "seeds": ["https://example.org/"]},
        "plugins": PluginApplicationService.enable_project_plugin({}, preview),
    }
    path.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    manager = WorkspaceManager(load_config(path))
    manager.initialize()
    snapshot = manager.snapshot("A with plugin grant")
    with zipfile.ZipFile(snapshot) as archive:
        old = yaml.safe_load(archive.read("config.yaml"))
    assert old["plugins"]["enabled_market_plugins"] == ["demo-plugin"]
    assert "demo-plugin" in old["plugins"]["permission_grants"]

    current = yaml.safe_load(path.read_text(encoding="utf-8"))
    current["plugins"] = PluginApplicationService.disable_project_plugin(current["plugins"], "demo-plugin")
    path.write_text(yaml.safe_dump(current, allow_unicode=True, sort_keys=False), encoding="utf-8")
    manager.rollback(snapshot)
    restored = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert "demo-plugin" not in restored["plugins"]["permission_grants"]
    assert "demo-plugin" not in restored["plugins"]["enabled_market_plugins"]
    from omnicrawler.plugins.plugin_selection import TaskPlugins

    def refuse_entry(*_args):
        raise AssertionError("revoked plugin must not be inspected or verified")

    assert TaskPlugins(load_config(path), refuse_entry).scope("demo-plugin", tmp_path / "missing.py") == "disabled"


def test_rollback_does_not_restore_revoked_legacy_approved_permissions(tmp_path):
    import yaml

    path = tmp_path / "task.yaml"
    plugins = {"approved_permissions": ["records:read"]}
    raw = {
        "project": {"name": "legacy", "workspace": "work"},
        "source": {"kind": "static_html", "seeds": ["https://example.org/"]},
        "plugins": plugins,
    }
    path.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    manager = WorkspaceManager(load_config(path))
    manager.initialize()
    snapshot = manager.snapshot("A with legacy permission")
    plugins["approved_permissions"] = []
    path.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    manager.rollback(snapshot)
    restored = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert restored["plugins"]["approved_permissions"] == []
