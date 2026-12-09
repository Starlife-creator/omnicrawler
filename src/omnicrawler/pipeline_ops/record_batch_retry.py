"""Scoped retry of failed local batch inputs, without replaying the shared frontier.

A reused projection is a new delivery of a prior observation, never a new
fetch. Its records keep their original producer proof and link to the parent.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from typing import Any

from ..core.models import CrawlRequest, ExtractedRecord, ProjectedRecordRequest
from ..core.plugin_record_batch import IDENTITY_FIELD, BatchProducer, batch_selection
from ..core.record_storage_identity import storage_identity
from ..core.utils import utcnow
from ..pipeline.record_ingress import accept_main_records
from ..plugins.plugin_subprocess_adapter import SubprocessProcessorAdapter
from ..sources import local_files
from .record_batch_delivery import BATCH_EXPORT_INCOMPLETE, batch_input_manifest

_FALLBACK = "不能仅补跑失败输入：{}。请使用原任务配置完整重跑；旧交付未修改。"


def _require(condition: Any, reason: str) -> None:
    if not condition:
        raise ValueError(_FALLBACK.format(reason))


def _payload(state: Any, run: str, stage: str, key: str) -> dict[str, Any]:
    row = state.checkpoint(run, stage, key) or {}
    return row.get("payload", {}) if row.get("status") == "succeeded" else {}


def _source_key(producer: BatchProducer, dataset: str, fp: str, digest: str) -> str:
    encoded = json.dumps(["plugin-batch-v1", producer.plugin_id, dataset, fp, digest],
                         ensure_ascii=False, separators=(",", ":")).encode()
    return "plugin-v1:" + hashlib.sha256(encoded).hexdigest()


def _input_hash(config: Any, request: CrawlRequest) -> str:
    # Use the ordinary explicit-local-file path, size and link checks; never
    # dereference a path from an old response, receipt or a caller's run ID.
    try:
        return local_files.fetch(config, request).content_hash
    except (ValueError, OSError):
        raise ValueError(_FALLBACK.format("无法重新核对已选择文件的内容")) from None


def _verified_rows(
    host: Any, parent: str, fp: str, receipt: dict, digest: str, producer: BatchProducer, dataset: str,
) -> list[tuple[str, ExtractedRecord]]:
    state = host.state
    source = "urn:omnicrawler:input:" + fp
    kind = f"plugin.{producer.plugin_id}.{dataset}"
    ids = receipt.get("record_ids")
    if not isinstance(ids, list):
        raise ValueError(_FALLBACK.format("已接收记录清单或生产者不匹配"))
    _require(0 < len(ids) <= 500 and all(isinstance(i, str) for i in ids)
             and len(set(ids)) == len(ids) and receipt.get("identity_field") == IDENTITY_FIELD
             and receipt.get("producer_sha256") == producer.entry_sha256, "已接收记录清单或生产者不匹配")
    rows = {r["record_id"]: r for r in state.rows(
        "SELECT record_id,source_url,record_type,data_json,evidence_json FROM records "
        "WHERE run_id=? AND request_fingerprint=?", (parent, fp))}
    _require(set(rows) == set(ids), "成功来源此前接收的记录已不完整")
    copied = _payload(state, parent, "plugin_batch_reuse", fp)
    bound: list[tuple[str, ExtractedRecord]] = []
    for index, rid in enumerate(ids, 1):
        row = rows[rid]
        data, evidence = json.loads(row["data_json"]), json.loads(row["evidence_json"])
        _require(isinstance(data, dict) and isinstance(evidence, dict), "无法验证原始记录")
        slot = data.get(IDENTITY_FIELD)
        proof = evidence.get("plugin_batch")
        _require(isinstance(slot, str) and len(slot) == 64 and isinstance(proof, dict)
                 and row["source_url"] == source and row["record_type"] == kind, "原始记录来源不完整")
        origin = proof.get("run_id")
        expected = {"producer": producer.plugin_id, "version": producer.version, "entry_sha256": producer.entry_sha256,
                    "dataset": dataset, "request_fingerprint": fp, "input_sha256": digest, "run_id": origin, "slot": slot}
        _require(proof == expected and isinstance(origin, str), "原始记录生产者、版本或输入摘要不匹配")
        record = ExtractedRecord(source, kind, data, evidence)
        rid_now, stable = storage_identity(parent, CrawlRequest(source), record, index, (IDENTITY_FIELD,))
        _require(stable and rid_now == rid, "原始记录内容或身份已被修改")
        if copied:
            reuse = evidence.get("batch_reuse")
            _require(isinstance(reuse, dict) and reuse.get("from_run_id") == copied.get("from_run_id")
                     and reuse.get("from_run_id") == _payload(state, parent, "plugin_batch_retry", "parent").get("parent_run_id")
                     and isinstance(reuse.get("origin_record_id"), str) and isinstance(reuse.get("from_record_id"), str)
                     and origin != parent, "复用记录缺少原始依据")
            previous = state.rows(
                "SELECT data_json,evidence_json FROM records WHERE run_id=? AND record_id=? AND request_fingerprint=?",
                (reuse["from_run_id"], reuse["from_record_id"], fp))
            _require(len(previous) == 1 and previous[0]["data_json"] == row["data_json"]
                     and json.loads(previous[0]["evidence_json"]).get("plugin_batch") == proof, "上一次复用来源不再一致")
            original = state.rows(
                "SELECT source_url,record_type,data_json,evidence_json FROM records WHERE run_id=? "
                "AND record_id=? AND request_fingerprint=?", (origin, reuse["origin_record_id"], fp))
            original_evidence = {k: v for k, v in evidence.items() if k != "batch_reuse"}
            _require(len(original) == 1 and original[0]["source_url"] == source and original[0]["record_type"] == kind
                     and original[0]["data_json"] == row["data_json"]
                     and json.loads(original[0]["evidence_json"]) == original_evidence, "复用来源无法追溯")
        else:
            _require(origin == parent and "batch_reuse" not in evidence, "记录没有绑定原始运行")
        bound.append((rid, record))
    return bound


def _preflight(host: Any, parent: str):
    config, state = host.config, host.state
    state._require_run_id(parent)
    selection = batch_selection(config.section("extract"))
    _require(selection and config.source_kind == "file" and config.section("source").get("local_files"),
             "要求显式本地文件与批次生产者")
    assert selection is not None
    name, dataset = selection
    plugins = config.section("plugins")
    # Do not silently synthesize quality totals, stateful hook effects, or run
    # a processing chain whose other executable bytes were never bound.
    _require(not host._transformers and not host._auth_provider and not any(host.registry.hooks.values())
             and not config.section("extract").get("fields")
             and not config.section("extract").get("scene")
             and not config.section("processors").get("pdf", {}).get("enabled")
             and not (set(plugins.get("enabled_market_plugins", [])) - {name})
             and not config.section("outputs").get("page_markdown")
             and not config.section("outputs").get("plugin_exporters")
             and config.section("outputs").get("exporter", "default") == "default"
             and not config.section("download").get("verified_pdf_manifest")
             and config.section("storage").get("objects", {}).get("backend", "local") == "local"
             and not config.section("storage").get("records", {}).get("backends")
             and not config.section("updates").get("notifications", {}).get("enabled")
             and not config.section("updates").get("notifications", {}).get("include_removed"),
             "该任务包含需要全量运行的附加处理阶段")
    try:
        adapter = host._processor(name)
        if not isinstance(adapter, SubprocessProcessorAdapter):
            raise ValueError
        producer = adapter.verified_batch_producer(selection)
    except (KeyError, ValueError):
        raise ValueError(_FALLBACK.format("当前生产者未按原契约完成验签绑定")) from None
    latest = state.rows("SELECT run_id,status,config_path FROM runs ORDER BY rowid DESC LIMIT 1")
    _require(latest and latest[0]["run_id"] == parent and latest[0]["status"] == "failed"
             and latest[0]["config_path"] == str(config.path), "只接受本工作区最近一次同一任务的失败运行")
    owner = state.rows("SELECT task_key FROM run_identities WHERE run_id=?", (parent,))
    tid = config.section("project").get("task_id")
    _require(owner and owner[0]["task_key"] == ("id:" + str(tid) if tid else "legacy:" + config.project_name),
             "任务身份与原运行不一致")
    setup = _payload(state, parent, "setup", "setup")
    seal = state.checkpoint(parent, "plugin_batch_delivery", "required") or {}
    _require(seal.get("status") == "failed" and setup.get("config_sha256") == host._diagnostic_config_digest(),
             "原任务配置不一致或不是未封存的批次失败")
    if seal.get("payload", {}).get("reason") == "retry_export_incomplete":
        raise ValueError(BATCH_EXPORT_INCOMPLETE)
    requests = {req.fingerprint: req for req in local_files.seed(config)}
    _require(requests and _payload(state, parent, "plugin_batch_inputs", "selection") == batch_input_manifest(requests),
             "选定输入与原运行不一致")
    observed = {r["fp"] for r in state.rows(
        "SELECT DISTINCT request_fingerprint AS fp FROM responses WHERE run_id=?", (parent,))}
    _require(observed <= set(requests), "此前运行还处理了所选文件以外的来源")
    good = {}
    for entity in state.rows("SELECT idempotency_key,payload_json FROM stage_checkpoints WHERE run_id=? "
                             "AND stage='projected_records' AND status='succeeded'", (parent,)):
        data = json.loads(entity["payload_json"])
        fp = data.get("request_fingerprint")
        _require(fp in requests and fp not in good, "记录清单缺失、重复或超出选择范围")
        good[fp] = (entity["idempotency_key"], data)
    errors = state.rows("SELECT request_fingerprint AS fp,stage FROM errors WHERE run_id=?", (parent,))
    failed = {row["fp"] for row in errors if row["fp"] and row["stage"] in {"fetch", "extract"}}
    _require(all((r["fp"] in failed and r["stage"] in {"fetch", "extract"})
                 or (not r["fp"] and r["stage"] == "pipeline") for r in errors), "存在非输入处理错误")
    _require(good and failed and set(requests) == set(good) | failed and not (set(good) & failed),
             "成功与失败来源不能完整、唯一地归属；请勿补猜遗漏输入")
    _require(not state.rows("SELECT 1 FROM record_edits e JOIN records r ON r.record_id=e.record_id "
                            "WHERE r.run_id=? LIMIT 1", (parent,)), "旧运行存在人工编辑")
    _require({r["fp"] for r in state.rows("SELECT DISTINCT request_fingerprint AS fp FROM records WHERE run_id=?",
                                          (parent,))} == set(good), "存在没有对应验收凭据的记录")
    verified: dict[str, tuple[str, dict[str, Any], str]] = {}
    for fp, (key, receipt) in good.items():
        digest = _input_hash(config, requests[fp])
        responses = state.rows("SELECT url,final_url,content_sha256,status_code FROM responses "
                               "WHERE run_id=? AND request_fingerprint=?", (parent, fp))
        carry = _payload(state, parent, "plugin_batch_reuse", fp)
        if carry:
            _require(not responses and carry.get("input_sha256") == digest and carry.get("request_fingerprint") == fp,
                     "复用输入已变更或存在冲突凭据")
        else:
            _require(len(responses) == 1 and responses[0]["content_sha256"] == digest
                     and responses[0]["url"] == responses[0]["final_url"] == requests[fp].url
                     and responses[0]["status_code"] == 200, "此前成功的文件已变化或缺少真实响应")
        _require(key == _source_key(producer, dataset, fp, digest), "生产者/数据集/来源已变化")
        _verified_rows(host, parent, fp, receipt, digest, producer, dataset)
        verified[fp] = (key, receipt, digest)
    return requests, verified, failed, producer, dataset, setup


def run_failed_inputs(
    host: Any, parent: str, *, callback: Callable | None = None, should_stop: Callable | None = None,
) -> dict[str, Any]:
    state, config = host.state, host.config
    requests, good, failed, producer, dataset, setup = _preflight(host, parent)
    host.resource_guard.check(force=True)
    host.run_control.reset()
    host.egress.reconnect_task()
    info = {"parent_run_id": parent, "reused_sources": len(good), "retried_sources": len(failed)}
    with state.record_stage_transaction():
        run = state.start_run(config.project_name, str(config.path), task_id=str(config.section("project").get("task_id", "")))
        state.save_checkpoint(run, "plugin_batch_inputs", "selection", batch_input_manifest(requests))
        state.save_checkpoint(run, "plugin_batch_delivery", "required", {"reason": "awaiting_acceptance"}, status="pending")
        state.save_checkpoint(run, "plugin_batch_retry", "parent", info)
        state.save_checkpoint(run, "setup", "setup", {**setup, "resume": False, "retry_failed": False, "batch_retry": info})
        for fp, (key, receipt, digest) in good.items():
            rows = _verified_rows(host, parent, fp, receipt, digest, producer, dataset)
            records = []
            for rid, record in rows:
                prior = record.evidence.get("batch_reuse", {})
                record.evidence["batch_reuse"] = {"from_run_id": parent, "from_record_id": rid,
                                                  "origin_record_id": prior.get("origin_record_id", rid)}
                records.append(record)
            req = ProjectedRecordRequest(records[0].source_url, _fingerprint_pin=fp, source_key=key,
                                         record_keys=tuple(r.data[IDENTITY_FIELD] for r in records))
            accept_main_records(host, run, req, records, processor=producer.plugin_id,
                                deduplicate_by=(IDENTITY_FIELD,), producer_digest=producer.entry_sha256)
            state.save_checkpoint(run, "plugin_batch_reuse", fp, {
                "request_fingerprint": fp, "input_sha256": digest, "from_run_id": parent,
            })
    processed = attempted = 0
    try:
        host.registry.bind_plugin_run(run)
        host._emit("before_run", run_id=run, resume=False, retry_failed=False)
        for fp, request in requests.items():
            if fp not in failed:
                continue
            if not host.run_control.wait_if_paused() or (should_stop and should_stop()):
                raise ValueError("已取消批次补跑，原交付保持不变")
            host.resource_guard.check()
            stage = "fetch"
            attempted += 1
            try:
                result = host._fetch_checked(run, request)
                stage = "extract"
                host._handle_result(run, result, 0, discover=False)
                processed += 1
            except Exception as exc:
                state.add_error(run, request, stage, exc, retryable=False)
        # Before sealing compare every accepted response to the current local
        # bytes; changing a source while another one ran is not a full snapshot.
        if not state.stats(run).get("errors"):
            accepted = {r["fp"]: r["digest"] for r in state.rows(
                "SELECT request_fingerprint AS fp,content_sha256 AS digest FROM responses WHERE run_id=?", (run,))}
            _require(all(_input_hash(config, req) == (good[fp][2] if fp in good else accepted.get(fp))
                         for fp, req in requests.items()), "补跑期间输入发生变化")
        summary = host._stage_exports(run, "failed" if state.stats(run).get("errors") else "succeeded",
                                      processed, None, callback)
    except (Exception, KeyboardInterrupt) as exc:
        # A consumer callback can fail *after* a successful durable commit.
        # Never roll that run back to failure or report an impossible transition.
        current = state.rows("SELECT status FROM runs WHERE run_id=?", (run,))[0]["status"]
        if current in {"succeeded", "partial_success"}:
            raise
        info = {**info, "retried_sources": attempted}
        state.save_checkpoint(run, "plugin_batch_retry", "parent", info)
        # Source failures don't enter publication. Once validation permitted
        # export, a later exporter or filesystem error is separately reported;
        # don't claim files stayed unchanged or leave a failed run exportable.
        entered_export = (state.checkpoint(run, "plugin_batch_delivery", "required") or {}).get("status") == "succeeded"
        reason = "retry_export_incomplete" if entered_export else "retry_unsealed"
        state.save_checkpoint(run, "plugin_batch_delivery", "required", {"reason": reason}, status="failed")
        if isinstance(exc, Exception):
            state.add_error(run, None, "pipeline", exc, retryable=False)
        state.finish_run(run, "cancelled" if isinstance(exc, KeyboardInterrupt) else "failed",
                         {"run_id": run, "processed": processed, "batch_retry": info, **state.stats(run)})
        raise
    return summary


def settle_retried_frontier(state: Any, run_id: str) -> None:
    """Update only actually refetched rows, after the full export succeeded."""
    with state.record_stage_transaction():
        # There are no fabricated responses for reused sources. No reset or
        # claim touches unrelated pending/failed/completed rows in this workspace.
        state.conn.execute(
            "UPDATE frontier SET status='done',last_error=NULL,updated_at=? WHERE status='failed' "
            "AND fingerprint IN (SELECT request_fingerprint FROM responses WHERE run_id=?)", (utcnow(), run_id))
