"""Map example output columns to built-in methods. No discovery, rendering to disk, or source claims."""
from __future__ import annotations

import math
import re
import sqlite3
import unicodedata
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..core.jsonpath import json_path
from ..templates.template_catalog import TemplateCatalog, TemplateRecord, bundled_template_catalog
from ..templates.template_health import validate_template
from ..templates.verification import VerificationStore, parameters_for
from .delivery_views import load_unique_json
from .template_verification import _evaluate_fixture

_Rows = list[dict[str, Any]]
_INPUT_ERRORS = (ValueError, OSError, TypeError, OverflowError, RecursionError, KeyError, AttributeError)


def _read(path: Path) -> bytes:
    # Do not follow links or treat a network share as an offline fixture.
    file = path.absolute()
    if (str(path).startswith(("//", "\\\\")) or file.drive.startswith("\\\\")
            or any(part.is_symlink() or part.is_junction() for part in (*reversed(file.parents), file))
            or not file.is_file()):
        raise ValueError
    with file.open("rb") as stream:
        raw = stream.read(256 * 1024 + 1)
    if not 0 < len(raw) <= 256 * 1024:
        raise ValueError
    return raw


def _rows(path: str) -> _Rows:
    rows = load_unique_json(_read(Path(path)).decode("utf8"))
    if not isinstance(rows, list) or not 1 <= len(rows) <= 50 or not isinstance(rows[0], dict):
        raise ValueError
    keys = rows[0].keys()
    if (not 1 <= len(keys) <= 40 or any(not k.isprintable() or not 1 <= len(k) <= 64 or k.strip() != k for k in keys)
            or len({unicodedata.normalize("NFKC", k).casefold() for k in keys}) != len(keys)):
        raise ValueError
    for row in rows:
        if not isinstance(row, dict) or row.keys() != keys:
            raise ValueError
        for value in row.values():
            if (type(value) not in (str, bool, int, float) or isinstance(value, float) and not math.isfinite(value)
                    or isinstance(value, str) and len(value) > 4096):
                raise ValueError
    return rows


def _identities(rows: _Rows, key: str) -> set[str]:
    identities = set()
    for row in rows:
        value = row.get(key)
        if (not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,127}", value)
                or value.casefold() in {"unknown", "null", "none", "true", "false", "na", "n/a"}
                or (key == "doi" and not re.fullmatch(r"10\.[0-9]{4,9}/.+", value))):
            return set()
        identities.add(str(int(value)) if value.isdecimal() else value.casefold())
    return identities if len(identities) == len(rows) else set()


def _check(
    catalog: TemplateCatalog, record: TemplateRecord, key: str, examples: _Rows,
    fields: list[str], url: str, body_file: str, json_file: str, holdout: str,
) -> dict[str, Any]:
    if not holdout:
        return {"status": "not_supplied"}
    try:
        history = VerificationStore().latest(record, url)
        if history is not None and history.get("status") != "passed":
            return {"status": "prior_check_not_passed"}
    except (*_INPUT_ERRORS, sqlite3.Error):
        return {"status": "history_unavailable"}
    try:
        fixture = Path(body_file or json_file)
        payload, truth = _read(fixture), _rows(holdout)
        extract = catalog.render(record, parameters_for(record, url))["extract"]
        if extract["mode"] != ("json" if json_file else "html"):
            raise ValueError
        ids = _identities(truth, key)
        if not ids or ids & _identities(examples, key):
            return {"status": "holdout_keys_not_distinct"}
        if truth[0].keys() != extract["fields"].keys() or any(
            isinstance(v, str) and not v.strip() for row in truth for v in row.values()
        ):
            raise ValueError
        if any(len({type(row[name]) for row in (*examples, *truth)}) != 1 for name in fields):
            raise ValueError
        if json_file:
            items = json_path(load_unique_json(payload.decode("utf8")), extract["item_path"])
            if len(items) != len(truth) or not all(isinstance(item, dict) for item in items):
                raise ValueError  # An ignored null row is not an exact match.
        result = _evaluate_fixture(catalog, record, url, fixture, payload, truth, values=None, expectation="positive")
        if result["status"] != "passed":
            raise ValueError
        return {"status": "matched_local_processor", "rows": len(truth), "fields": fields,
                "fixture_sha256": result["input_sha256"], "template_sha256": result["template_sha256"]}
    except _INPUT_ERRORS:
        return {"status": "not_matched"}


