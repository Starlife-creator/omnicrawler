"""Once-per-file CSV logical record index with seekable byte offsets."""
from __future__ import annotations

import csv
from collections.abc import Callable, Iterator
from pathlib import Path


def index_csv_pages(
    path: Path,
    *,
    rows_per_page: int,
    max_rows: int | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> tuple[list[str], int, list[int]]:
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
        headers = [str(cell).strip() for cell in next(reader, [])]
        offsets: list[int] = []
        count = 0
        start = position
        while max_rows is None or count < max_rows:
            if cancelled is not None and cancelled():
                break
            offset = position
            if next(reader, None) is None:
                break
            if count % rows_per_page == 0:
                offsets.append(offset)
            count += 1
        return headers, count, offsets or [start]
