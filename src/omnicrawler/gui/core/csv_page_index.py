"""Once-per-file CSV logical record index with seekable byte offsets."""
from __future__ import annotations

import csv
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .csv_review import CsvGaps


def index_csv_pages(
    path: Path,
    *,
    rows_per_page: int,
    max_rows: int | None = None,
    gaps: CsvGaps | None = None,
    cancelled: Callable[[], bool] | None = None,
    on_first_page: Callable[[list[str], list[list[str]]], None] | None = None,
) -> tuple[list[str], int, list[int]]:
    """Index logical records once, optionally publishing one display page mid-scan.

    The callback owns its row list. It runs before reading the second page, or
    at EOF for a short file; neither the preview nor a cancelled scan is a total.
    """
    if rows_per_page < 1:
        raise ValueError("rows_per_page must be positive")
    # Use the universal-newline iterator without translating CR/LF/CRLF. A
    # one-byte codec keeps positions exact even when UTF-8 needs replacement;
    # TextIOWrapper.tell() would give decoder cookies, not seekable byte offsets.
    with path.open("r", encoding="latin-1", newline="") as stream:
        position = 0

        def lines() -> Iterator[str]:
            nonlocal position
            for line in stream:
                first = position == 0
                position += len(line)
                if line.isascii():
                    yield line
                else:
                    yield line.encode("latin-1").decode("utf-8-sig" if first else "utf-8", errors="replace")

        reader = csv.reader(lines())
        headers = next(reader, [])
        offsets: list[int] = []
        count = 0
        start = position
        first_page: list[list[str]] = []
        while max_rows is None or count < max_rows:
            if cancelled is not None and cancelled():
                return headers, count, offsets or [start]
            offset = position
            row = next(reader, None)
            if row is None:
                break
            if count % rows_per_page == 0:
                offsets.append(offset)
            if gaps is not None and not gaps.overflow:
                gaps.collect(len(headers), row, offset)
            count += 1
            if on_first_page is not None:
                first_page.append(row)
                if count == rows_per_page:
                    on_first_page(headers, first_page)
                    on_first_page = None
                    first_page = []  # do not clear the list already handed to the GUI
        if on_first_page is not None:
            on_first_page(headers, first_page)
        return headers, count, offsets or [start]
