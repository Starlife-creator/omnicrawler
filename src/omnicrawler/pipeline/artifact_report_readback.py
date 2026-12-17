"""Compare only the built-in, already sanitized attachment report before publication."""
from __future__ import annotations

import json
import stat
from collections.abc import Callable
from concurrent.futures import CancelledError
from pathlib import Path
from typing import Any

from .delivery_cutoff import DeliveryStoppedError
from .record_readback import ReadbackSurface


def verify_artifact_report(path: Path, expected: dict[str, Any], check: Callable[[], None] | None) -> None:
    """Read bounded fragments against the summary, not the writer's buffer or source files."""
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError("not a regular report")
        # This is our own deterministic report, not an external JSON import.
        # Text mode translates platform newlines; preserve key order, actual
        # booleans and all list entries, without loading a second whole report.
        encoder = json.JSONEncoder(ensure_ascii=False, indent=2, allow_nan=False)
        with path.open("r", encoding="utf-8") as stream:
            for index, expected_part in enumerate(encoder.iterencode(expected)):
                if check is not None and index % 1024 == 0:
                    check()
                if stream.read(len(expected_part)) != expected_part:
                    raise ValueError("incorrect report")
            if stream.read(1):
                raise ValueError("trailing data")
        if check is not None:
            check()
    except (DeliveryStoppedError, CancelledError):
        raise
    except Exception:
        # Never put attachment paths, source URLs, hashes or reader errors in this diagnostic.
        raise ReadbackSurface.ARTIFACT_REPORT.rejection("artifact_integrity.json 附件核验报告与交付摘要复核失败，未发布本次结果") from None
