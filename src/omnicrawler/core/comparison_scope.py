"""Stable task scope for comparing verified records across runs."""
from __future__ import annotations

import hashlib
import json
from typing import Any

from .browser_capture import api_capture_origins


def _comparison_scope(config: Any) -> str:
    scope = {key: config.section(key) for key in (
        "source", "extract", "selection", "browser", "http", "session", "updates", "quality",
    )}
    if scope["http"].get("render_missing_fields"):
        # Older versions could ignore the new setting and save incomplete rows.
        scope["field_evidence"] = "inline-v1"
    # Ordinary HTTP tasks may also upgrade to a browser. An older unrestricted
    # capture cannot prove that data absent under the new policy was deleted.
    origins = api_capture_origins(scope["browser"].get("api_capture_origins", []))
    scope["browser"] = {
        **scope["browser"],
        "api_capture_origins": {"contract": "document-origin-v1", "additional": sorted(origins)},
    }
    scope["updates"] = {key: value for key, value in scope["updates"].items() if key != "notifications"}
    if scope["updates"].get("coverage") == "snapshot":
        # Keep the historical scope for the default full-snapshot contract.
        scope["updates"].pop("coverage")
    scope["crawl_scope"] = {
        key: config.section("crawl").get(key) for key in (
            "allow_patterns", "deny_patterns", "same_host", "max_depth",
        )
    }
    # Domain membership (not its order or casing) changes what a missing record proves.
    # Include even the unrestricted default: pre-upgrade receipts did not record this policy.
    scope["crawl_scope"]["allow_domains"] = sorted({
        str(domain).lower() for domain in config.section("crawl").get("allow_domains", [])
    })
    return hashlib.sha256(json.dumps(scope, sort_keys=True, default=str).encode("utf-8")).hexdigest()
