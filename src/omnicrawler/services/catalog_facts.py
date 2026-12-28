"""Opt-in references between two closed, literal public catalog tasks."""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import sqlite3
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..core.config import load_config
from ..core.file_lock import FileLockBusyError, file_lock
from .column_preview import _PRIVACY, _checkpoint, _column_snapshot, _digest, _source
from .coverage_inputs import _read
from .delivery_views import load_unique_json
from .revision_export import _write

_KEYS = ["namespace", "sku", "variant", "region", "currency", "tax", "unit"]
_OPTIONAL_IDENTITY = ["license", "contract"]
_LIMITS = {"maker": 2592000, "model": 2592000, "price": 3600}
_ERRORS = (FileLockBusyError, OSError, sqlite3.Error, ValueError, TypeError, KeyError, IndexError, AttributeError,
           RecursionError, OverflowError, UnicodeError)


def _now() -> datetime:
    return datetime.now(UTC)


def _require(ok: bool) -> None:
    if not ok:
        raise ValueError("目录任务、授权或交付证据不符合复用条件")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _https_profile(url: str) -> dict[str, Any]:
    """Single anonymous HTTPS quote, with one budgeted policy check and one GET."""
    _require(isinstance(url, str) and len(url) <= 512)
    match = re.fullmatch(r"https://((?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63})"
                         r"/[a-zA-Z0-9_-]+(?:/[a-zA-Z0-9_-]+)*\.json", url)
    if not match or len(match[1]) > 253:
        raise ValueError("仅接受公开 HTTPS JSON 报价路径")
    host = match[1]
    return {
        "source": {"kind": "rest", "seeds": [url]},
        "session": {"bridge_to_http": False},
        "http": {"engine": "urllib", "auto_browser_fallback": False, "max_redirects": 0, "retries": 0,
                 "robots_require_verified_response": True, "max_response_bytes": 65536},
        "egress": {"enabled": True, "allowed_schemes": ["https"], "allowed_ports": [443],
                   "allowed_domains": [host], "maximum_requests": 2},
        "crawl": {"max_depth": 0, "max_pages": 1, "concurrency": 1, "allow_domains": [host]},
    }


def _task(path: Path, *, public_https: bool = False) -> tuple[dict[str, Any], str]:
    """Check the literal profile before expanding any application config."""
    raw = _read(str(path), 16384)
    data = load_unique_json(raw)
    project = data["project"]
    name, task = project["name"], project["task_id"]
    for token in (name, task):
        _require(isinstance(token, str) and re.fullmatch(r"[\w.-]{1,80}", token) is not None)
    identity = data["updates"]["identity_fields"]
    _require(isinstance(identity, list) and all(isinstance(k, str) for k in identity)
             and len(identity) == len(set(identity))
             and set(_KEYS) <= set(identity) <= set(_KEYS + _OPTIONAL_IDENTITY))
    names = set(data["extract"]["fields"])
    _require(set(identity) <= names <= set(identity) | set(_LIMITS))
    expected = {
        "project": {"name": name, "workspace": "work", "task_id": task, "root": "."},
        "source": {"kind": "file", "local_files": ["catalog.json"]},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": {k: {"path": k} for k in names}},
        "updates": {"identity_fields": identity},
        "outputs": {"jsonl": True, "csv": False, "xlsx": False},
    }
    if public_https:
        _require(identity == _KEYS and names == {*_KEYS, "price"})
        expected.update(_https_profile(data["source"]["seeds"][0]))
    _require(_digest(data) == _digest(expected))
    return data, raw


def _catalog_values(value: object, data: dict[str, Any]) -> dict[str, str]:
    _require(isinstance(value, dict) and value.keys() == data["extract"]["fields"].keys())
    assert isinstance(value, dict)
    values: dict[str, str] = value
    _require(all(isinstance(v, str) and 0 < len(v) <= 128 and v.isprintable() and v.strip() == v
                 for v in values.values()) and _PRIVACY.sanitize(values) == values)
    return values


def _catalog_row(body: bytes, data: dict[str, Any]) -> dict[str, str]:
    _require(0 < len(body) <= 65536)
    values, = load_unique_json(body)
    return _catalog_values(values, data)


def _catalog_rows(body: bytes, data: dict[str, Any]) -> list[dict[str, str]]:
    _require(0 < len(body) <= 8 * 1024 * 1024)
    values = load_unique_json(body)
    _require(isinstance(values, list) and 1 <= len(values) <= 1000)
    return [_catalog_values(value, data) for value in values]