def recommend_examples(
    example_rows: str, *, limit: int, url: str, body_file: str, json_file: str,
    holdout: str, headers: list[str] | None,
) -> dict[str, Any]:
    """Exact declared keys, never plausible addresses or inferred bindings."""
    if headers or not 1 <= limit <= 10 or (any((url, body_file, json_file, holdout))
                                          and not (url and holdout and bool(body_file) != bool(json_file))):
        raise ValueError("按结果样例只推荐内置方法；可另给 URL、一个本地页面和留出真值。不要附请求头，数量限 1–10。")
    try:
        if url:
            parsed = urlsplit(url)
            if (parsed.scheme not in ("https", "http") or not parsed.hostname or parsed.username is not None
                    or parsed.password is not None or parsed.query or parsed.fragment or "\\" in url
                    or parsed.port == 0 or parsed.netloc.endswith(":") or not url.isprintable()
                    or len(url) > 2048 or any(ch.isspace() for ch in url)):
                raise ValueError
        examples = _rows(example_rows)
        if len(examples) < 2:
            raise ValueError
    except _INPUT_ERRORS:
        raise ValueError("请核对无凭据来源标签与本地格式样例：2–50 行同列 JSON 对象、最多 40 列、256 KiB。") from None
    report: dict[str, Any] = {
        "scope": "builtin_scenarios", "purpose": "format_only", "source_verified": False,
        "example_rows": len(examples), "status": "unknown", "candidates": [],
        "next_step": "核对标识列、字段与缺口，再单独确认来源、授权和试采；样例、方法和本地匹配都不是实际来源证明。",
    }
    catalog = bundled_template_catalog()
    possible: list[tuple[TemplateRecord, str]] = []
    columns = list(examples[0])
    for record in catalog.discover():
        meta, raw = record.metadata, record.config
        if not record.builtin or meta.category != "scenarios" or meta.deprecated or not validate_template(record).ok:
            continue
        updates = raw.get("updates", {})
        identity = updates.get("identity_fields")
        fields = raw.get("extract", {}).get("fields", {})
        if (updates.get("enabled") is True and isinstance(identity, list) and len(identity) == 1
                and identity[0] in columns and isinstance(fields.get(identity[0]), dict)
                and fields[identity[0]].get("required") is True):
            possible.append((record, identity[0]))
    if len({key for _, key in possible}) > 1:
        report["status"] = "ambiguous_identity"
        return report
    for record, key in sorted(possible, key=lambda pair: pair[0].metadata.template_id):
        if not _identities(examples, key):
            return report
        declared = record.config["extract"]["fields"]
        selected = [name for name in columns if name in declared]
        if len(selected) < 2:
            continue
        evidence = _check(catalog, record, key, examples, selected, url, body_file, json_file, holdout)
        if evidence["status"] in ("prior_check_not_passed", "history_unavailable"):
            report["reason"] = evidence["status"]
            continue
        report["candidates"].append({
            "id": record.metadata.template_id, "version": record.metadata.version, "identity_field": key,
            "declared": [{"column": i, "field": name} for i, name in enumerate(columns, 1) if name in declared],
            "missing_columns": [i for i, name in enumerate(columns, 1) if name not in declared],
            "evidence": evidence,
        })
        report["status"] = "candidate"
        if len(report["candidates"]) >= limit:
            break
    return report
