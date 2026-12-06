"""Update persisted task history without reducing it to the displayed cache."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any


def history_instance(record: dict[str, Any]) -> tuple[str, str]:
    run = record.get("history_run_id")
    if isinstance(run, str) and run:
        return ("run", run)
    return (str(record.get("task_id", "")), str(record.get("started_at", "")))


def update_latest_history_record(
    path: Path, task_id: str, status: str, finished_at: str, *, history_run_id: str = "", run_id: str = "",
) -> None:
    if not path.is_file():
        return
    stat = path.stat()
    target_offset = None
    replacement = b""
    with path.open("rb") as source:
        while True:
            offset = source.tell()
            line = source.readline()
            if not line:
                break
            try:
                record = json.loads(line)
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue  # Preserve lines whose schema or encoding we do not understand.
            if (isinstance(record, dict) and record.get("task_id") == task_id
                    and (not history_run_id or record.get("history_run_id") == history_run_id)):
                record["status"] = status
                record["finished_at"] = finished_at
                if history_run_id and run_id:
                    record["run_id"] = run_id
                target_offset = offset
                ending = b"\r\n" if line.endswith(b"\r\n") else (b"\n" if line.endswith(b"\n") else b"")
                replacement = json.dumps(record, ensure_ascii=False).encode("utf-8") + ending
    if target_offset is None:
        return

    with tempfile.TemporaryDirectory(prefix=".history-", dir=path.parent) as scratch:
        staged = Path(scratch) / "history.jsonl"
        with path.open("rb") as source, staged.open("wb") as output:
            while True:
                offset = source.tell()
                line = source.readline()
                if not line:
                    break
                output.write(replacement if offset == target_offset else line)
        current = path.stat()
        if (stat.st_size, stat.st_mtime_ns, stat.st_ino) != (current.st_size, current.st_mtime_ns, current.st_ino):
            raise RuntimeError("Task history changed while updating; nothing was replaced")
        os.replace(staged, path)