def _identity(data: dict[str, Any]) -> list[str]:
    return list(data["updates"]["identity_fields"])


def _key_tuple(row: dict[str, Any], identity: list[str]) -> tuple[str, ...]:
    values = tuple(row[k] for k in identity)
    _require(all(isinstance(v, str) for v in values))
    return values


def _verified(path: Path, *, public_https: bool = False) -> tuple[dict[str, Any], dict[str, str]]:
    rows = _verified_records(path, public_https=public_https)
    _require(len(rows) == 1)
    return rows[0]


def _verified_records(path: Path, *, public_https: bool = False) -> list[tuple[dict[str, Any], dict[str, str]]]:
    data, raw = _task(path, public_https=public_https)
    config = load_config(path, yaml_text=raw)
    work = path.parent / "work"
    _require(config.path == path and config.workspace == work and work.resolve(strict=True) == work)
    source = path.parent / "catalog.json"
    url = data["source"]["seeds"][0] if public_https else source.as_uri()
    with _column_snapshot(config) as db:
        run = db.execute("SELECT * FROM runs ORDER BY rowid DESC LIMIT 1").fetchone()
        _require(run["status"] == "succeeded" and run["config_path"] == str(path))
        rid = run["run_id"]
        _require(not db.execute("SELECT 1 FROM record_edits LIMIT 1").fetchone()
                 and not db.execute("SELECT 1 FROM column_revisions LIMIT 1").fetchone())
        records = db.execute("SELECT * FROM records WHERE run_id=? ORDER BY rowid", (rid,)).fetchall()
        responses = db.execute("SELECT * FROM responses WHERE run_id=? ORDER BY rowid", (rid,)).fetchall()
        key = rid + ":export:default"
        commit, = db.execute("SELECT result_json FROM export_commits WHERE run_id=? AND exporter='default' "
                             "AND idempotency_key=? AND status='succeeded' LIMIT 2", (rid, key)).fetchall()
        result = load_unique_json(commit[0])
        _require(1 <= len(records) <= 1000 and result["records"] == len(records)
                 and result["responses"] == 1 and len(responses) == 1 and result["errors"] == 0)
        response = responses[0]
        filename = work / "output" / "records.jsonl"
        _require(result["files"]["jsonl"] == str(filename))
        file_bytes = _read(str(filename), 8 * 1024 * 1024).encode()
        saved = _checkpoint(db, rid, "export_input", key)["output_receipts"]["records.jsonl"]
        _require(saved == {"sha256": _sha(file_bytes), "size": len(file_bytes)})
        lines = file_bytes.splitlines()
        _require(len(lines) == len(records))
        payloads = [load_unique_json(line) for line in lines]
        by_record = {payload.get("record_id"): (payload, line) for payload, line in zip(payloads, lines, strict=True)}
        _require(len(by_record) == len(records))
        identity = _identity(data)
        lookup: dict[tuple[str, ...], dict[str, str]] | None = None
        source_body: bytes | None = None
        if public_https:
            _require(len(records) == 1 and response["status_code"] == 200)
        else:
            source_body = _read(str(source), 8 * 1024 * 1024).encode()
            original = _catalog_rows(source_body, data)
            _require(len(original) == len(records))
            lookup = {_key_tuple(row, identity): row for row in original}
            _require(len(lookup) == len(records))
        observed = response["fetched_at"]
        _require(datetime.fromisoformat(run["started_at"]) <= datetime.fromisoformat(observed)
                 <= datetime.fromisoformat(run["finished_at"]) <= _now())
        block: list[tuple[dict[str, str], dict[str, Any]]] = []
        observed_rows = None
        for record in records:
            record_id = record["record_id"]
            payload, line = by_record[record_id]
            fp, archive, observations, _, _ = _source(db, config, rid, record_id)
            body = archive.body
            if public_https:
                values = _catalog_row(body, data)
            else:
                assert source_body is not None and lookup is not None
                _require(body == source_body)
                values = load_unique_json(record["data_json"])
                _require(_key_tuple(values, identity) in lookup
                         and values == lookup[_key_tuple(values, identity)])
            _require(record["request_fingerprint"] == fp == response["request_fingerprint"])
            _require(url == response["url"] == response["final_url"] == record["source_url"])
            _require(payload["run_id"] == rid and payload["record_id"] == record_id
                     and payload["request_fingerprint"] == fp)
            _require(values == load_unique_json(record["data_json"]) == payload["data"])
            evidence = load_unique_json(record["evidence_json"])
            _require(_digest(evidence) == _digest(payload["evidence"]))
            for k, v in values.items():
                proof = evidence[k]
                _require(proof["matches"] == 1 and proof["path"] == k
                         and proof["raw_value"] == proof["clean_value"] == v)
            if observed_rows is None:
                observed_rows = observations
            _require(observations == observed_rows)
            binding = {"task": data["project"]["task_id"], "identity_fields": identity,
                       "path_sha256": _digest(str(path)), "config_sha256": _sha(raw.encode()),
                       "run": rid, "record": record_id, "source_sha256": _sha(body),
                       "delivery_sha256": _sha(line), "evidence_sha256": _digest(evidence),
                       "observed_at": observed}
            block.append((values, binding))
        _require(observed_rows is not None and len(observed_rows) == len(records))
        assert observed_rows is not None
        _require(sorted(_digest(item["data"]) for item in observed_rows)
                 == sorted(_digest(values) for values, _ in block))
    return [(binding, values) for values, binding in block]


