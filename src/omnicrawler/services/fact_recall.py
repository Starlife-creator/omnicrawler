"""Reverse lookup of verified fact citations across explicitly selected projects."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from . import catalog_facts as facts
from .delivery_views import load_unique_json
from .revision_export import _write

_MAX_PROJECTS = 64
_RECEIPT_MAX = 1024 * 1024
_GRANT_NAME = re.compile(r"fact-grant-([0-9a-f]{64})\.json\Z")


def _query(database: Path, statement: str, params: tuple[Any, ...]) -> list[sqlite3.Row]:
    uri = database.resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        return list(conn.execute(statement, params))


def _pinned_value(work: Path, run_id: str, record_id: str, field: str) -> tuple[bool, Any]:
    rows = _query(work / "state.sqlite3",
                  "SELECT data_json FROM records WHERE run_id=? AND record_id=?", (run_id, record_id))
    if len(rows) != 1:
        return False, None
    data = json.loads(rows[0]["data_json"])
    if not isinstance(data, dict) or field not in data:
        return False, None
    return True, data[field]


def _grants(source: Path, source_task: str) -> dict[str, dict[str, Any]]:
    work = source.parent / "work"
    found: dict[str, dict[str, Any]] = {}
    if not work.is_dir():
        return found
    for path in sorted(work.glob("fact-grant-*.json")):
        match = _GRANT_NAME.fullmatch(path.name)
        if match is None:
            continue
        gid = match[1]
        try:
            document = load_unique_json(facts._read(str(path), 16384))
        except facts._ERRORS:
            continue
        if not isinstance(document, dict) or facts._digest(document) != gid:
            continue
        plan = document.get("plan")
        if (not isinstance(plan, dict) or plan.get("format") not in {"public-catalog-v1", "public-catalog-multi-v1"}
                or not isinstance(plan.get("source"), dict) or plan["source"].get("task") != source_task
                or not isinstance(plan.get("target"), dict) or plan["source"].get("path_sha256") != facts._digest(str(source))):
            continue
        found[gid] = {"plan": plan, "revoked": (work / f"fact-revoked-{gid}.json").is_file()}
    return found


def _pairs(plan: dict[str, Any]) -> list[dict[str, Any]]:
    if facts._is_multi(plan):
        return [pair for pair in plan["pairs"] if isinstance(pair, dict)]
    return [{"scope_sha256": plan["scope_sha256"], "source": plan["source"], "target": plan["target"]}]


def _scope_changes(source: Path, field: str, grants: dict[str, dict[str, Any]],
                   current_rows: list[tuple[dict[str, Any], dict[str, str]]] | None) -> dict[tuple[str, str], dict[str, Any]]:
    """Return changed/removed/unknown scopes per grant. Values stay out of the report."""
    changes: dict[tuple[str, str], dict[str, Any]] = {}
    current: dict[str, dict[str, str]] = {}
    if current_rows is not None:
        for binding, values in current_rows:
            identity = binding["identity_fields"]
            key = {name: values[name] for name in identity}
            current[facts._digest(key)] = values
    for gid, entry in sorted(grants.items()):
        plan = entry["plan"]
        if field not in plan.get("ttl_seconds", {}):
            continue
        for pair in _pairs(plan):
            scope = pair["scope_sha256"]
            source_binding = pair["source"]
            ok, old = _pinned_value(source.parent / "work", source_binding["run"], source_binding["record"], field)
            if not ok or current_rows is None:
                state = "unknown"
            else:
                now = current.get(scope)
                state = "removed" if now is None else ("unchanged" if now.get(field) == old else "changed")
            changes[(gid, scope)] = {"state": state, "target": pair["target"], "source": source_binding}
    return changes


def _citations(work: Path, field: str, grants: dict[str, dict[str, Any]],
               changes: dict[tuple[str, str], dict[str, Any]]) -> tuple[dict[tuple[str, str], list[str]], list[str], int]:
    """Read receipts; return citations per affected scope, invalid evidence and receipt count."""
    affected = {key for key, change in changes.items() if change["state"] != "unchanged"}
    cited: dict[tuple[str, str], list[str]] = {}
    invalid: list[str] = []
    seen = 0
    paths = sorted(work.glob("fact-reference-*.json")) if work.is_dir() else []
    for path in paths:
        try:
            receipt = load_unique_json(facts._read(str(path), _RECEIPT_MAX))
        except facts._ERRORS:
            invalid.append(path.name)
            continue
        if not isinstance(receipt, dict):
            invalid.append(path.name)
            continue
        seen += 1
        if "fields_by_grant" in receipt:
            fields_by_grant = receipt.get("fields_by_grant")
            if not isinstance(fields_by_grant, dict):
                invalid.append(path.name)
                continue
            for gid, names in fields_by_grant.items():
                entry = grants.get(gid)
                if entry is None or not isinstance(names, list) or field not in names:
                    continue
                plan = entry["plan"]
                if (receipt.get("target") != plan["target"] or receipt.get("scope_sha256") != plan.get("scope_sha256")
                        or receipt.get("plan_sha256_by_grant", {}).get(gid) != facts._digest(plan)
                        or receipt.get("sources", {}).get(gid) != plan["source"]):
                    if (gid, receipt.get("scope_sha256")) in affected:
                        invalid.append(path.name)
                    continue
                key = (gid, receipt["scope_sha256"])
                if key in affected:
                    cited.setdefault(key, []).append(path.name)
            continue
        gid = receipt.get("grant_id")
        approval = receipt.get("approval")
        if not isinstance(gid, str) and isinstance(approval, dict):
            gid = approval.get("grant_id")
        entry = grants.get(gid) if isinstance(gid, str) else None
        if entry is None:
            continue
        plan = entry["plan"]
        digest = facts._digest(plan)
        if isinstance(receipt.get("grant_id"), str):
            if (receipt.get("plan_sha256") != digest or receipt.get("source") != plan["source"]
                    or receipt.get("target") != plan["target"]):
                invalid.append(path.name)
                continue
            records = receipt.get("records")
            if isinstance(records, list):
                for record in records:
                    if not isinstance(record, dict):
                        continue
                    key = (gid, record.get("scope_sha256"))
                    names = record.get("fields")
                    if key in affected and isinstance(names, list) and field in names:
                        cited.setdefault(key, []).append(path.name)
            else:
                key = (gid, receipt.get("scope_sha256"))
                names = receipt.get("fields")
                if key in affected and isinstance(names, list) and field in names:
                    cited.setdefault(key, []).append(path.name)
        elif isinstance(approval, dict):
            if approval.get("primary_sha256") != digest:
                invalid.append(path.name)
                continue
            by_record = receipt.get("primary_fields_by_record")
            if isinstance(by_record, dict):
                for scope, names in by_record.items():
                    key = (gid, scope)
                    if key in affected and isinstance(names, list) and field in names:
                        cited.setdefault(key, []).append(path.name)
            else:
                key = (gid, plan.get("scope_sha256"))
                names = receipt.get("primary_fields")
                if key in affected and isinstance(names, list) and field in names:
                    cited.setdefault(key, []).append(path.name)
        else:
            invalid.append(path.name)
    return cited, invalid, seen


def _line_digests(path: Path) -> set[str]:
    try:
        raw = path.read_bytes()
    except OSError:
        return set()
    return {hashlib.sha256(line).hexdigest() for line in raw.splitlines()}


def _file_entry(path: Path, kind: str) -> dict[str, Any]:
    if path.is_file():
        return {"kind": kind, "path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "present": True}
    return {"kind": kind, "path": str(path), "sha256": None, "present": False}


def recall_fact_usage(source: Path, field: str, projects: list[Path], *, output: Path | None = None) -> dict[str, Any]:
    """List records that cited a changed field of one source task in selected projects."""
    source = Path(source).absolute()
    if not isinstance(field, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,119}", field):
        raise ValueError("召回字段须为简单字段名")
    if not 1 <= len(projects) <= _MAX_PROJECTS:
        raise ValueError("需要 1–64 个明确选定的消费项目配置")
    normalized = [Path(item).absolute() for item in projects]
    if len(set(normalized)) != len(normalized):
        raise ValueError("消费项目不能重复")
    data, _raw = facts._task(source)
    if field not in data["extract"]["fields"]:
        raise ValueError("召回字段不在来源任务的交付字段中")
    source_task = data["project"]["task_id"]
    grants = _grants(source, source_task)
    verified: list[tuple[dict[str, Any], dict[str, str]]] | None
    current_run: str | None
    try:
        verified = facts._verified_records(source)
        current_run = verified[0][0]["run"] if verified else None
    except facts._ERRORS:
        verified = None
        current_run = None
    changes = _scope_changes(source, field, grants, verified)
    hits: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    invalid_receipts: list[dict[str, str]] = []
    skipped = 0
    scanned = 0
    state_counts = {"changed": 0, "removed": 0, "unknown": 0, "unchanged": 0}
    for change in changes.values():
        state_counts[change["state"]] += 1
    for project in normalized:
        if project == source:
            raise ValueError("消费项目不能与来源任务相同")
        if project.is_relative_to(source.parent) or source.is_relative_to(project.parent):
            raise ValueError("来源与消费项目不能共用目录")
        try:
            pdata, _praw = facts._task(project)
        except facts._ERRORS:
            skipped += 1
            continue
        project_task = pdata["project"]["task_id"]
        if project_task == source_task:
            skipped += 1
            continue
        work = project.parent / "work"
        scanned += 1
        cited, invalid, _seen = _citations(work, field, grants, changes)
        invalid_receipts.extend({"project": project_task, "receipt": name} for name in invalid)
        if not cited:
            continue
        latest_rows = _query(work / "state.sqlite3", "SELECT run_id FROM runs ORDER BY rowid DESC LIMIT 1", ())
        latest = latest_rows[0]["run_id"] if latest_rows else None
        lines = _line_digests(work / "output" / "records.jsonl")
        project_hits: list[dict[str, Any]] = []
        for (gid, scope), receipts in sorted(cited.items()):
            change = changes[(gid, scope)]
            entry = grants[gid]
            plan = entry["plan"]
            target = change["target"]
            reasons: list[str] = []
            if entry["revoked"]:
                reasons.append("source_revoked")
            if verified is None:
                reasons.append("source_unverified")
            if change["state"] == "unknown" and verified is not None:
                reasons.append("source_value_unverifiable")
            if field not in facts._active_at(plan, change["source"]["observed_at"]):
                reasons.append("field_expired")
            if target.get("task") != project_task:
                reasons.append("project_identity_mismatch")
            if target.get("run") != latest:
                reasons.append("target_run_superseded")
            if target.get("delivery_sha256") not in lines:
                reasons.append("target_file_missing" if not (work / "output" / "records.jsonl").is_file() else "target_line_missing_or_edited")
            project_hits.append({
                "project": project_task, "project_config": str(project), "grant_id": gid, "scope_sha256": scope,
                "record_id": target["record"], "field": field, "change": change["state"],
                "receipts": sorted(set(receipts)), "verification": "verified" if not reasons else "insufficient",
                "reasons": sorted(reasons),
            })
        if project_hits:
            hits.extend(project_hits)
            files.append({"project": project_task, **_file_entry(work / "output" / "records.jsonl", "records")})
            files.append({"project": project_task, **_file_entry(work / "output" / "summary.json", "summary")})
    hits.sort(key=lambda item: (item["project"], item["record_id"], item["grant_id"], item["scope_sha256"]))
    files.sort(key=lambda item: (item["project"], item["kind"]))
    verified_count = sum(1 for hit in hits if hit["verification"] == "verified")
    report: dict[str, Any] = {
        "format": "fact-recall-v1",
        "changed": {"source_task": source_task, "field": field, "current_run": current_run,
                    "source_verified": verified is not None, "scope_changes": state_counts},
        "projects_scanned": scanned, "skipped_projects": skipped,
        "hits": hits, "files": files,
        "summary": {"total_hits": len(hits), "verified_records": verified_count,
                    "insufficient_records": len(hits) - verified_count,
                    "projects_with_hits": len({hit["project"] for hit in hits}), "hit_files": len(files),
                    "hit_fields": {field: len(hits)} if hits else {}, "invalid_receipts": len(invalid_receipts)},
        "invalid_receipts": invalid_receipts,
        "network_requests": 0, "applied": False, "execution_authorized": False,
        "note": "仅反查明确选定项目中引用本来源任务的收据；同名但未引用的事实不命中，证据不足单独列示。",
    }
    if output is not None:
        target = Path(output).absolute()
        if not target.parent.is_dir():
            raise ValueError("召回报告目录不存在")
        _write(report, target)
    return report
