"""Read the host's staged JSONL independently against the sanitized delivery snapshot."""
from __future__ import annotations

import json
import math
import stat
from pathlib import Path
from typing import Any, NamedTuple


class RecordLabel(NamedTuple):
    record_id: str
    run_id: str
    source_url: str
    record_type: str
    created_at: str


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
                         data_rows: list[Any], evidence_rows: list[Any], longest: int) -> None:
    """Read one bounded UTF-8 line at a time; never reopen a changing database."""
    decoder = json.JSONDecoder(object_pairs_hook=_unique)
    line = 1
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError("not a regular file")
        with path.open("rb") as stream:
            rows = zip(labels, fingerprints, data_rows, evidence_rows, strict=True)
            for label, fingerprint, data, evidence in rows:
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
        raise ValueError(f"records.jsonl 第 {line} 行交付复核失败，未发布本次结果") from None
