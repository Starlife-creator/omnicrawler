"""Compare local conditional branches over one authorized delivery snapshot."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import tempfile
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..core.config import AppConfig
from ..core.file_lock import file_lock
from ..core.utils import json_text
from ..quality.delivery_privacy import DeliveryPrivacy
from .delivery_bundle import _MAX_PREVIEW_SCAN_ROWS, _delivery_run, _PreviewScanLimitError, _projected_rows
from .delivery_views import _MISSING, DeliveryView, _view_name, field_value, load_unique_json, parse_view


@dataclass(frozen=True, slots=True)
class _Condition:
    path: tuple[str, ...]
    op: str
    value: Any = None


def _branches(raw: bytes, view: DeliveryView) -> dict[str, tuple[_Condition, ...]]:
    manifest = load_unique_json(raw.decode("utf-8-sig"))
    if (not isinstance(manifest, dict) or set(manifest) != {"version", "branches"}
            or type(manifest.get("version")) is not int or manifest["version"] != 1
            or not isinstance(manifest["branches"], list) or not 1 <= len(manifest["branches"]) <= 8):
        raise ValueError("分支条件必须为格式 1，且包含 1–8 个分支")
    allowed = set(view.selection)
    branches: dict[str, tuple[_Condition, ...]] = {}
    names: set[str] = set()
    for branch in manifest["branches"]:
        if (not isinstance(branch, dict) or set(branch) != {"name", "conditions"}
                or not isinstance(branch["conditions"], list) or len(branch["conditions"]) > 8):
            raise ValueError("每个分支最多设置 8 个条件")
        name = _view_name(branch["name"])
        if name.casefold() in names:
            raise ValueError("分支名字不能重复")
        names.add(name.casefold())
        conditions: list[_Condition] = []
        for term in branch["conditions"]:
            if (not isinstance(term, dict) or not isinstance(term.get("path"), list)
                    or not all(isinstance(part, str) for part in term["path"])
                    or tuple(term["path"]) not in allowed or not isinstance(term.get("op"), str)):
                raise ValueError("分支只能按已选的视图字段筛选")
            path, op = tuple(term["path"]), term["op"]
            if op == "is_null" and set(term) == {"path", "op"}:
                conditions.append(_Condition(path, op))
                continue
            value = term.get("value")
            if (set(term) != {"path", "op", "value"} or op not in {"eq", "lte", "gte"}
                    or type(value) not in (str, bool, int, float)
                    or (isinstance(value, float) and not math.isfinite(value))
                    or (isinstance(value, str) and not 0 <= len(value) <= 512)
                    or (op != "eq" and type(value) not in (int, float))):
                raise ValueError("仅支持同类型等于、数值上下限或显式空值")
            conditions.append(_Condition(path, op, value))
        branches[name] = tuple(conditions)
    return branches


def _matches(row: dict[str, Any], conditions: tuple[_Condition, ...]) -> bool | None:
    unknown = False
    for condition in conditions:
        value = field_value(row, condition.path)
        if value is _MISSING or isinstance(value, str) and (value == "<redacted>" or "[REDACTED:" in value):
            unknown = True
        elif condition.op == "is_null":
            if value is not None:
                return False
        elif value is None:
            unknown = True
        elif condition.op == "eq":
            if type(value) is not type(condition.value):
                unknown = True
            elif value != condition.value:
                return False
        elif type(value) not in (int, float):
            unknown = True
        elif condition.op == "lte" and value > condition.value or condition.op == "gte" and value < condition.value:
            return False
    return None if unknown else True


def _check_parent(conn: sqlite3.Connection, config: AppConfig, run_id: str) -> str:
    """Verify the parent in the projection transaction; never infer approval from it."""
    from ..templates.capture import config_digest

    reason = "父运行与当前任务、配置或交付版本无法共同核对，请检查所选运行"
    row = conn.execute(
        """
        SELECT r.project_name, r.config_path, i.task_key, s.status,
               CASE WHEN length(CAST(s.payload_json AS BLOB))<=? THEN s.payload_json END,
               e.status, CASE WHEN length(CAST(e.result_json AS BLOB))<=? THEN e.result_json END,
               EXISTS(SELECT 1 FROM stage_checkpoints c WHERE c.run_id=r.run_id AND c.stage='setup')
        FROM runs r LEFT JOIN run_identities i ON i.run_id=r.run_id
        LEFT JOIN stage_checkpoints s ON s.run_id=r.run_id AND s.stage='setup' AND s.idempotency_key='setup'
        LEFT JOIN export_commits e ON e.run_id=r.run_id AND e.exporter='default' AND e.idempotency_key=?
        WHERE r.run_id=?
        """, (1024**2, 4 * 1024**2, f"{run_id}:export:default", run_id),
    ).fetchone()
    task_id = config.section("project").get("task_id")
    expected = "id:" + task_id if task_id else "legacy:" + config.project_name
    if not row or row[:3] != (config.project_name, str(config.path), expected):
        raise ValueError(reason)
    # Check only IDs in the same bounded prefix as _projected_rows, never edit values.
    limit = _MAX_PREVIEW_SCAN_ROWS + 1
    count, edited = conn.execute(
        """
        SELECT COUNT(*), MAX(changed) FROM (
            SELECT EXISTS(SELECT 1 FROM record_edits e WHERE e.record_id=r.record_id) AS changed
            FROM records r WHERE r.run_id=? ORDER BY r.created_at, r.record_id LIMIT ?
        )
        """, (run_id, limit),
    ).fetchone()
    if edited:
        raise ValueError("父运行有人工更正，无法按原交付快照预览分支")
    if not task_id and not row[7] and row[5] is None:
        # Legacy export keys are not necessarily canonical; only test for existence, never enumerate runs.
        if conn.execute(
            "SELECT 1 FROM stage_checkpoints WHERE run_id=? AND stage IN ('export', 'export_input') LIMIT 1",
            (run_id,),
        ).fetchone() or conn.execute("SELECT 1 FROM export_commits LIMIT 1").fetchone():
            raise ValueError("旧运行缺少启动凭证且工作区已有交付记录，无法确认父运行归属")
        return "legacy_unverified"
    if row[3] != "succeeded" or row[5] != "succeeded" or not row[4] or not row[6]:
        raise ValueError(reason)
    try:
        setup, delivery = load_unique_json(row[4]), load_unique_json(row[6])
    except (ValueError, RecursionError):
        raise ValueError(reason) from None
    if (not isinstance(setup, dict) or setup.get("config_sha256") != config_digest(config)
            or not isinstance(delivery, dict) or delivery.get("run_id") != run_id
            or type(delivery.get("records")) is not int or min(delivery["records"], limit) != count):
        raise ValueError(reason)
    return "matched_setup"


def preview_delivery_branches(
    database: Path, run_id: str, view: DeliveryView, conditions: Path, *, privacy: DeliveryPrivacy,
    config: AppConfig | None = None,
) -> dict[str, Any]:
    """Evaluate every branch once per scoped row, without writing or fetching."""
    with conditions.open("rb") as stream:
        raw = stream.read(64 * 1024 + 1)
    if len(raw) > 64 * 1024:
        raise ValueError("分支文件超过 64 KiB")
    branches = _branches(raw, view)
    counts = {name: {"matched": 0, "excluded": 0, "unknown": 0} for name in branches}
    snapshot = hashlib.sha256()
    seen = 0
    truncated = False
    if config is None or database.resolve(strict=True) != config.workspace.resolve(strict=True) / "state.sqlite3":
        raise ValueError("请使用父运行对应的任务配置与工作区")
    with _delivery_run(database, run_id) as (conn, receipt):
        if receipt["status"] != "succeeded":
            raise ValueError("分支预览要求成功的父运行")
        try:
            parent_check = _check_parent(conn, config, run_id)
        except sqlite3.Error:
            raise ValueError("父运行缺少可核对的配置或交付记录") from None
        with closing(_projected_rows(conn, run_id, view.selection, view.quality, privacy=privacy, preview=True)) as rows:
            try:
                for row, line in rows:
                    seen += 1
                    snapshot.update(line)
                    for name, rules in branches.items():
                        match = _matches(row, rules)
                        counts[name]["matched" if match is True else "excluded" if match is False else "unknown"] += 1
            except _PreviewScanLimitError:
                truncated = True
    digest = snapshot.hexdigest()
    return {
        "status": "branch_preview", "parent_run": receipt, "parent_config_check": parent_check, "view": view.name,
        "view_sha256": hashlib.sha256(json_text(view.to_dict()).encode()).hexdigest(),
        "conditions_sha256": hashlib.sha256(raw).hexdigest(),
        "projected_evidence_sha256": digest, "projected_rows_scanned": seen, "scan_truncated": truncated,
        "branches": counts, "network_requests": 0, "applied": False,
    }

def _branch_folder(index: int, name: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._") or "branch"
    return f"{index:02d}-{safe[:48]}"


def materialize_delivery_branches(
    database: Path, run_id: str, view: DeliveryView, conditions: Path, destination: Path, *,
    privacy: DeliveryPrivacy, config: AppConfig,
) -> dict[str, Any]:
    """Persist validated local branch filters as independent child projects.

    Each child is a complete imported project copy plus a branch definition and
    a local filtered projection. The parent database and configuration are
    read-only inputs; no network acquisition is performed.
    """
    from .workspace import WorkspaceManager
    from .workspace_import import import_package

    with conditions.open("rb") as stream:
        raw = stream.read(64 * 1024 + 1)
    if len(raw) > 64 * 1024:
        raise ValueError("分支文件超过 64 KiB")
    branches = _branches(raw, view)
    preview = preview_delivery_branches(database, run_id, view, conditions, privacy=privacy, config=config)
    target = destination.expanduser().resolve()
    if target.exists():
        raise FileExistsError("目标分支目录已存在，请另选空路径")
    target.parent.mkdir(parents=True, exist_ok=True)
    staging: Path | None = None
    children: list[dict[str, Any]] = []
    package_sha = ""
    try:
        with tempfile.TemporaryDirectory(prefix=".branch-package-", dir=target.parent) as temporary:
            package = Path(temporary) / "parent.zip"
            WorkspaceManager(config).package(package, kind="complete")
            package_sha = hashlib.sha256(package.read_bytes()).hexdigest()
            staging = Path(tempfile.mkdtemp(prefix=f".{target.name}.stage-", dir=target.parent))
            for index, (name, rules) in enumerate(branches.items(), 1):
                folder = _branch_folder(index, name)
                child_target = staging / folder
                import_package(package, child_target, expected_sha256=package_sha)
                from ..core.config import load_config
                child_config = load_config(child_target / "config.yaml")
                branch_dir = child_target / "workspace" / "branch"
                branch_dir.mkdir(parents=True, exist_ok=True)
                counts = {"matched": 0, "excluded": 0, "unknown": 0}
                digest = hashlib.sha256()
                child_db = child_config.workspace / "state.sqlite3"
                with _delivery_run(child_db, run_id) as (conn, _receipt):
                    with closing(_projected_rows(conn, run_id, view.selection, view.quality,
                                                 privacy=privacy, preview=True)) as rows:
                        with (branch_dir / "records.jsonl").open("xb") as out:
                            try:
                                for row, line in rows:
                                    state = _matches(row, rules)
                                    if state is True:
                                        counts["matched"] += 1
                                        out.write(line)
                                        digest.update(line)
                                    elif state is False:
                                        counts["excluded"] += 1
                                    else:
                                        counts["unknown"] += 1
                            except _PreviewScanLimitError as exc:
                                raise ValueError("分支物化超过预览扫描上限") from exc
                if counts != preview["branches"][name]:
                    raise ValueError("分支物化计数与预览不一致")
                definition = {
                    "format": 1, "branch": name,
                    "conditions": [{**{"path": list(c.path), "op": c.op},
                                    **({} if c.op == "is_null" else {"value": c.value})} for c in rules],
                    "view": view.to_dict(), "view_sha256": preview["view_sha256"],
                    "conditions_sha256": preview["conditions_sha256"],
                    "parent_run_id": run_id,
                }
                (branch_dir / "definition.json").write_text(
                    json_text(definition) + "\n", encoding="utf-8")
                summary = {
                    "format": "omnicrawler-delivery-branch-v1", "branch": name,
                    "view": view.name, "view_sha256": preview["view_sha256"],
                    "conditions_sha256": preview["conditions_sha256"],
                    "parent_run_id": run_id, "counts": counts, "records": counts["matched"],
                    "records_sha256": digest.hexdigest(), "network_requests": 0,
                }
                (branch_dir / "summary.json").write_text(
                    json_text(summary) + "\n", encoding="utf-8")
                children.append({"branch": name, "folder": folder, "path": str(child_target),
                                 "records": counts["matched"], "counts": counts,
                                 "definition": str(branch_dir / "definition.json"),
                                 "summary": str(branch_dir / "summary.json")})
            staging.rename(target)
            staging = None
            for child in children:
                folder = child["folder"]
                child["path"] = str(target / folder)
                child["definition"] = str(target / folder / "workspace" / "branch" / "definition.json")
                child["summary"] = str(target / folder / "workspace" / "branch" / "summary.json")
    finally:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)
    return {
        "status": "branches_materialized", "destination": str(target),
        "parent_run": preview["parent_run"], "view": view.name,
        "view_sha256": preview["view_sha256"], "conditions_sha256": preview["conditions_sha256"],
        "package_sha256": package_sha, "branches": children,
        "network_requests": 0, "parent_applied": False,
    }

def refresh_delivery_branch(
    config: AppConfig, run_id: str, *, privacy: DeliveryPrivacy | None = None,
) -> dict[str, Any]:
    """Recompute one persistent branch delivery from a verified child run."""
    policy = privacy or DeliveryPrivacy()
    branch_root = config.workspace / "branch"
    definition_path = branch_root / "definition.json"
    summary_path = branch_root / "summary.json"
    records_path = branch_root / "records.jsonl"
    definition = json.loads(definition_path.read_text(encoding="utf-8"))
    previous = json.loads(summary_path.read_text(encoding="utf-8"))
    if (not isinstance(definition, dict) or definition.get("format") != 1
            or not isinstance(definition.get("branch"), str)
            or not isinstance(definition.get("conditions"), list)
            or not isinstance(definition.get("view"), dict)
            or not isinstance(previous, dict)
            or previous.get("format") != "omnicrawler-delivery-branch-v1"
            or previous.get("branch") != definition["branch"]):
        raise ValueError("分支定义或现有摘要无效")
    if hashlib.sha256(records_path.read_bytes()).hexdigest() != previous.get("records_sha256"):
        raise ValueError("现有分支明细与摘要不一致，拒绝刷新")
    view = parse_view(definition["view"])
    manifest = {"version": 1, "branches": [{"name": definition["branch"], "conditions": definition["conditions"]}]}
    database = config.workspace / "state.sqlite3"
    with tempfile.TemporaryDirectory(prefix=".branch-refresh-", dir=branch_root) as temporary:
        conditions = Path(temporary) / "conditions.json"
        conditions.write_text(json_text(manifest), encoding="utf-8")
        preview = preview_delivery_branches(database, run_id, view, conditions, privacy=policy, config=config)
        rules = _branches(conditions.read_bytes(), view)[definition["branch"]]
        counts = {"matched": 0, "excluded": 0, "unknown": 0}
        digest = hashlib.sha256()
        staged_records = Path(temporary) / "records.jsonl"
        with _delivery_run(database, run_id) as (conn, _receipt):
            with closing(_projected_rows(conn, run_id, view.selection, view.quality, privacy=policy, preview=True)) as rows:
                with staged_records.open("xb") as out:
                    try:
                        for row, line in rows:
                            state = _matches(row, rules)
                            if state is True:
                                counts["matched"] += 1
                                out.write(line)
                                digest.update(line)
                            elif state is False:
                                counts["excluded"] += 1
                            else:
                                counts["unknown"] += 1
                    except _PreviewScanLimitError as exc:
                        raise ValueError("分支刷新超过预览扫描上限") from exc
        if counts != preview["branches"][definition["branch"]]:
            raise ValueError("分支刷新计数与预览不一致")
        summary = {
            **previous, "view": view.name, "view_sha256": preview["view_sha256"],
            "source_run_id": run_id, "counts": counts, "records": counts["matched"],
            "records_sha256": digest.hexdigest(), "network_requests": 0,
        }
        staged_summary = Path(temporary) / "summary.json"
        staged_summary.write_text(json_text(summary) + "\n", encoding="utf-8")
        with file_lock(branch_root.parent / ".branch-refresh.lock"):
            latest = json.loads(summary_path.read_text(encoding="utf-8"))
            original_records = records_path.read_bytes()
            if (latest != previous
                    or hashlib.sha256(original_records).hexdigest() != latest.get("records_sha256")):
                raise ValueError("分支交付在刷新期间已变化或摘要不符，请重新预览后重试")
            os.replace(staged_records, records_path)
            try:
                os.replace(staged_summary, summary_path)
            except BaseException:
                # The second replace is the generation switch.  If it fails, restore the
                # old detail bytes so readers still see one complete old generation.
                restore = Path(temporary) / "records.restore"
                restore.write_bytes(original_records)
                os.replace(restore, records_path)
                raise
    return {
        "status": "branch_refreshed", "branch": definition["branch"],
        "source_run_id": run_id, "counts": counts, "records": counts["matched"],
        "records_sha256": summary["records_sha256"], "network_requests": 0,
    }
