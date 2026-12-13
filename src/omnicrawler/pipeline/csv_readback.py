"""Independent logical readback of the built-in records.csv, not the side tables."""
from __future__ import annotations

import csv
import json
import stat
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, TextIO

from ..core.utils import excel_safe
from .record_readback import RecordLabel

_BASE = ("record_id", "source_url", "record_type", "created_at")
_Field = tuple[str, ...]


def _leaves(value: Any, path: _Field = ()) -> Iterator[tuple[_Field, Any]]:
    if isinstance(value, dict):
        for key, entry in value.items():
            yield from _leaves(entry, (*path, str(key)))
    else:
        yield path, value


def _schema(rows: list[Any], declared: Any, check: Callable[[], None] | None) -> tuple[list[str], dict[_Field, str]]:
    # Column order comes from the approved snapshot, not the writer or its
    # flattened rows. A literal dotted key on a later page wins its plain name.
    paths: dict[_Field, str] = {}
    for index, data in enumerate(rows):
        if check is not None and index % 256 == 0:
            check()
        for path, _ in _leaves(data):
            if path not in paths:
                paths[path] = ".".join(path)
    used = set(_BASE)
    reserved = set(paths.values())
    for path in sorted(paths, key=lambda p: (paths[p], len(p), p)):
        name = paths[path]
        if name in used:
            name = "data." + name
            while name in used or name in reserved:
                name = "data." + name
            paths[path] = name
        used.add(name)
    fields = map(str, declared) if isinstance(declared, dict) else ()
    return list(dict.fromkeys((*_BASE, *fields, *paths.values()))), paths


def _physical_lines(stream: TextIO, remaining: int) -> Iterator[str]:
    while True:
        line = stream.readline(remaining + 1)
        if not line:
            return
        remaining -= len(line)
        if remaining < 0:
            raise ValueError("oversized record")
        yield line


def _expect(stream: TextIO, expected: list[str]) -> None:
    # Even missing closing quotes cannot consume the entire file. Allow
    # quotes around every cell, doubled quotes, separators and CRLF.
    limit = 2 * sum(map(len, expected)) + 3 * len(expected) + 2
    reader = csv.reader(_physical_lines(stream, limit), strict=True)
    if next(reader, None) != expected:
        raise ValueError("incorrect record")


def verify_records_csv(path: Path, labels: list[RecordLabel], data_rows: list[Any], declared: Any,
                       check: Callable[[], None] | None = None) -> None:
    """Read one logical row at a time. The header is record one."""
    position = 1
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError("not a regular file")
        headers, names = _schema(data_rows, declared, check)
        # Keep CR/LF within quoted fields. Invalid UTF-8 remains distinct
        # from every approved character even when text I/O reads ahead.
        with path.open("r", encoding="utf-8-sig", errors="surrogateescape", newline="") as stream:
            _expect(stream, headers)
            position += 1
            for label, data in zip(labels, data_rows, strict=True):
                if check is not None and position % 256 == 0:
                    check()
                values = dict(zip(_BASE, (label.record_id, label.source_url, label.record_type, label.created_at), strict=True))
                for field, value in _leaves(data):
                    if isinstance(value, (list, tuple)):
                        value = json.dumps(value, ensure_ascii=False, allow_nan=False)
                    values[names[field]] = value
                _expect(stream, [str(excel_safe(values.get(key))) for key in headers])
                position += 1
            if stream.read(1):
                raise ValueError("extra record")
        if check is not None:
            check()
    except (OSError, ValueError, csv.Error, KeyError, RecursionError, OverflowError):
        raise ValueError(f"records.csv 第 {position} 条（含表头）交付复核失败，未发布本次结果") from None
