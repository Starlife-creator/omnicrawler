"""Collect one explicitly approved price after the primary observation expires."""
from __future__ import annotations

import os
import secrets
from datetime import datetime
from pathlib import Path
from typing import Any

from ..core.config import AppConfig, load_config
from ..core.file_lock import file_lock
from . import catalog_facts as facts
from .application_service import ApplicationService
from .catalog_facts import _KEYS, _digest, _require, _sha
from .coverage_inputs import _read
from .revision_export import _write


class _QuoteRun(ApplicationService):
    """Use the approved configuration snapshot even if the file is replaced during execution."""

    def __init__(self, config: AppConfig) -> None:
        super().__init__(config.path)
        self._approved = config

    def _ensure_config(self) -> AppConfig:
        return self._approved


def _multi_records(plan: dict[str, Any], values: list[dict[str, str]]) -> dict[tuple[str, ...], tuple[dict[str, Any], dict[str, str]]]:
    identity = plan["identity_fields"]
    _require(len(values) == len(plan["pairs"]))
    records = {facts._key_tuple(row, identity): (pair, row)
               for pair, row in zip(plan["pairs"], values, strict=True)}
    _require(len(records) == len(plan["pairs"]))
    return records


def _multi_expired(plan: dict[str, Any], values: list[dict[str, str]]) -> dict[tuple[str, ...], tuple[dict[str, Any], dict[str, str]]]:
    return {key: record for key, record in _multi_records(plan, values).items()
            if "price" not in facts._active_at(plan, record[0]["source"]["observed_at"])}


def _multi_preview(plan: dict[str, Any], values: list[dict[str, str]], gid: str, quote: Path, ttl: int,
                   public_https: bool) -> tuple[dict[str, Any], AppConfig]:
    _require(not public_https)
    _require("price" in plan["ttl_seconds"])
    data, raw = facts._task(quote)
    identity = plan["identity_fields"]
    _require(facts._identity(data) == identity
             and set(data["extract"]["fields"]) == set(identity) | {"price"})
    task = data["project"]["task_id"]
    _require(task not in {plan["source"]["task"], plan["target"]["task"]})
    expired = _multi_expired(plan, values)
    item = quote.parent / "catalog.json"
    body = _read(str(item), 8 * 1024 * 1024).encode()
    rows = facts._catalog_rows(body, data)
    lookup = {facts._key_tuple(row, identity): row for row in rows}
    _require(len(lookup) == len(rows) and set(lookup) == set(expired))
    meta = item.stat()
    _require(meta.st_nlink == 1 and datetime.fromisoformat(plan["observed_at"]).timestamp()
             < meta.st_mtime <= facts._now().timestamp())
    work = quote.parent / "work"
    _require(not os.path.lexists(work))
    config = load_config(quote, yaml_text=raw)
    _require(config.path == quote and config.workspace == work)
    evidence = {"format": "public-catalog-multi-refresh-v1", "source_sha256": _sha(body),
                "mtime_ns": meta.st_mtime_ns, "quote_rows_sha256": facts._digest([lookup[key] for key in sorted(lookup)]),
                "expired_scope_sha256": facts._digest([key for key in sorted(lookup)])}
    return {**evidence, "grant_id": gid, "primary_sha256": facts._digest(plan),
            "target_run": plan["target"]["run"], "quote_task": task,
            "path_sha256": facts._digest(str(quote)), "config_sha256": _sha(raw.encode()),
            "price_ttl": ttl}, config


