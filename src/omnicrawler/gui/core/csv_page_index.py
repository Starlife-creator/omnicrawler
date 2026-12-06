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
    with path.open("rb") as stream:
        first_line = stream.readline()
        if not first_line:
            return [], 0, [0]

        def lines() -> Iterator[str]:
            yield first_line.decode("utf-8-sig", errors="replace")
            for line in iter(stream.readline, b""):
                yield line.decode("utf-8", errors="replace")

        reader = csv.reader(lines())
        headers = [str(cell).strip() for cell in next(reader, [])]
        offsets: list[int] = []
        count = 0
        start = stream.tell()
        while max_rows is None or count < max_rows:
            if cancelled is not None and cancelled():
                break
            offset = stream.tell()
            if next(reader, None) is None:
                break
            if count % rows_per_page == 0:
                offsets.append(offset)
            count += 1
        return headers, count, offsets or [start]
