"""In-memory logical record positions for reviewing an immutable CSV delivery."""
from __future__ import annotations

import csv
import os
from array import array
from collections.abc import Callable, Iterator
from pathlib import Path
from tempfile import NamedTemporaryFile

from PySide6.QtCore import QObject

from ...core.utils import excel_safe
from ..i18n import _
from .background_worker import BackgroundWorker


def version(path: Path) -> tuple[int, ...]:
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


class CsvGaps:
    """Each offset is stored once per missing column and once in the union."""

    def __init__(self, path: Path, budget: int = 32 * 1024 * 1024):
        self.path = path
        self.original = version(path)
        self.remaining = budget // 8
        self.offsets: dict[int, array[int]] = {}
        self.overflow = False

    def verify(self) -> None:
        if version(self.path) != self.original:
            raise ValueError(_("交付文件已变更，请刷新后重新复核。"))

    def collect(self, width: int, row: list[str], offset: int) -> None:
        # Bound container overhead independently from the packed offset budget.
        if width > 4096:
            self.overflow = True
            return
        missing = False
        for col in range(width):
            if col >= len(row) or not row[col] or row[col].isspace():
                if col not in self.offsets:
                    self.offsets[col] = array("Q")
                self.offsets[col].append(offset)
                self.remaining -= 1
                missing = True
        if missing:
            if -1 not in self.offsets:
                self.offsets[-1] = array("Q")
            self.offsets[-1].append(offset)
            self.remaining -= 1
            if self.remaining < 0:
                self.offsets.clear()
                self.overflow = True

    def rows(self, key: int, start: int, stop: int) -> Iterator[list[str]]:
        self.verify()
        offsets = self.offsets[key]
        with self.path.open(encoding="utf-8", newline="", errors="replace") as f:
            for i in range(start, min(stop, len(offsets))):
                f.seek(offsets[i])
                row = next(csv.reader(f), None)
                if row is None:
                    raise ValueError(_("交付文件已变更，请刷新后重新复核。"))
                yield row
        self.verify()


def export_gaps(
    gaps: CsvGaps, key: int, headers: list[str], columns: list[int], target: Path,
    cancelled: Callable[[], bool],
) -> int:
    """Publish only a complete projection, never overwriting an existing path."""
    count = len(gaps.offsets[key])
    if not columns or target.exists():
        raise ValueError(_("请保留至少一列，并选择尚不存在的新文件名。"))
    output = NamedTemporaryFile(dir=target.parent, mode="w", encoding="utf-8-sig",
                                newline="", delete=False)
    temp = Path(output.name)
    try:
        with output:
            writer = csv.writer(output)

            def write(row: list[str]) -> None:
                values = (row[i] if i < len(row) else "" for i in columns)
                writer.writerow([excel_safe(v, max_length=len(v)) for v in values])

            write(headers)
            for row in gaps.rows(key, 0, count):
                if cancelled():
                    return 0
                write(row)
        gaps.verify()
        if cancelled():
            return 0
        if os.name == "nt":
            os.rename(temp, target)  # Windows rename fails if the target already exists.
        else:
            os.link(temp, target)
        return count
    finally:
        temp.unlink(missing_ok=True)


class GapExportWorker(BackgroundWorker):
    def __init__(self, parent: QObject, gaps: CsvGaps, key: int, headers: list[str],
                 columns: list[int], target: Path) -> None:
        super().__init__(parent)
        self.args = gaps, key, headers, columns, target

    def work(self) -> int:
        return export_gaps(*self.args, self.isInterruptionRequested)
