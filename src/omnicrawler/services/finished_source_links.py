"""Bounded historical links for local JSON previews. Never open an input or an archive."""
from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any

from ..core.config import DEFAULTS, AppConfig
from ..core.models import CrawlRequest
from ..core.utils import json_text
from ..quality.semantic_changes import _INFERRED_FIELDS, _inferred_field, stored_record_identity
from ..sources.local_files import MAX_LOCAL_BYTES
from .delivery_views import load_unique_json

_MAX_FILES = 8
_MAX_BYTES = 1_048_576


def _declared_uris(config: AppConfig) -> set[str]:
    # Only plain names beside the saved task. No expanduser, resolve, stat or URI rebinding.
    source = config.section("source")
    names = source.get("local_files")
    root = source.get("local_root")
    if (not isinstance(names, list) or not 1 <= len(names) <= _MAX_FILES
            or root not in (None, ".", str(config.path.parent))):
        raise ValueError
    urls = set()
    for name in names:
        if (not isinstance(name, str) or Path(name).name != name or not name.lower().endswith(".json")
                or "\\" in name or ":" in name or name.startswith("~")):
            raise ValueError
        urls.add((config.path.parent / name).as_uri())
    seeds = source.get("seeds") or list(urls)
    if len(urls) != len(names) or not isinstance(seeds, list) or len(seeds) != len(urls) or set(seeds) != urls:
        raise ValueError
    return urls


def _checkpoint(db: sqlite3.Connection, run: str, stage: str, key: str) -> dict[str, Any]:
    row = db.execute(
        "SELECT payload_json FROM stage_checkpoints WHERE run_id=? AND stage=? AND idempotency_key=? "
        "AND status='succeeded' AND length(CAST(payload_json AS BLOB))<=?", (run, stage, key, _MAX_BYTES),
    ).fetchone()
    data = load_unique_json(row[0]) if row else None
    if not isinstance(data, dict):
        raise ValueError
    return data


def _finished_totals(db: sqlite3.Connection, run: str, records: int, sources: int) -> bool:
    # The caller already matched the setup digest. Also require an unambiguous JSON receipt.
    _checkpoint(db, run, "setup", "setup")
    row = db.execute(
        "SELECT summary_json FROM runs WHERE run_id=? AND finished_at IS NOT NULL "
        "AND length(CAST(summary_json AS BLOB))<=?", (run, _MAX_BYTES),
    ).fetchone()
    receipt = load_unique_json(row[0]) if row else None
    return (isinstance(receipt, dict) and receipt.get("run_id") == run and receipt.get("status") == "succeeded"
            and type(receipt.get("records")) is int and receipt["records"] == records
            and type(receipt.get("responses")) is int and receipt["responses"] == sources)


def _observations(db: sqlite3.Connection, run: str, url: str, key: str) -> list[Any]:
    fetched = _checkpoint(db, run, "fetch", key)
    observed = _checkpoint(db, run, "record_observation", key)
    digest, rows = observed.get("content_sha256"), observed.get("records")
    if (fetched.get("url") != url or type(fetched.get("status")) is not int or fetched["status"] != 200
            or observed.get("final_url") != url or not isinstance(rows, list) or not 1 <= len(rows) <= 10_000
            or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)):
        raise ValueError
    # The run-wide count also has to agree; a second, mismatched response is not harmless.
    if not db.execute(
        "SELECT 1 FROM responses WHERE run_id=? AND request_fingerprint=? AND url=? AND final_url=? "
        "AND status_code=200 AND content_type='application/json' AND content_sha256=? "
        "AND typeof(size_bytes)='integer' AND size_bytes BETWEEN 1 AND ? LIMIT 1",
        (run, key, url, url, digest, MAX_LOCAL_BYTES),
    ).fetchone():
        raise ValueError
    return rows


def _scalar_identity(data: dict[str, Any], keys: tuple[str, ...]) -> str:
    if keys:
        values = [data.get(key) for key in keys]
    else:
        inferred = _inferred_field(data)
        if inferred is None:
            raise ValueError
        values = [inferred[1]]
    if any(type(value) not in (str, int, float, bool) or not str(value).strip() for value in values):
        raise ValueError
    return stored_record_identity(data, identity_fields=keys)


def _linked_rows(db: sqlite3.Connection, run: str, url: str, keys: tuple[str, ...], identities: set[str]) -> None:
    fp = CrawlRequest(url).fingerprint
    expected = set()
    for item in _observations(db, run, url, fp):
        if (not isinstance(item, dict) or item.get("source_url") != url or item.get("record_type") != "json_item"
                or not isinstance(item.get("data"), dict)):
            raise ValueError
        identity = _scalar_identity(item["data"], keys)
        if identity in identities:
            raise ValueError
        identities.add(identity)
        expected.add(json_text(item["data"]))
    # Compare the whole observed row, distinguishing false/0, missing/null and duplicate members.
    for (raw,) in db.execute(
        "SELECT data_json FROM records WHERE run_id=? AND request_fingerprint=? AND source_url=? "
        "AND record_type='json_item' AND length(CAST(data_json AS BLOB))<=?",
        (run, fp, url, _MAX_BYTES),
    ):
        expected.remove(json_text(load_unique_json(raw)))
    if expected:
        raise ValueError


def local_request_links_match(
    db: sqlite3.Connection, run: str, config: AppConfig, proposal: AppConfig,
    changed: list[str], seen: int, truncated: bool,
) -> bool:
    """Match only direct, same-snapshot receipts. Missing evidence always widens review."""
    if truncated or not seen or not db.in_transaction:
        return False
    try:
        extract = config.section("extract")
        keys = tuple(config.section("updates").get("identity_fields", []))
        # Limit the suggestion to ordinary native JSON extraction. Unknown options, joins and
        # extra uniqueness or deduplication rules may add edges absent from the page receipts.
        if (extract.keys() - DEFAULTS["extract"].keys() - {"item_path"} or extract.get("json_columnar")
                or set(changed).intersection(keys or _INFERRED_FIELDS)):
            return False
        urls = _declared_uris(config)
        if urls != _declared_uris(proposal):
            return False
        responses = db.execute("SELECT 1 FROM responses WHERE run_id=? LIMIT ?", (run, _MAX_FILES + 1)).fetchall()
        observations = db.execute(
            "SELECT 1 FROM stage_checkpoints WHERE run_id=? AND stage='record_observation' LIMIT ?",
            (run, _MAX_FILES + 1),
        ).fetchall()
        if (not len(urls) == len(responses) == len(observations)
                or not _finished_totals(db, run, seen, len(urls))):
            return False
        identities: set[str] = set()
        for url in urls:
            _linked_rows(db, run, url, keys, identities)
        return len(identities) == seen
    except (KeyError, TypeError, ValueError, RecursionError, sqlite3.DatabaseError):
        return False
