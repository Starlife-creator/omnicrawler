"""Seal one completed formal delivery as a reusable template producer receipt."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from pathlib import Path
from typing import Any

import yaml

from ..core.config import AppConfig
from ..core.utils import atomic_write, json_text, utcnow
from ..pipeline.export_receipts import export_receipts_match

FORMAL_RECEIPT_KIND = "formal_delivery_v1"
_RUN_ID = re.compile(r"[a-f0-9]{32}")
_HEX = re.compile(r"[a-f0-9]{64}")
_OUTPUT_NAMES = {"summary": "summary.json", "jsonl": "records.jsonl", "csv": "records.csv",
                 "xlsx": "extraction_results.xlsx"}


def config_digest(config: AppConfig) -> str:
    return hashlib.sha256(json.dumps(config.raw, sort_keys=True, default=str).encode()).hexdigest()


def _load_json_object(raw: str | None, what: str) -> dict[str, Any]:
    try:
        value = json.loads(raw or "")
    except (TypeError, ValueError, json.JSONDecodeError):
        raise ValueError(f"{what}不是有效的 JSON") from None
    if not isinstance(value, dict):
        raise ValueError(f"{what}格式无效")
    return value


def _delivery_receipt(config: AppConfig, result: dict[str, Any], proof: dict[str, Any]) -> str:
    receipts = proof.get("output_receipts")
    files, outputs = result.get("files"), config.section("outputs")
    if not isinstance(files, dict) or not isinstance(receipts, dict) or len(files) != len(receipts):
        raise ValueError("正式交付文件清单不完整")
    output = config.workspace.resolve() / "output"
    for key, name in _OUTPUT_NAMES.items():
        if key == "summary" or outputs.get(key):
            if files.get(key) != str(output / name):
                raise ValueError("正式交付文件清单与当前配置不符")
    if not export_receipts_match(config.workspace, result, receipts):
        raise ValueError("正式交付已被替换、缺失或不完整")
    saved = yaml.safe_load((output / "summary.json").read_text(encoding="utf-8"))
    if not isinstance(saved, dict) or not isinstance(saved.get("files"), dict):
        raise ValueError("正式交付摘要无效")
    expected = {**saved, "files": {**saved["files"], "summary": files["summary"]}}
    if expected != result:
        raise ValueError("正式交付摘要与导出回执不一致")
    return hashlib.sha256(json_text([str(result.get("run_id", "")), receipts]).encode()).hexdigest()


def _versions(summary: Mapping[str, Any]) -> dict[str, Any]:
    plugins = summary.get("plugins")
    plugins = plugins if isinstance(plugins, Mapping) else {}
    names = [str(item) for item in plugins.get("plugins", []) if isinstance(item, str)]
    details = plugins.get("plugin_details", [])
    components = []
    if isinstance(details, list):
        for item in details:
            if isinstance(item, Mapping) and item.get("name") and item.get("version"):
                components.append({"name": str(item["name"]), "version": str(item["version"])})
    from .._version import __version__
    return {"core": __version__, "plugins": names, "components_consistent": True,
            "components": components}


def formal_run_reference(config: AppConfig, run_id: str) -> dict[str, Any]:
    """Build a bounded producer reference only from a succeeded formal delivery run."""
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
        raise ValueError("请指定正式运行 ID（32 位十六进制）")
    database = config.workspace / "state.sqlite3"
    if not database.is_file():
        raise ValueError("找不到本任务的状态数据库")
    try:
        uri = database.resolve(strict=True).as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            row = connection.execute(
                "SELECT status, finished_at, summary_json, config_path FROM runs WHERE run_id=?", (run_id,),
            ).fetchone()
            if row is None:
                raise ValueError("找不到该正式运行；试跑或别的任务的运行 ID 不能绑定")
            if row["status"] != "succeeded" or not row["finished_at"]:
                raise ValueError("只有成功终结的正式运行可绑定模板")
            summary = _load_json_object(row["summary_json"], "运行摘要")
            if summary.get("run_id") != run_id or summary.get("status") != "succeeded":
                raise ValueError("运行摘要与正式运行不一致")
            if summary.get("errors") or type(summary.get("processed")) is not int or summary["processed"] < 1 \
                    or type(summary.get("records")) is not int or summary["records"] < 1:
                raise ValueError("正式运行未成功处理并交付任何记录")
            setup_row = connection.execute(
                "SELECT payload_json FROM stage_checkpoints WHERE run_id=? AND stage='setup' "
                "AND idempotency_key='setup' AND status='succeeded'", (run_id,),
            ).fetchone()
            if setup_row is None:
                raise ValueError("运行缺少实际生产者设置记录")
            setup = _load_json_object(setup_row["payload_json"], "运行设置")
            config_sha = config_digest(config)
            if setup.get("config_sha256") != config_sha:
                raise ValueError("该运行不是当前配置的正式生产者，请重新运行")
            commit = connection.execute(
                "SELECT result_json FROM export_commits WHERE run_id=? AND exporter='default' "
                "AND status='succeeded' AND idempotency_key=?", (run_id, run_id + ":export:default"),
            ).fetchone()
            if commit is None:
                raise ValueError("正式运行没有已完成的默认交付回执")
            result = _load_json_object(commit["result_json"], "交付回执")
            proof_row = connection.execute(
                "SELECT payload_json FROM stage_checkpoints WHERE run_id=? AND stage='export_input' "
                "AND idempotency_key=? AND status='succeeded'", (run_id, run_id + ":export:default"),
            ).fetchone()
            if proof_row is None:
                raise ValueError("正式运行缺少输入证明，不能封存交付")
            proof = _load_json_object(proof_row["payload_json"], "交付输入证明")
            responses = connection.execute(
                "SELECT request_fingerprint, content_sha256, fetched_at FROM responses "
                "WHERE run_id=? ORDER BY id", (run_id,),
            ).fetchall()
    except (sqlite3.Error, OSError, yaml.YAMLError):
        raise ValueError("无法只读核对正式运行与交付，未封存回执") from None
    if result.get("run_id") != run_id or result.get("records") != summary["records"] \
            or result.get("responses") != summary["processed"]:
        raise ValueError("正式交付回执与运行摘要不一致")
    delivery_sha = _delivery_receipt(config, result, proof)
    samples = [{"request_fingerprint": str(item[0]), "content_sha256": str(item[1]), "fetched_at": str(item[2])}
               for item in responses[:20]]
    if not samples or any(not _HEX.fullmatch(item["request_fingerprint"])
                          or not _HEX.fullmatch(item["content_sha256"]) for item in samples):
        raise ValueError("正式运行缺少可核对来源的响应样本")
    reference = {"format": 1, "kind": FORMAL_RECEIPT_KIND, "config_sha256": config_sha,
                 "captured_at": utcnow(), "run_id": run_id, "producer_run_id": run_id,
                 "delivery_sha256": delivery_sha, "samples": samples, "sample_count": len(responses),
                 "summary": {key: summary.get(key) for key in ("status", "processed", "records", "errors")},
                 "versions": _versions(summary), "plan_hash": str(setup.get("plan_hash") or ""),
                 "decision": "matched", "historical_reference_only": True}
    return reference


def seal_formal_run(config: AppConfig, run_id: str, proof_path: Path, *, force: bool = False) -> dict[str, Any]:
    """Write the original formal-producer receipt once; capture() can consume only this file."""
    reference = formal_run_reference(config, run_id)
    proof_path = proof_path.expanduser().resolve()
    if proof_path.exists() and not force:
        raise FileExistsError("正式回执文件已存在；请选择新文件，避免覆盖原始封存回执")
    payload = json.dumps(reference, ensure_ascii=False, indent=2, default=str).encode("utf-8")
    proof_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(proof_path, payload)
    return {"receipt": str(proof_path), "sha256": hashlib.sha256(payload).hexdigest(),
            "producer_run_id": run_id, "delivery_sha256": reference["delivery_sha256"],
            "records": reference["summary"]["records"], "samples": len(reference["samples"])}


def validate_formal_receipt(proof: Any) -> None:
    """Structural gate consumed by capture(); it is evidence, never an access grant or a signature."""
    if not isinstance(proof, Mapping) or proof.get("kind") != FORMAL_RECEIPT_KIND \
            or proof.get("format") != 1 or proof.get("historical_reference_only") is not True:
        raise ValueError("正式回执格式无效")
    run_id, producer = proof.get("run_id"), proof.get("producer_run_id")
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id) or producer != run_id:
        raise ValueError("正式回执的生产者运行 ID 无效")
    if not isinstance(proof.get("delivery_sha256"), str) or not _HEX.fullmatch(proof["delivery_sha256"]) \
            or not isinstance(proof.get("config_sha256"), str) or not _HEX.fullmatch(proof["config_sha256"]):
        raise ValueError("正式回执缺少配置或交付摘要")
    samples = proof.get("samples")
    if not isinstance(samples, list) or not 1 <= len(samples) <= 20 or any(
            not isinstance(item, Mapping) or not _HEX.fullmatch(str(item.get("request_fingerprint", "")))
            or not _HEX.fullmatch(str(item.get("content_sha256", ""))) for item in samples):
        raise ValueError("正式回执来源快照摘要格式无效")
    summary = proof.get("summary")
    if not isinstance(summary, Mapping) or summary.get("status") != "succeeded" \
            or type(summary.get("processed")) is not int or summary["processed"] < 1 \
            or type(summary.get("records")) is not int or summary["records"] < 1:
        raise ValueError("正式回执缺少成功的正式生产者摘要")


__all__ = ["FORMAL_RECEIPT_KIND", "config_digest", "formal_run_reference", "seal_formal_run",
           "validate_formal_receipt"]