def _refresh_multi(source: Path, target: Path, plan: dict[str, Any], values: list[dict[str, str]],
                   gid: str, quote: Path, ttl: int, *, confirm: str | None, public_https: bool) -> dict[str, Any]:
    expired = _multi_expired(plan, values)
    if not expired:
        return {"status": "current"}
    _require(all(not quote.is_relative_to(p.parent) and not p.is_relative_to(quote.parent)
                 for p in (source, target)))
    preview, config = _multi_preview(plan, values, gid, quote, ttl, public_https)
    digest = facts._digest(preview)
    if confirm is None:
        return {**preview, "status": "preview", "confirm_sha256": digest}
    _require(confirm == digest)
    with file_lock(facts._lock_path(source, gid)):
        checked, current_values = facts._checked(source, target, gid)
        assert isinstance(current_values, list)
        _require(checked == plan and set(_multi_expired(plan, current_values)) == set(expired))
        _require(_multi_preview(plan, current_values, gid, quote, ttl, public_https)[0] == preview)
        config.workspace.mkdir()
    run = _QuoteRun(config).run()
    _require(run["status"] == "succeeded")
    with file_lock(facts._lock_path(source, gid)):
        checked, current_values = facts._checked(source, target, gid)
        assert isinstance(current_values, list)
        _require(checked == plan and set(_multi_expired(plan, current_values)) == set(expired))
        quote_rows = facts._verified_records(quote)
        identity = plan["identity_fields"]
        quote_by_key = {facts._key_tuple(row, identity): (binding, row) for binding, row in quote_rows}
        _require(len(quote_by_key) == len(quote_rows) and set(quote_by_key) == set(expired))
        primary = _multi_records(plan, current_values)
        quote_prices: dict[tuple[str, ...], str] = {}
        quote_seen: dict[tuple[str, ...], str] = {}
        quote_bindings: list[dict[str, Any]] = []
        for key in sorted(quote_by_key):
            binding, row = quote_by_key[key]
            pair, _ = primary[key]
            _require(binding["run"] == run["run_id"] and binding["config_sha256"] == preview["config_sha256"]
                     and binding["path_sha256"] == preview["path_sha256"]
                     and binding["source_sha256"] == preview["source_sha256"])
            _require(datetime.fromisoformat(binding["observed_at"])
                     > datetime.fromisoformat(pair["source"]["observed_at"]))
            quote_prices[key] = row["price"]
            quote_seen[key] = binding["observed_at"]
            quote_bindings.append(binding)
        _require((quote.parent / "catalog.json").stat().st_mtime_ns == preview["mtime_ns"])
        before = {pair["scope_sha256"]: facts._active_at(plan, pair["source"]["observed_at"])
                  for pair in plan["pairs"]}
        quote_scopes = {pair["scope_sha256"]: key for key, (pair, _) in primary.items()}
        receipt = {"format": preview["format"], "refresh_sha256": digest, "approval": preview,
                   "source": plan["source"], "target": plan["target"],
                   "scope_root_sha256": plan["scope_root_sha256"],
                   "quote_records": quote_bindings,
                   "primary_fields_by_record": dict(before),
                   "quote_fields_by_record": {pair["scope_sha256"]: ["price"]
                                               for pair in plan["pairs"]
                                               if quote_scopes[pair["scope_sha256"]] in quote_prices}}
        name = f"fact-reference-{secrets.token_hex(16)}.json"
        _require(facts._permission(source, gid) == plan)
        _write(receipt, target.parent / "work" / name)
        _require(facts._permission(source, gid) == plan)
        _require(all(facts._active_at(plan, pair["source"]["observed_at"]) == before[pair["scope_sha256"]]
                     for pair in plan["pairs"]))
        records = []
        for pair, row in zip(plan["pairs"], current_values, strict=True):
            key = facts._key_tuple(row, identity)
            scope = pair["scope_sha256"]
            values_now = {field: row[field] for field in before[scope]}
            observed_by_field = {field: pair["source"]["observed_at"] for field in before[scope]}
            if key in quote_prices:
                _require("price" not in values_now)
                values_now["price"] = quote_prices[key]
                observed_by_field["price"] = quote_seen[key]
            records.append({"scope_sha256": scope, "values": values_now,
                            "needs_collection": sorted(set(plan["ttl_seconds"]) - values_now.keys()),
                            "observed_at_by_field": observed_by_field})
        return {"status": "referenced", "receipt": name, "record_count": len(records),
                "values_by_record": records,
                "needs_collection": sorted({key for record in records for key in record["needs_collection"]})}


