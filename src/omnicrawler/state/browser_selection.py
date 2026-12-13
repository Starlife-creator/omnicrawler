"""One storage contract for selection checks at recovery and claim time."""
from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterable

# Storage only: never supplied by a source, inherited by a child, or part of a fingerprint.
BROWSER_SELECTION_KEY = "_browser_selection_v1"
NO_BROWSER_SELECTION = "none"
_UNKNOWN = "无法确认原队列的浏览器选项（select_option）；请在新工作区重新运行。"
_DIFFERENT = "任务或浏览器选项（select_option）与原队列不一致；请恢复原配置，或在新工作区重新运行。"
SELECTION_ISSUES = (_UNKNOWN, _DIFFERENT)


def selection_issue(meta: object, expected: str, *, allow_legacy: bool = True) -> str | None:
    if not isinstance(meta, dict):
        return _UNKNOWN
    if allow_legacy and BROWSER_SELECTION_KEY not in meta and expected == NO_BROWSER_SELECTION:
        return None  # Legacy queue and no explicit selection: preserve the old path.
    saved = meta.get(BROWSER_SELECTION_KEY)
    if saved == expected:
        return None
    if saved == NO_BROWSER_SELECTION or (isinstance(saved, str) and re.fullmatch("[a-f0-9]{64}", saved)):
        return _DIFFERENT
    return _UNKNOWN


def require_selection(rows: Iterable[sqlite3.Row], expected: str, *, allow_legacy: bool = True) -> None:
    for row in rows:
        try:
            meta = json.loads(row["meta_json"])
        except (TypeError, ValueError, RecursionError):
            meta = None
        issue = selection_issue(meta, expected, allow_legacy=allow_legacy)
        if issue:
            raise ValueError(issue)
