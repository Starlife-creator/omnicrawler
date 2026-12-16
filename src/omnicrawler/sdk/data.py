"""Read-only dataset, attachment, evidence and quality query API."""

from __future__ import annotations

import csv
import json
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from stat import S_ISREG
from typing import Any

from ..services.verified_delivery import VerifiedDeliveryPreview, read_verified_delivery


@dataclass(frozen=True, slots=True)
class ArtifactInfo:
    """Immutable metadata describing a single downloaded artifact.

    Attributes:
        name: File name without directory components.
        path: Absolute or workspace-relative path to the file.
        size_bytes: File size in bytes.
        kind: Category — ``"attachment"``, ``"evidence"``, or ``"output"``.
    """

    name: str
    path: str
    size_bytes: int
    kind: str


class DatasetReader:
    """Filesystem-independent, shaped result reader.

    Callers never receive DB handles or internal model objects — only
    plain dicts and :class:`ArtifactInfo` tuples.  The reader auto-detects
    output format (JSONL or CSV) and gracefully returns empty results
    when no output files exist.
    """

    def __init__(self, workspace: str | Path) -> None:
        """Initialise the reader for *workspace*.

        Args:
            workspace: Path to the run workspace directory (the folder
                that contains ``output/``, ``artifacts/``, ``raw/`` etc.).
        """
        self.workspace = Path(workspace).expanduser().resolve()

    def verified_preview(
        self, run_id: str, *, fmt: str | None = None, limit: int = 20,
    ) -> VerifiedDeliveryPreview:
        """Read an explicit, completed default delivery with all file receipts checked.

        Unlike records(), never uses a mutable summary to select the run.
        Stability: preview.
        """
        return read_verified_delivery(self.workspace, run_id, fmt=fmt, limit=limit)

    def _record_file(self) -> Path | None:
        formats = ("jsonl", "csv")
        roots = (self.workspace / "output", self.workspace)
        for root in roots:
            summary_path = root / "summary.json"
            try:
                with summary_path.open(encoding="utf-8") as handle:
                    summary = json.load(handle)
            except FileNotFoundError:
                continue
            except (UnicodeError, json.JSONDecodeError) as exc:
                raise ValueError(f"无法读取导出摘要 {summary_path}；不能确定本次记录文件") from exc
            files = summary.get("files") if isinstance(summary, dict) else None
            if not isinstance(files, dict):
                raise ValueError(f"导出摘要 {summary_path} 缺少有效的 files 映射")

            declared: list[Path] = []
            for fmt in formats:
                if fmt not in files:
                    continue
                name = f"records.{fmt}"
                reference = files[fmt]
                # The built-in exporter uses fixed filenames. Its directory can
                # belong to a different machine after the workspace has moved.
                if not isinstance(reference, str) or PureWindowsPath(reference).name != name:
                    raise ValueError(f"导出摘要 {summary_path} 中 {fmt} 的文件名应为 {name}")
                path = root / name
                if path.is_file():
                    return path
                declared.append(path)
            if declared:
                raise FileNotFoundError(f"导出摘要 {summary_path} 列出的记录文件不存在：{declared[0]}")
            return None

        # Legacy workspaces and standalone record files have no export summary.
        for fmt in formats:
            for root in roots:
                path = root / f"records.{fmt}"
                if path.is_file():
                    return path
        return None

    def records(self) -> Iterator[dict[str, Any]]:
        """Stream records from the most recently published export.

        Prefer JSONL to CSV *within that export*, not over a current CSV
        when a previous export's JSONL remains on disk. Without a summary
        the original filename-based discovery order is retained. If neither
        format was exported, yield nothing. An invalid summary or a missing
        declared delivery without a readable alternative is an error.
        """
        path = self._record_file()
        if path is None:
            return
        if path.suffix == ".jsonl":
            with path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    value = json.loads(line)
                    if isinstance(value, dict):
                        yield value
        else:
            with path.open("r", encoding="utf-8-sig", newline="") as handle:
                yield from csv.DictReader(handle)

    def iter_artifacts(self) -> Iterator[ArtifactInfo]:
        """Yield a live inventory sorted by (kind, path), one kind at a time.

        Paths for the current kind are collected for sorting. Files that
        disappear or cease to be regular files before their turn are skipped.
        """
        for directory, kind in (("artifacts", "attachment"), ("raw", "evidence"), ("output", "output")):
            root = self.workspace / directory
            paths = (path for path in root.rglob("*") if path.is_file())
            for path in sorted(paths, key=str):
                try:
                    info = path.stat()
                except (FileNotFoundError, NotADirectoryError):
                    continue
                if S_ISREG(info.st_mode):
                    yield ArtifactInfo(path.name, str(path), info.st_size, kind)

    def artifacts(self) -> tuple[ArtifactInfo, ...]:
        """Return all downloaded artifacts, sorted by (kind, path).

        Scans ``artifacts/``, ``raw/``, and ``output/`` directories.
        Returns an empty tuple if none exist.
        """
        return tuple(self.iter_artifacts())

    def quality_report(self) -> dict[str, Any]:
        """Return the quality assessment report, or ``{"available": False}``.

        Reads ``output/quality_report.json`` if present; otherwise returns
        a dict indicating the report is unavailable.
        """
        path = self.workspace / "output" / "quality_report.json"
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"available": False}
        return {"available": True, "report": value}