def _plan(source: Path, target: Path, ttl: dict[str, int], *,
          public_https: bool = False) -> tuple[dict[str, Any], dict[str, str] | list[dict[str, str]]]:
    _require(bool(ttl) and all(k in _LIMITS and type(v) is int and 0 < v <= _LIMITS[k] for k, v in ttl.items()))
    a_rows = _verified_records(source, public_https=public_https)
    b_rows = _verified_records(target)
    first_a, row = a_rows[0]
    first_b, other = b_rows[0]
    _require(first_a["task"] != first_b["task"] and source.parent != target.parent)
    identity = first_a["identity_fields"]
    _require(identity == first_b["identity_fields"] and len(a_rows) == len(b_rows))
    _require(set(ttl) <= row.keys() - other.keys())
    source_by_key: dict[tuple[str, ...], dict[str, Any]] = {
        _key_tuple(values, identity): binding for binding, values in a_rows}
    target_by_key: dict[tuple[str, ...], dict[str, Any]] = {
        _key_tuple(values, identity): binding for binding, values in b_rows}
    _require(len(source_by_key) == len(a_rows) and len(target_by_key) == len(b_rows)
             and set(source_by_key) == set(target_by_key))
    keys: list[tuple[str, ...]] = sorted(source_by_key)
    pairs: list[dict[str, Any]] = [{"scope_sha256": _digest(dict(zip(identity, key, strict=True))),
              "source": source_by_key[key], "target": target_by_key[key]} for key in keys]
    if len(pairs) == 1:
        a, b = pairs[0]["source"], pairs[0]["target"]
        plan: dict[str, Any] = {"format": "public-catalog-v1", "source": a, "target": b, "ttl_seconds": ttl,
                "scope_sha256": pairs[0]["scope_sha256"], "observed_at": a["observed_at"]}
        if identity != _KEYS:
            plan["identity_fields"] = identity
        return plan, {k: row[k] for k in ttl}
    def summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
        return {"task": rows[0]["task"], "path_sha256": rows[0]["path_sha256"],
                "config_sha256": rows[0]["config_sha256"], "run": rows[0]["run"],
                "record_count": len(rows), "records_sha256": _digest(rows)}
    plan = {"format": "public-catalog-multi-v1", "source": summary([p["source"] for p in pairs]),
            "target": summary([p["target"] for p in pairs]), "pairs": pairs,
            "identity_fields": identity, "ttl_seconds": ttl,
            "observed_at": min(p["source"]["observed_at"] for p in pairs),
            "observed_at_by_record": {p["scope_sha256"]: p["source"]["observed_at"] for p in pairs},
            "scope_root_sha256": _digest([p["scope_sha256"] for p in pairs])}
    source_values = {_key_tuple(values, identity): values for _, values in a_rows}
    return plan, [source_values[key] for key in keys]


def _active_at(plan: dict[str, Any], observed_at: str) -> list[str]:
    age = (_now() - datetime.fromisoformat(observed_at)).total_seconds()
    return sorted(k for k, ttl in plan["ttl_seconds"].items() if 0 <= age < ttl)


