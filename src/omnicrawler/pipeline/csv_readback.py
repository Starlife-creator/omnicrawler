"""Independent logical readback of the built-in records.csv, not the side tables."""
from __future__ import annotations

import csv
import stat
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, TextIO

from ..core.utils import excel_safe
from .record_readback import ReadbackSurface, RecordLabel, expected_table_rows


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
        rows = expected_table_rows(labels, data_rows, declared, check)
        # Keep CR/LF within quoted fields. Invalid UTF-8 remains distinct
        # from every approved character even when text I/O reads ahead.
        with path.open("r", encoding="utf-8-sig", errors="surrogateescape", newline="") as stream:
            _expect(stream, next(rows))
            position += 1
            for values in rows:
                _expect(stream, [str(excel_safe(value)) for value in values])
                position += 1
            if stream.read(1):
                raise ValueError("extra record")
        if check is not None:
            check()
    except (OSError, ValueError, csv.Error, KeyError, RecursionError, OverflowError):
        raise ReadbackSurface.CSV.rejection(f"records.csv 第 {position} 条（含表头）交付复核失败，未发布本次结果") from None
