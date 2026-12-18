"""Distinguish live SQLite state from files captured or explicitly read as bytes."""
from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..core.config import AppConfig


def _has_state_schema(connection: sqlite3.Connection) -> bool:
    # The canonical filename alone doesn't identify a StateStore.
    expected = {
        "runs": {"run_id", "project_name", "config_path", "summary_json"},
        "records": {"record_id", "run_id", "request_fingerprint", "data_json", "evidence_json"},
        "stage_checkpoints": {"run_id", "stage", "idempotency_key", "payload_json"},
    }
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return all(
        table in tables and columns <= {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
        for table, columns in expected.items()
    )


def is_sqlite_file(path: Path) -> bool:
    with path.open("rb") as stream:
        return stream.read(16) == b"SQLite format 3\0"


def is_owned_state_database(database: Path) -> bool:
    if not is_sqlite_file(database):
        return False
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro&immutable=1", uri=True)) as connection:
        return _has_state_schema(connection)


def sqlite_file_payloads(config: AppConfig, candidates: set[Path], state_snapshot: Path | None) -> set[Path]:
    """Only classify files the packager already selected; never open a source or recorded path."""
    if not candidates:
        return set()
    source = config.section("source")
    local_root = source.get("local_root") or ""
    entries = source.get("local_files")
    payloads: set[Path] = set()
    if isinstance(local_root, str) and isinstance(entries, list):
        # The file source resolves local_root from the config directory, not project.root.
        # Match lexically: unavailable external inputs must not prevent creating a backup.
        base = config.path.parent / local_root
        payloads = candidates.intersection(
            Path(os.path.abspath(base / os.path.expanduser(value)))
            for value in entries if isinstance(value, str) and value
        )
    if payloads == candidates or state_snapshot is None:
        return payloads

    # The captured database, including committed WAL, is the source of truth for
    # historical object roots and custom artifact locations, not today's settings.
    with closing(sqlite3.connect(state_snapshot.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        if not _has_state_schema(db):
            return payloads
        for table, column in (
            ("responses", "raw_path"), ("artifacts", "local_path"), ("artifact_run_receipts", "local_path"),
        ):
            if column not in {row[1] for row in db.execute(f"PRAGMA table_info({table})")}:
                continue
            for (value,) in db.execute(
                f"SELECT {column} FROM {table} WHERE {column} LIKE '%.db' OR {column} LIKE '%.sqlite' "
                f"OR {column} LIKE '%.sqlite3'"
            ):
                if isinstance(value, str):
                    path = Path(os.path.abspath(config.workspace / value))
                    if path in candidates:
                        payloads.add(path)
                        if len(payloads) == len(candidates):
                            return payloads
    return payloads


def sqlite_payload_stamp(path: Path) -> tuple[int, int, int, int]:
    # A byte-identical observation and a logical snapshot of a journaled live
    # database are different promises. Don't silently choose one for a dual-use file.
    for suffix in ("-wal", "-journal"):
        try:
            size = path.with_name(path.name + suffix).stat().st_size
        except FileNotFoundError:
            continue
        if size:
            raise ValueError(f"SQLite 输入或证据仍带有事务日志：{path.name}；请先关闭写入程序或使用独立的静态副本，再重新打包")
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def stable_readonly_sqlite_uri(path: Path) -> str:
    """Open a quiescent WAL database without creating WAL/SHM siblings; live logs keep plain ro."""
    try:
        sqlite_payload_stamp(path)
    except ValueError:
        return path.as_uri() + "?mode=ro"
    return path.as_uri() + "?mode=ro&immutable=1"