def _is_multi(plan: dict[str, Any]) -> bool:
    return plan.get("format") == "public-catalog-multi-v1"


def _active(plan: dict[str, Any]) -> list[str]:
    if _is_multi(plan):
        sets = [set(_active_at(plan, pair["source"]["observed_at"])) for pair in plan["pairs"]]
        return sorted(set.intersection(*sets)) if sets else []
    return _active_at(plan, plan["observed_at"])


def grant(source: Path, target: Path, fields: list[str], *, confirm: str | None = None) -> dict[str, Any]:
    """Explicit source-owner confirmation pins both runs and the allowed field lifetimes."""
    source, target = source.absolute(), target.absolute()
    try:
        ttl: dict[str, int] = {}
        for field in fields:
            name, seconds = field.split("=")
            _require(name not in ttl and re.fullmatch("[1-9][0-9]{0,6}", seconds) is not None)
            ttl[name] = int(seconds)
        plan, _ = _plan(source, target, ttl)
        digest = _digest(plan)
        if confirm is None:
            return {**plan, "status": "preview", "confirm_sha256": digest, "fresh_fields": _active(plan)}
        _require(confirm == digest and bool(_active(plan)))
        document = {"plan": plan, "nonce": secrets.token_hex(16)}
        gid = _digest(document)
        work = source.parent / "work"
        _write({"grant_id": gid}, work / f"fact-{gid}.lock")
        _write(document, work / f"fact-grant-{gid}.json")
        return {"status": "granted", "grant_id": gid, "plan_sha256": digest}
    except _ERRORS:
        raise ValueError("请核对公开目录任务、字段期限、范围和交付证据") from None


def _permission(source: Path, gid: str, *, revoking: bool = False) -> dict[str, Any]:
    _require(re.fullmatch("[0-9a-f]{64}", gid) is not None)
    work = source.parent / "work"
    permit = load_unique_json(_read(str(work / f"fact-grant-{gid}.json"), 16384))
    _require(_digest(permit) == gid and permit["plan"]["source"]["path_sha256"] == _digest(str(source)))
    _require(revoking or not os.path.lexists(work / f"fact-revoked-{gid}.json"))
    return dict(permit["plan"])


def _lock_path(source: Path, gid: str) -> Path:
    path = source.parent / "work" / f"fact-{gid}.lock"
    _require(path.resolve(strict=True) == path and path.is_file() and path.stat().st_nlink == 1)
    return path


def revoke(source: Path, gid: str) -> dict[str, Any]:
    """A revocation must still work after a task or its original data has changed."""
    source = source.absolute()
    work = source.parent / "work"
    try:
        _permission(source, gid, revoking=True)
        with file_lock(_lock_path(source, gid)):
            _permission(source, gid, revoking=True)
            marker = work / f"fact-revoked-{gid}.json"
            if not os.path.lexists(marker):
                _write({"revoked_at": _now().isoformat(), "grant_id": gid}, marker)
            _require(load_unique_json(_read(str(marker), 1024))["grant_id"] == gid)
    except _ERRORS:
        raise ValueError("无法确认撤销，检查来源任务及授权编号") from None
    return {"status": "revoked"}


def _checked(source: Path, target: Path, gid: str) -> tuple[dict[str, Any], dict[str, str] | list[dict[str, str]]]:
    approved = _permission(source, gid)
    _require(approved["target"]["path_sha256"] == _digest(str(target)))
    plan, values = _plan(source, target, approved["ttl_seconds"])
    _require(plan == approved)
    return plan, values


def _quote_result(gid: str, other: str, plans: dict[str, dict[str, Any]], fresh: dict[str, list[str]],
                  values: dict[str, str], price: str) -> tuple[dict[str, Any], dict[str, Any]]:
    primary, quote = plans[gid], plans[other]
    _require(primary["target"] == quote["target"] and primary["scope_sha256"] == quote["scope_sha256"])
    _require(primary["source"]["task"] != quote["source"]["task"])
    _require("price" in values and fresh[other] == ["price"] and set(quote["ttl_seconds"]) == {"price"})
    owners = {k: gid for k in fresh[gid]}
    conflicts = []
    if "price" not in owners:
        _require(datetime.fromisoformat(quote["observed_at"]) > datetime.fromisoformat(primary["observed_at"]))
        owners["price"] = other
    elif price != values["price"]:
        del owners["price"]
        conflicts.append("price")
    receipt = {"format": "public-catalog-comparison-v1", "target": primary["target"],
               "scope_sha256": primary["scope_sha256"], "conflicts": conflicts,
               "sources": {g: p["source"] for g, p in plans.items()},
               "plan_sha256_by_grant": {g: _digest(p) for g, p in plans.items()},
               "fields_by_grant": {g: sorted(k for k in owners if owners[k] == g) for g in plans}}
    result = {"status": "conflict" if conflicts else "referenced", "conflicts": conflicts,
              "observed_at_by_field": {k: plans[g]["observed_at"] for k, g in owners.items()},
              "values": {k: values[k] if g == gid else price for k, g in owners.items()},
              "needs_collection": sorted(values.keys() - owners.keys())}
    return receipt, result


