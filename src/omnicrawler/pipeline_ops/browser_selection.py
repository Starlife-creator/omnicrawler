"""Bind explicit select_option intent to each rendered frontier row, not to a run."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from typing import Any

from ..core.config import AppConfig
from ..fetching.browser_engines import BrowserAction
from ..fetching.browser_launch import resolve_browser_runtime
from ..state import StateStore
from ..state.browser_selection import NO_BROWSER_SELECTION, require_selection


def selection_binding(config: AppConfig) -> str:
    """Use the driver's value/boolean conversions and the run's namespaced task key.

    This is declared intent, not proof of which option a remote page displayed.
    Never store raw controls, option values or task identifiers in the request.
    """
    selected: list[Any] = []
    actions = config.section("browser").get("actions")
    if isinstance(actions, list):
        for index, raw in enumerate(actions):
            if not isinstance(raw, dict) or raw.get("action") != "select_option":
                continue
            try:
                step = BrowserAction.from_dict(raw)
            except (TypeError, ValueError, OverflowError):
                # Leave malformed controls to their normal per-request failure path.
                selected.append((index, {"invalid": raw}))
            else:
                selected.append((index, step.value or "", step.selector, step.selectors or [],
                                 step.role, step.role_name, step.optional, step.if_present, step.timeout_ms))
    if not selected:
        return NO_BROWSER_SELECTION
    task_id = str(config.section("project").get("task_id", ""))
    owner = "id:" + task_id if task_id else "legacy:" + config.project_name
    # The drivers do not resolve roles/fallback selectors identically. Resolve the
    # configured provider with the same pure parser as the fetcher (no browser I/O).
    try:
        driver = resolve_browser_runtime(config).driver_kind
    except (TypeError, ValueError, OverflowError):
        driver = "invalid"  # As above, preserve the ordinary fetch-time error.
    fallback = driver == "selenium" and config.section("browser").get("selenium_fallback_engine") == "playwright"
    data = json.dumps([str(config.path), owner, driver, fallback, selected], separators=(",", ":"), default=str)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def require_resume_selection(
    state: StateStore, expected: str, *, retry_failed: bool = False,
    reset_all: bool = False, reset_api_pagination: bool = False,
) -> None:
    """Check all potential claims before resetting controls or superseding an old run."""
    statuses = ["pending", "in_progress"]
    if retry_failed or reset_all:
        statuses.append("failed")
    if reset_all:
        statuses.extend(("done", "blocked"))
    with state._lock:
        for status in statuses:
            require_selection(state.conn.execute(
                "SELECT meta_json FROM frontier WHERE status=? AND render<>0 "
                "AND (NOT ? OR json_extract(meta_json,'$._redirect_alias_of') IS NULL) "
                "AND (NOT ? OR json_extract(meta_json,'$._api_pagination_generated') IS NOT 1)",
                (status, reset_all, reset_api_pagination),
            ), expected)


def require_retry_selection(
    state: StateStore, expected: str, limit: int | None, fingerprints: Sequence[str] | None,
) -> None:
    """Mirror retry eligibility, including ordinary failures counting against the limit."""
    if fingerprints is not None:
        if not 1 <= len(fingerprints) <= 1000:
            return  # retry_failed_selected owns input validation; no work can be queued.
        rows = state.conn.execute(
            "SELECT meta_json FROM frontier WHERE status='failed' AND render<>0 "
            "AND fingerprint IN (SELECT value FROM json_each(?)) "
            "AND COALESCE(json_extract(meta_json,'$._auth_failure.code'), '') != 'session_expired'",
            (json.dumps(fingerprints),),
        )
    elif limit is not None:
        rows = state.conn.execute(
            "SELECT meta_json FROM (SELECT render,meta_json FROM frontier WHERE status='failed' "
            "ORDER BY updated_at,id LIMIT ?) WHERE render<>0", (max(0, min(limit, 2**63 - 1)),),
        )
    else:
        rows = state.conn.execute("SELECT meta_json FROM frontier WHERE status='failed' AND render<>0")
    require_selection(rows, expected)
