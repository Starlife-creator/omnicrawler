"""Fresh local starter and evidence-bound next steps for a saved task."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any

import yaml

from ..core.collection_contract import collection_reference
from ..core.config import AppConfig, load_config
from ..core.utils import atomic_write_text
from ..security.paths import require_workspace_path
from .workflow_diagnostics import describe


def create_starter(parent: Path) -> Path:
    parent = parent.expanduser().resolve()
    parent.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="starter-", dir=parent))
    data = root / "items.json"
    data.write_text(json.dumps({"items": [{"name": "苹果", "price": 0, "in_stock": False},
                                          {"name": "香蕉", "price": 22, "in_stock": True},
                                          {"name": "樱桃", "price": 33, "in_stock": True}]}, ensure_ascii=False), encoding="utf8")
    config = root / "starter.yaml"
    raw = {"project": {"name": "离线入门", "task_id": uuid.uuid4().hex, "workspace": str(root / "work")},
           "source": {"kind": "file", "local_root": str(root), "local_files": [data.name], "seeds": [data.as_uri()]}, "crawl": {"max_pages": 1, "concurrency": 1},
           "extract": {"mode": "json", "item_path": "$.items[*]", "fields": {
               "name": {"path": "name"}, "price": {"path": "price"}, "in_stock": {"path": "in_stock"}}},
           "ai": {"mode": "disabled"}, "download": {"enabled": False}, "processors": {"pdf": {"enabled": False}},
           "outputs": {"jsonl": True, "csv": True, "xlsx": True, "privacy": {}}}
    atomic_write_text(config, yaml.safe_dump(raw, allow_unicode=True, sort_keys=False))
    load_config(config)
    return config


_READBACK_LIMIT = 4 * 1024 * 1024


def _readback(config: AppConfig, run_id: str) -> dict[str, Any]:
    """Check a small default JSONL against its run receipt, without reporting values."""
    states = {"format": "jsonl", "semantic_review": "not_performed"}
    if not config.section("outputs").get("jsonl", True):
        return {**states, "state": "not_enabled"}
    try:
        workspace = config.workspace.resolve(strict=True)
        db = require_workspace_path(workspace / "state.sqlite3", root=workspace)
        if db != workspace / "state.sqlite3":
            return {**states, "state": "receipt_unavailable"}
        uri = db.as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as connection:
            row = connection.execute(
                """
                SELECT e.result_json, s.payload_json FROM export_commits e
                JOIN stage_checkpoints s ON s.run_id=e.run_id AND s.idempotency_key=e.idempotency_key
                WHERE e.run_id=? AND e.idempotency_key=? AND e.exporter='default' AND e.status='succeeded'
                  AND s.status='succeeded' AND s.stage='export_input'
                  AND length(e.result_json)<=? AND length(s.payload_json)<=?
                """, (run_id, f"{run_id}:export:default", _READBACK_LIMIT, _READBACK_LIMIT),
            ).fetchone()
        if row is None:
            return {**states, "state": "receipt_unavailable"}
        result, receipt = map(json.loads, row)
        path = workspace / "output" / "records.jsonl"
        if result.get("run_id") != run_id or result.get("files", {}).get("jsonl") != str(path):
            return {**states, "state": "not_canonical"}
        expected = receipt.get("output_receipts", {}).get(path.name, {})
        size, digest = expected.get("size"), expected.get("sha256")
        if type(size) is not int or size < 0 or not isinstance(digest, str):
            return {**states, "state": "receipt_unavailable"}
        if size > _READBACK_LIMIT:
            return {**states, "state": "beyond_readback_limit"}
        if require_workspace_path(path, root=workspace) != path:
            return {**states, "state": "missing_or_changed"}
        try:
            with path.open("rb") as stream:
                raw = stream.read(size + 1)
        except OSError:
            return {**states, "state": "missing_or_changed"}
        if len(raw) != size or hashlib.sha256(raw).hexdigest() != digest:
            return {**states, "state": "missing_or_changed"}
        count = 0
        for line in raw.splitlines():
            record = json.loads(line)
            if (not isinstance(record, dict) or record.get("run_id") != run_id
                    or not isinstance(record.get("data"), dict)):
                return {**states, "state": "receipt_unavailable"}
            count += 1
        if type(result.get("records")) is not int or result["records"] != count:
            return {**states, "state": "receipt_unavailable"}
        return {**states, "state": "verified", "records": count}
    except (AttributeError, OSError, RecursionError, RuntimeError, sqlite3.Error, TypeError, ValueError):
        return {**states, "state": "receipt_unavailable"}


def progress(config: AppConfig) -> dict[str, Any]:
    observed = describe(config)
    runtime, trial = observed["runtime"], observed["trial"]
    trial_state = "passed" if trial["state"] == "matching_history" else "stale" if trial["state"] == "stale_or_incomplete" else "pending"
    run_state = "passed" if runtime.get("status") == "succeeded" and runtime.get("config_match") == "matching" else "stale" if runtime.get("config_match") == "stale" else "pending"
    extract = config.section("extract")
    # An explicit JSON object-array contract selects complete records, not
    # unfinished selectors. Never let this replace a request for named fields.
    whole_objects = (extract.get("mode") == "json" and not extract.get("fields")
                     and not config.section("task").get("requested_fields")
                     and collection_reference(extract) is not None)
    runtime_id = runtime.get("run_id")
    readback = (_readback(config, runtime_id) if run_state == "passed" and isinstance(runtime_id, str)
                else {"state": "not_run", "semantic_review": "not_performed"})
    delivery_state = "awaiting_user_review" if run_state == "passed" else "pending"
    delivery_action = "到结果页核对记录，再打开 CSV / Excel；仅运行成功不代表人工核对完成。"
    if readback["state"] == "missing_or_changed":
        delivery_state = "repair_delivery"
        delivery_action = "本次 JSONL 交付文件已缺失或变化；请核对或按本次运行重新导出，不要用旧文件代替。"
    steps = [
        {"step": "fields", "state": "passed" if extract.get("fields") or whole_objects else "pending", "action": "在工作台检查来源、范围、字段与交付设置，并保存配置。"},
        {"step": "trial", "state": trial_state, "action": "点击小样本试跑，核对字段样例；修改规则后重新试跑。"},
        {"step": "run", "state": run_state, "action": "试跑通过后开始全量运行；失败时按诊断修复或登录后恢复。"},
        {"step": "delivery", "state": delivery_state, "action": delivery_action},
    ]
    next_step = next(item for item in steps if item["state"] != "passed")
    return {"config": str(config.path), "steps": steps, "next_step": next_step, "output_directory": str(config.workspace / "output"),
            "run_id": runtime_id, "delivery_readback": readback, "note": "进度依据当前配置对应的持久化证据；交付人工核对不自动标为完成。"}