def use(source: Path, target: Path, gid: str, *, supplement: tuple[Path, str] | None = None) -> dict[str, Any]:
    """Return live authorized values separately from the target's own observations."""
    source, target = source.absolute(), target.absolute()
    try:
        plan, values = _checked(source, target, gid)
        sources = {gid: source}
        plans = {gid: plan}
        if supplement is not None:
            path, other = supplement
            _require(other != gid)
            sources[other] = path.absolute()
            plans[other], quote_payload = _checked(sources[other], target, other)
            assert isinstance(quote_payload, dict)
        with ExitStack() as locks:
            for key in sorted(sources):
                locks.enter_context(file_lock(_lock_path(sources[key], key)))
            for key, path in sources.items():
                _require(_checked(path, target, key)[0] == plans[key])
            receipt: dict[str, Any]
            result: dict[str, Any]
            if _is_multi(plan):
                _require(supplement is None)
                assert isinstance(values, list)
                fields_by_record: list[list[str]] = []
                result_records: list[dict[str, Any]] = []
                for pair, record_values in zip(plan["pairs"], values, strict=True):
                    observed = pair["source"]["observed_at"]
                    fields = _active_at(plan, observed)
                    fields_by_record.append(fields)
                    present = set(plan["ttl_seconds"]) - set(fields)
                    result_records.append({"scope_sha256": pair["scope_sha256"],
                                           "source_record": pair["source"]["record"],
                                           "target_record": pair["target"]["record"],
                                           "observed_at": observed,
                                           "values": {k: record_values[k] for k in fields},
                                           "needs_collection": sorted(present)})
                _require(any(record["values"] for record in result_records))
                receipt = {"grant_id": gid, "source": plan["source"], "target": plan["target"],
                           "plan_sha256": _digest(plan),
                           "records": [{"scope_sha256": pair["scope_sha256"], "source": pair["source"],
                                        "target": pair["target"], "observed_at": pair["source"]["observed_at"],
                                        "fields": fields}
                                       for pair, fields in zip(plan["pairs"], fields_by_record, strict=True)]}
                result = {"status": "referenced", "records": result_records,
                          "record_count": len(result_records),
                          "needs_collection": sorted({key for record in result_records for key in record["needs_collection"]})}
            else:
                assert isinstance(values, dict)
                fresh = {key: _active(p) for key, p in plans.items()}
                if supplement is not None:
                    assert isinstance(quote_payload, dict)
                    receipt, result = _quote_result(gid, other, plans, fresh, values, quote_payload["price"])
                else:
                    fields = fresh[gid]
                    _require(bool(fields))
                    receipt = {"grant_id": gid, "source": plan["source"], "target": plan["target"],
                               "scope_sha256": plan["scope_sha256"], "fields": fields,
                               "observed_at": plan["observed_at"], "plan_sha256": _digest(plan)}
                    result = {"status": "referenced", "observed_at": plan["observed_at"],
                              "values": {k: values[k] for k in fields}, "needs_collection": sorted(values.keys() - set(fields))}
            _require(all(_permission(path, key) == plans[key] for key, path in sources.items()))
            name = f"fact-reference-{secrets.token_hex(16)}.json"
            receipt["referenced_at"] = _now().isoformat()
            _write(receipt, target.parent / "work" / name)
            if _is_multi(plan):
                _require(all(_active_at(plan, pair["source"]["observed_at"]) == fields
                             for pair, fields in zip(plan["pairs"], fields_by_record, strict=True)))
            else:
                _require(all(_active(p) == fresh[key] for key, p in plans.items()))
            return {**result, "receipt": name}
    except _ERRORS:
        return {"status": "unavailable"}
