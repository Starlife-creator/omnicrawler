"""Independent projections of the sanitized snapshot for built-in delivery checks."""
from __future__ import annotations

import json
import math
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from enum import Enum
from pathlib import Path
from typing import Any, NamedTuple


class ReadbackSurface(Enum):
    """Host-owned failure labels. No exception text, paths or plugin fields are parsed."""

    JSONL = "jsonl"
    CSV = "csv"
    XLSX = "xlsx"
    PARQUET = "parquet"
    ARTIFACT_REPORT = "artifact_report"

    def rejection(self, message: str) -> ValueError:
        # The CLI reports the exact exception type. Keep the existing ValueError.
        error = ValueError(message)
        if _current.get() is not None:
            _current.set((error, self))
        return error

    @staticmethod
    def identify(error: Exception) -> ReadbackSurface | None:
        failure = _current.get()
        return failure[1] if failure is not None and failure[0] is error else None


# Only the *same* exception from the current export can annotate its receipt.
# Outside the scope, e.g. direct file exports, no exception is retained.
_current: ContextVar[tuple[ValueError | None, ReadbackSurface | None] | None] = ContextVar(
    "record_readback_rejection", default=None,
)


@contextmanager
def observe_readbacks() -> Iterator[None]:
    token = _current.set((None, None))
    try:
        yield
    finally:
        _current.reset(token)


class RecordLabel(NamedTuple):
    record_id: str
    run_id: str
    source_url: str
    record_type: str
    created_at: str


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


def expected_table_rows(labels: list[RecordLabel], data_rows: list[Any], declared: Any,
                        check: Callable[[], None] | None) -> Iterator[list[Any]]:
    """Build the common CSV/XLSX header and raw rows independently of the writer."""
    headers, names = _schema(data_rows, declared, check)
    yield headers
    for position, (label, data) in enumerate(zip(labels, data_rows, strict=True), 2):
        if check is not None and position % 256 == 0:
            check()
        values: dict[str, Any] = dict(zip(_BASE, (label.record_id, label.source_url, label.record_type, label.created_at), strict=True))
        for field, value in _leaves(data):
            if isinstance(value, (list, tuple)):
                value = json.dumps(value, ensure_ascii=False, allow_nan=False)
            values[names[field]] = value
        yield [values.get(key) for key in headers]


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate field")
    return obj


def _same(expected: Any, actual: Any) -> bool:
    # Plain container equality silently accepts true == 1 == 1.0, even inside arrays.
    if expected is actual:
        return True
    kind = type(expected)
    if kind is not type(actual):
        return False
    if kind is dict:
        if len(expected) != len(actual):
            return False
        for key, value in expected.items():
            if not _same(value, actual[key]):
                return False
        return True
    if kind is list:
        if len(expected) != len(actual):
            return False
        for i, value in enumerate(expected):
            if not _same(value, actual[i]):
                return False
        return True
    if kind is float and not expected:
        return not actual and math.copysign(1, expected) == math.copysign(1, actual)
    return bool(expected == actual)


def _matches(row: Any, label: RecordLabel, fingerprint: str, data: Any, evidence: Any) -> bool:
    return (
        isinstance(row, dict) and len(row) == 8
        and row["record_id"] == label.record_id
        and row["run_id"] == label.run_id
        and row["source_url"] == label.source_url
        and row["record_type"] == label.record_type
        and row["created_at"] == label.created_at
        and row["request_fingerprint"] == fingerprint
        and _same(data, row["data"]) and _same(evidence, row["evidence"])
    )


def verify_records_jsonl(path: Path, labels: list[RecordLabel], fingerprints: list[str],
                         data_rows: list[Any], evidence_rows: list[Any], longest: int,
                         check: Callable[[], None] | None = None) -> None:
    """Read one bounded UTF-8 line at a time; never reopen a changing database."""
    decoder = json.JSONDecoder(object_pairs_hook=_unique)
    line = 1
    if check is not None:
        check()
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError("not a regular file")
        with path.open("rb") as stream:
            rows = zip(labels, fingerprints, data_rows, evidence_rows, strict=True)
            for label, fingerprint, data, evidence in rows:
                if check is not None and line % 256 == 0:
                    check()
                # Even a missing line break cannot make us read the entire file.
                # Four bytes per Unicode character, plus room for CRLF.
                raw = stream.readline(4 * longest + 2)
                if not raw.endswith(b"\n"):
                    raise ValueError("missing record or line break")
                if not _matches(decoder.decode(raw.decode("utf-8")), label, fingerprint, data, evidence):
                    raise ValueError("missing or incorrect record")
                line += 1
            if stream.read(1):
                raise ValueError("extra record")
    except (OSError, ValueError, KeyError, RecursionError, OverflowError):
        raise ReadbackSurface.JSONL.rejection(f"records.jsonl 第 {line} 行交付复核失败，未发布本次结果") from None
    if check is not None:
        check()
