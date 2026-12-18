"""Cold explicit confirmation of the original local delivery key, never a resume."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from omnicrawler.runtime.run_control import RunControl
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.verified_delivery import VerifiedDeliveryUnavailableError, read_verified_delivery
from tools.child_env import utf8_env

_COLD_WRITER = """
import sys
from pathlib import Path
from omnicrawler.pipeline import Pipeline
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.state import StateStore

path, mode = Path(sys.argv[1]), sys.argv[2]
emit = Pipeline._emit
finish = StateStore.finish_run

def observed(self, event, **context):
    if event != "after_run":
        return emit(self, event, **context)
    if mode == "incomplete":
        raise SystemExit(74)
    out = emit(self, event, **context)
    (path.parent / "owned-observer-finished").write_text("once", encoding="ascii")
    return out

def interrupted(self, run_id, status, summary, **kwargs):
    if status == "succeeded":
        raise SystemExit(75)
    return finish(self, run_id, status, summary, **kwargs)

Pipeline._emit = observed
StateStore.finish_run = interrupted
ApplicationService(path).run()
"""


def _cli(config: Path, run_id: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-m", "omnicrawler", "recovery", "-c", str(config),
         "continue", "--run-id", run_id],
        cwd=config.parent, capture_output=True, text=True, encoding="utf-8", env=utf8_env(), timeout=30, check=False,
    )


def _state(db: Path) -> tuple[list, list, list]:
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        return (
            conn.execute("SELECT run_id,status,finished_at FROM runs ORDER BY rowid").fetchall(),
            conn.execute("SELECT run_id,to_state,reason FROM run_state_events ORDER BY rowid").fetchall(),
            conn.execute("SELECT idempotency_key,exporter,status,result_json FROM export_commits ORDER BY rowid").fetchall(),
        )


def _files(directory: Path) -> dict[str, str]:
    return {file.relative_to(directory).as_posix(): hashlib.sha256(file.read_bytes()).hexdigest()
            for file in directory.rglob("*") if file.is_file()}


def _database_bytes(work: Path) -> dict[str, tuple[int, str]]:
    return {
        path.name: (path.stat().st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest())
        for path in work.iterdir() if path.is_file() and "state.sqlite3" in path.name
    }


def _write_owned_config(root: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, dict]:
    home = root / "profile"
    home.mkdir()
    for name in ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
                 "XDG_CACHE_HOME", "OMNICRAWL_INSTALL_ROOT", "OMNICRAWL_PORTABLE_ROOT"):
        monkeypatch.setenv(name, str(home))
    path = root / "task.json"
    cfg = {
        "project": {"name": "owned-k16-recovery", "root": ".", "workspace": "work", "task_id": "owned-k16"},
        "source": {"kind": "file", "local_files": ["fixture.json"]},
        "extract": {"mode": "json", "item_path": "$[*]"},
        "ai": {"mode": "disabled"}, "egress": {"enabled": False}, "audit": {"chain_enabled": False},
        "updates": {"enabled": False, "notifications": {"enabled": False}},
        "plugins": {"paths": [], "enabled_market_plugins": []},
        "outputs": {"jsonl": True, "csv": True, "xlsx": False, "verify_jsonl": True,
                    "verify_records_csv": True, "retain_verified_previous": True},
    }
    path.write_text(json.dumps(cfg), encoding="utf-8")
    return path, cfg


@pytest.mark.parametrize("case", [
    "qualifies", "incomplete", "stop", "config-drift", "summary-drift", "input-drift", "other-key", "writer-vanished",
])
def test_only_finished_effects_allow_one_cold_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    config, cfg = _write_owned_config(tmp_path, monkeypatch)
    source, work = tmp_path / "fixture.json", tmp_path / "work"
    source.write_text('[{"amount":"29"}]', encoding="utf-8")
    original = ApplicationService(config).run()
    assert original["status"] == "succeeded"
    a = original["run_id"]
    source.write_text('[{"amount":"31"}]', encoding="utf-8")
    producer = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-c", _COLD_WRITER, str(config), case],
        cwd=tmp_path, capture_output=True, text=True, encoding="utf-8", env=utf8_env(), timeout=30, check=False,
    )
    assert producer.returncode == (74 if case == "incomplete" else 75), producer.stderr
    assert (tmp_path / "owned-observer-finished").exists() == (case != "incomplete")
    db = work / "state.sqlite3"
    initial = _state(db)
    [(row_a, _, _), (b, status, ended)] = initial[0]
    assert row_a == a and status == "running" and ended is None and len(initial[2]) == 2
    assert initial[2][1][:3] == (f"{b}:export:default", "default", "succeeded")
    old = read_verified_delivery(work, a)
    assert old.placement == "prior_receipt_in_rollback" and old.records[0]["data"]["amount"] == "29"
    with pytest.raises(VerifiedDeliveryUnavailableError):
        read_verified_delivery(work, b)
    if case == "stop":
        RunControl(work).request_stop()
    if case == "config-drift":
        cfg["crawl"] = {"max_requests": 25}
        config.write_text(json.dumps(cfg), encoding="utf-8")
    if case == "summary-drift":
        summary = work / "output" / "pipeline_summary.json"
        summary.write_bytes(summary.read_bytes() + b" ")
    if case == "input-drift":
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("UPDATE records SET data_json=? WHERE run_id=?", ('{"amount":"99"}', b))
    before = _files(work / "output")
    if case == "writer-vanished":
        from omnicrawler.core.config import load_config
        from omnicrawler.runtime.recovery import RecoveryCenter
        from omnicrawler.services.verified_delivery import PendingDeliveryCustodyError

        native_connect = sqlite3.connect
        captured = tmp_path / "prior-state.sqlite3"

        def disconnect_at_writer(path, *args, **kwargs):
            if path == db.as_uri() + "?mode=rw":
                # Simulate the owning process withdrawing this synthetic store right before SQLite opens it.
                db.rename(captured)
            return native_connect(path, *args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(sqlite3, "connect", disconnect_at_writer)
            with pytest.raises(PendingDeliveryCustodyError):
                RecoveryCenter(load_config(config)).continue_incomplete(run_id=b)
        assert captured.is_file() and not db.exists() and _files(work / "output") == before
        return
    result = _cli(config, a if case == "other-key" else b)
    assert _files(work / "output") == before and read_verified_delivery(work, a) == old
    final = _state(db)
    if case != "qualifies":
        assert result.returncode != 0 and final == initial
        with pytest.raises(VerifiedDeliveryUnavailableError):
            read_verified_delivery(work, b)
        return
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"status": "confirmed", "run_id": b, "recovered_runs": []}
    assert final[0][0] == initial[0][0] and final[0][1][:2] == (b, "succeeded") and final[0][1][2]
    assert final[1] == [*initial[1], (b, "succeeded", "finish")] and final[2] == initial[2]
    new = read_verified_delivery(work, b)
    assert new.placement == "published" and new.records[0]["data"]["amount"] == "31"
    database_before = _database_bytes(work)
    repeated = _cli(config, b)
    assert repeated.returncode == 0, repeated.stderr
    assert json.loads(repeated.stdout)["status"] == "already_confirmed"
    assert _database_bytes(work) == database_before and _state(db) == final and _files(work / "output") == before


@pytest.mark.parametrize("old_case", ["schema-v1", "current-unsealed", "live-journal-sidecars"])
def test_old_state_refuses_without_migration_or_touching_sidecars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, old_case: str,
) -> None:
    config, _ = _write_owned_config(tmp_path, monkeypatch)
    work = tmp_path / "work"
    work.mkdir()
    db = work / "state.sqlite3"
    if old_case == "current-unsealed":
        from omnicrawler.state import StateStore

        with StateStore(db) as state:
            run_id = state.start_run("owned-k16-recovery", str(config), task_id="owned-k16")
            with state.conn:
                state.conn.execute("ALTER TABLE responses DROP COLUMN charset")
    else:
        run_id = "a" * 32
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("CREATE TABLE old_state_sentinel (value TEXT NOT NULL)")
            conn.execute("INSERT INTO old_state_sentinel VALUES ('keep exactly')")
            conn.execute("PRAGMA user_version=1")
    if old_case == "live-journal-sidecars":
        for suffix in ("-wal", "-shm"):
            (work / (db.name + suffix)).write_bytes(b"owned-sidecar-sentinel")
    before = _database_bytes(work)
    result = _cli(config, run_id)
    assert result.returncode != 0 and _database_bytes(work) == before


def test_extra_pdf_manifest_never_qualifies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from omnicrawler.core.config import load_config
    from omnicrawler.services.verified_delivery import _terminal_scope

    path, _ = _write_owned_config(tmp_path, monkeypatch)
    config = load_config(path)
    assert _terminal_scope(config)
    config.section("download")["verified_pdf_manifest"] = True
    assert not _terminal_scope(config)


def test_read_verified_delivery_preview_does_not_change_sqlite_sidecars(tmp_path, monkeypatch):
    config, _cfg = _write_owned_config(tmp_path, monkeypatch)
    source = tmp_path / "fixture.json"
    source.write_text('[{"amount":"29"}]', encoding="utf-8")
    result = ApplicationService(config).run()
    work = tmp_path / "work"
    before = _database_bytes(work)
    preview = read_verified_delivery(work, result["run_id"])
    assert preview.records[0]["data"]["amount"] == "29"
    assert _database_bytes(work) == before
