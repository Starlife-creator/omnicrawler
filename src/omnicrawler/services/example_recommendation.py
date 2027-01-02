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


def draft_from_examples(
    example_rows: str, *, request: str = "", url: str = "", limit: int = 5,
    draft_out: str = "", task_name: str = "", workspace: str = "", candidate: str = "",
) -> dict[str, Any]:
    """Build an editable task draft from three sample rows and this entry's own requirement.

    The candidate only supplies the built-in method shell.  Field paths come from
    the sample columns/the request, never from manually patched or copied URL-draft
    values.  Everything the sample/request does not determine is returned as an
    explicit pending item; missing template fields are removed, not invented.
    """
    if not draft_out:
        raise ValueError("请用 --draft-out 指定可编辑 YAML 草稿路径")
    from ..services.natural_language_task import compile_natural_language

    report = recommend_examples(example_rows, limit=limit, url="", body_file="", json_file="",
                                holdout="", headers=None)
    examples = _rows(example_rows)
    columns = list(examples[0])
    draft = compile_natural_language(request, fallback_url=url) if request.strip() else None
    pending: list[dict[str, Any] ] = []
    if request.strip() and draft is not None:
        if draft.mode == "ambiguous" or draft.task.url.startswith("file:///placeholder"):
            pending.append({"kind": "source_url_missing", "detail": "需求没有可用网址；请补入口地址后再运行"})
        elif draft.mode != "crawl":
            pending.append({"kind": "entry_mode_not_crawl", "detail": str(draft.mode)})
    else:
        pending.append({"kind": "request_missing", "detail": "未提供需求文本：去重、页数、输出与排序等未确认"})
    candidates = report.get("candidates", [])
    picked = None
    if candidate:
        picked = next((item for item in candidates if item.get("id") == candidate), None)
        if picked is None:
            pending.append({"kind": "candidate_not_recommended", "detail": candidate})
    elif len(candidates) == 1:
        picked = candidates[0]
    elif not candidates:
        pending.append({"kind": "no_candidate", "detail": "没有匹配的内置场景方法；请补字段或调整样例"})
    else:
        pending.append({"kind": "multiple_candidates", "detail": [item.get("id") for item in candidates]})
    result: dict[str, Any] = {"scope": "example_draft", "status": "pending", "candidate": None,
                              "draft_path": str(Path(draft_out)), "fields": [], "pending": pending,
                              "warnings": [], "recommend": report, "sample_columns": columns}
    if picked is None:
        return result
    template_id = str(picked["id"])
    catalog = bundled_template_catalog()
    record = catalog.get(template_id)
    if record is None:
        pending.append({"kind": "template_unavailable", "detail": template_id})
        return result
    effective_url = ""
    if draft is not None and not draft.task.url.startswith("file:///placeholder"):
        effective_url = str(draft.task.url)
    elif url:
        effective_url = str(url)
    if effective_url:
        parsed = urlsplit(effective_url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None or parsed.password is not None:
            pending.append({"kind": "source_url_unusable", "detail": "仅支持无凭据的 http/https 入口"})
            effective_url = ""
    values = {"seed_url": effective_url} if effective_url else {}
    if not effective_url:
        if not any(item.get("kind") == "source_url_missing" for item in pending):
            pending.append({"kind": "source_url_missing", "detail": "样例行本身不包含来源地址，请补入口 URL"})
    try:
        rendered = catalog.render(record, values, strict=False)
    except (KeyError, ValueError, TypeError) as exc:
        pending.append({"kind": "template_render_failed", "detail": f"{type(exc).__name__}: {exc}"})
        return result
    rendered.setdefault("project", {})["name"] = task_name or Path(draft_out).stem
    rendered.setdefault("project", {})["task_id"] = task_name or Path(draft_out).stem
    rendered.setdefault("project", {})["workspace"] = workspace or str(Path(draft_out).parent.resolve() / f"{Path(draft_out).stem}-work")
    extract = rendered.setdefault("extract", {})
    template_fields = dict(extract.get("fields", {}) or {})
    requested = list(draft.task.fields) if draft is not None else []
    selected = requested or columns
    fields: dict[str, Any] = {}
    for name in selected:
        if name not in columns:
            pending.append({"kind": "requested_field_missing_from_sample", "detail": name})
            continue
        fields[name] = {"path": name, "required": bool(requested)}
    for name in columns:
        if name not in fields:
            fields[name] = {"path": name, "required": False}
            pending.append({"kind": "sample_column_not_requested", "detail": name})
    for name in template_fields:
        if name not in columns and name not in fields:
            pending.append({"kind": "template_field_missing_from_sample", "detail": name})
    if not fields:
        pending.append({"kind": "no_fields", "detail": "样例与需求没有可用字段"})
    extract["fields"] = fields
    if requested and draft is not None:
        extract["deduplicate_by"] = list(draft.task.deduplicate_by)
        if not extract["deduplicate_by"]:
            pending.append({"kind": "dedup_not_specified", "detail": "需求没有指定去重键"})
    else:
        extract.pop("deduplicate_by", None)
    if draft is not None and draft.task.max_pages is not None:
        rendered.setdefault("crawl", {})["max_pages"] = draft.task.max_pages
    elif draft is None:
        rendered.setdefault("crawl", {}).setdefault("max_pages", 100)
        pending.append({"kind": "page_limit_not_confirmed", "detail": "未提供需求文本，页数采用候选模板默认值"})
    if draft is not None:
        formats = set(draft.task.output_formats)
        rendered["outputs"] = {"jsonl": "jsonl" in formats, "csv": "csv" in formats, "xlsx": "xlsx" in formats}
    warnings = list(draft.task.warnings) if draft is not None else []
    warnings.extend(f"待补：{item['kind']}：{item['detail']}" for item in pending)
    rendered.setdefault("task", {})["goal_warnings"] = warnings
    if not effective_url:
        rendered.setdefault("source", {})["seeds"] = []
        if "{{seed_url}}" in repr(rendered.get("source", {})):
            rendered["source"]["seeds"] = []
    out_path = Path(draft_out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    import yaml
    out_path.write_text(yaml.safe_dump(rendered, allow_unicode=True, sort_keys=False), encoding="utf-8")
    result.update({"status": "draft" if effective_url and fields else "pending", "candidate": template_id,
                   "fields": list(fields), "template_fields_missing": [n for n in template_fields if n not in fields],
                   "warnings": warnings, "dedup": list(extract.get("deduplicate_by") or []),
                   "pages": rendered.get("crawl", {}).get("max_pages"),
                   "outputs": rendered.get("outputs"), "project": rendered.get("project")})
    return result