def _preview(plan: dict[str, Any], gid: str, quote: Path, ttl: int, public_https: bool) -> tuple[dict[str, Any], AppConfig]:
    data, raw = facts._task(quote, public_https=public_https)
    task = data["project"]["task_id"]
    _require(task not in {plan["source"]["task"], plan["target"]["task"]})
    if public_https:
        evidence = {"format": "public-catalog-https-v1", "url": data["source"]["seeds"][0], "maximum_requests": 2}
    else:
        item = quote.parent / "catalog.json"
        body = _read(str(item), 65536).encode()
        row = facts._catalog_row(body, data)
        _require(set(row) == {*_KEYS, "price"} and _digest({k: row[k] for k in _KEYS}) == plan["scope_sha256"])
        meta = item.stat()
        _require(meta.st_nlink == 1 and datetime.fromisoformat(plan["observed_at"]).timestamp()
                 < meta.st_mtime <= facts._now().timestamp())
        evidence = {"format": "public-catalog-refresh-v1", "source_sha256": _sha(body), "mtime_ns": meta.st_mtime_ns}
    work = quote.parent / "work"
    _require(not os.path.lexists(work))
    config = load_config(quote, yaml_text=raw)
    _require(config.path == quote and config.workspace == work)
    return {**evidence, "grant_id": gid, "primary_sha256": _digest(plan),
            "target_run": plan["target"]["run"], "quote_task": task, "path_sha256": _digest(str(quote)),
            "config_sha256": _sha(raw.encode()), "price_ttl": ttl}, config


def refresh(source: Path, target: Path, gid: str, quote: Path, ttl: int, *,
            confirm: str | None = None, public_https: bool = False) -> dict[str, Any]:
    """Use a new workspace exactly once. No permanent grant is issued for the new observation."""
    source, target, quote = source.absolute(), target.absolute(), quote.absolute()
    try:
        _require(type(ttl) is int and 0 < ttl <= facts._LIMITS["price"])
        plan, values = facts._checked(source, target, gid)
        if facts._is_multi(plan):
            assert isinstance(values, list)
            return _refresh_multi(source, target, plan, values, gid, quote, ttl,
                                  confirm=confirm, public_https=public_https)
        assert isinstance(values, dict)
        _require("price" in plan["ttl_seconds"])
        if "price" in facts._active(plan):
            return {"status": "current"}
        _require(all(not quote.is_relative_to(p.parent) and not p.is_relative_to(quote.parent)
                     for p in (source, target)))
        preview, config = _preview(plan, gid, quote, ttl, public_https)
        digest = _digest(preview)
        if confirm is None:
            return {**preview, "status": "preview", "confirm_sha256": digest}
        _require(confirm == digest)
        with file_lock(facts._lock_path(source, gid)):
            _require(facts._checked(source, target, gid)[0] == plan and "price" not in facts._active(plan))
            _require(_preview(plan, gid, quote, ttl, public_https)[0] == preview)
            config.workspace.mkdir()
        run = _QuoteRun(config).run()
        _require(run["status"] == "succeeded")
        with file_lock(facts._lock_path(source, gid)):
            checked, values = facts._checked(source, target, gid)
            assert isinstance(values, dict)
            _require(checked == plan)
            extra, price = facts._plan(quote, target, {"price": ttl}, public_https=public_https)
            assert isinstance(price, dict)
            observed = extra["source"]
            _require(observed["run"] == run["run_id"] and observed["config_sha256"] == preview["config_sha256"]
                     and extra["target"] == plan["target"])
            if not public_https:
                _require(observed["source_sha256"] == preview["source_sha256"])
                _require((quote.parent / "catalog.json").stat().st_mtime_ns == preview["mtime_ns"])
            _require(datetime.fromisoformat(extra["observed_at"]) > datetime.fromisoformat(plan["observed_at"]))
            fresh = facts._active(plan)
            _require("price" not in fresh and facts._active(extra) == ["price"])
            receipt = {"format": preview["format"], "refresh_sha256": digest, "approval": preview,
                       "source": plan["source"], "target": plan["target"], "quote": observed,
                       "scope_sha256": plan["scope_sha256"], "primary_fields": fresh, "quote_fields": ["price"],
                       "referenced_at": facts._now().isoformat()}
            name = f"fact-reference-{secrets.token_hex(16)}.json"
            _require(facts._permission(source, gid) == plan)
            _write(receipt, target.parent / "work" / name)
            _require(facts._active(plan) == fresh and facts._active(extra) == ["price"])
            return {"status": "referenced", "receipt": name, "values": {**{k: values[k] for k in fresh}, **price},
                    "observed_at_by_field": {**dict.fromkeys(fresh, plan["observed_at"]), "price": extra["observed_at"]},
                    "needs_collection": sorted(values.keys() - set(fresh) - {"price"})}
    except facts._ERRORS:
        return {"status": "unavailable"}
