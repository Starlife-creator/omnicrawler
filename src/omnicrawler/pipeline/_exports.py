"""Export mixin: run exporters, assemble run summary and persist it."""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

from ..core.export_policy import (
    configured_exporters,
    optional_exporters,
    retain_verified_previous_requested,
    verify_artifact_report_requested,
    verify_jsonl_requested,
    verify_records_csv_requested,
    verify_records_parquet_requested,
    verify_records_xlsx_requested,
)
from ..core.file_lock import file_lock
from ..core.run_state import SUCCESS_RUN_STATES
from ..core.utils import atomic_write, json_text
from ..plugins.plugin_runtime import run_exporter
from ..quality.artifact_integrity import verify_artifacts
from ..quality.delivery_privacy import DeliveryPrivacy, delivery_privacy, delivery_privacy_session
from ..runtime.resource_profiles import profile_for
from ..runtime.run_control import DeliveryClaim, DeliveryConflictError
from ..security.paths import require_workspace_path
from ..state import StateStore
from ._mixin_base import _PipelineBase
from .delivery_cutoff import (
    ConfirmedDelivery,
    DeliveryCutoff,
    DeliveryStoppedError,
    DeliveryWorkspaceLimitError,
)
from .export_receipts import capture_export_receipts, export_receipts_match
from .exporters import _DeliveryReceiptUnknownError, _observed_export, export_all
from .primary_delivery_custody import guard_configured_primary
from .record_readback import ReadbackSurface, observe_readbacks


def _as_int(value: object) -> int:
    """宽容取整（审计 W6.4）：插件写入非数字 `endpoints` 时，此前 `int()` 会在**汇总阶段**
    抛 ValueError，把整次导出打断；这里退化成 0，让导出照常完成。
    """
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _export_error_code(exc: Exception) -> str:
    """Do not echo arbitrary plugin text, record values, paths or credentials in receipts."""
    code = str(exc).partition(":")[0]
    if code in {"E_CONTRACT", "E_PERMISSION", "E_QUOTA", "E_RESOURCE", "E_INTERNAL", "E_EGRESS_BLOCKED",
                "E_UNSUPPORTED_ENV"}:
        return code
    return "invalid_input" if isinstance(exc, ValueError) else "exporter_failed"


def _checked_warm_readback_result(
    cached: dict[str, Any] | None, commit: dict[str, Any] | None,
    checkpoint: dict[str, Any] | None, current_checkpoint: dict[str, Any] | None,
) -> dict[str, Any]:
    """Return only the exact readback result whose file receipts already matched."""
    if cached is not None and commit is not None and isinstance(cached.get("result"), dict):
        try:
            # Dict equality conflates literal False, 0, and 0.0 in nested receipts.
            unchanged = (json_text(commit) == json_text(cached)
                         and json_text(current_checkpoint) == json_text(checkpoint))
        except (TypeError, ValueError, RecursionError):
            unchanged = False
        if unchanged:
            return cached["result"]
    raise RuntimeError("默认导出回执已变化，请重新核对交付")


def _require_prior_binary_readback_input(
    run_id: str, commit: dict[str, Any], checkpoint: dict[str, Any] | None,
) -> None:
    """An absent/failed prior proof cannot justify refreshing a successful export."""
    payload = checkpoint["payload"] if checkpoint and checkpoint["status"] == "succeeded" else None
    fingerprint = payload.get("fingerprint") if isinstance(payload, dict) else None
    receipts = payload.get("output_receipts") if isinstance(payload, dict) else None
    result = commit.get("result")
    if (commit.get("run_id") != run_id or commit.get("exporter") != "default"
            or not isinstance(result, dict) or result.get("run_id") != run_id
            or not isinstance(receipts, dict) or not receipts
            or not isinstance(fingerprint, str) or len(fingerprint) != 64
            or any(char not in "0123456789abcdef" for char in fingerprint)):
        raise RuntimeError("已成功导出的原输入回执不可核验，未刷新交付")


@dataclass
class _DefaultReceipt:
    """One key. Hash files outside the write lock; only a bounded control read overlaps commit."""

    state: StateStore
    workspace: Path
    run_id: str
    key: str
    digest: str
    fingerprint: str
    artifacts: dict[str, Any]
    protected: bool
    accepted: dict[str, Any] | None = None
    late_error: BaseException | None = None
    unresolved: bool = False
    candidate: ConfirmedDelivery | None = field(default=None, init=False, repr=False)

    def _committed(self, result: dict[str, Any], receipts: dict[str, Any]) -> bool:
        # Only a matching committed result AND its input/output proof can decide
        # a lost acknowledgment. An unreadable database is not a negative answer.
        try:
            if not self.state.conn.in_transaction:
                commit = self.state.export_commit(self.key)
                if commit and commit["run_id"] == self.run_id and commit["exporter"] == "default":
                    # A new force refresh can reclaim this key after a lost ACK.
                    # A matching result still in the row makes ownership ambiguous.
                    if commit["status"] == "running" and json_text(commit["result"]) != json_text(result):
                        return False
                    check = self.state.checkpoint(self.run_id, "export_input", self.key)
                    if (commit["status"] == "succeeded" and json_text(commit["result"]) == json_text(result)
                            and check and check["status"] == "succeeded"
                            and check["payload"] == {"fingerprint": self.fingerprint, "output_receipts": receipts}):
                        return True
        except BaseException as error:
            raise _DeliveryReceiptUnknownError("无法回读交付回执") from error
        raise _DeliveryReceiptUnknownError("无法判定交付回执是否已提交")

    def finish(self, result: dict[str, Any]) -> None:
        cutoff = DeliveryCutoff.for_run(self.state, self.run_id) if self.protected else None
        if cutoff is not None:
            # Poll only over a complete file set, before hashing any of it.
            cutoff.check(poll=True)
        if verify_artifacts(self.state, self.run_id, workspace=self.workspace) != self.artifacts:
            raise ValueError("导出过程中源文件已变化，请重新导出")
        receipts = capture_export_receipts(self.workspace, result)
        if cutoff is not None:
            cutoff.check()  # Still reversible; never reinterpret a committed success.
            self.candidate = ConfirmedDelivery(self.digest, self.fingerprint, result, receipts, self.artifacts)
        claim = DeliveryClaim(cutoff.control.path, cutoff.generation) if cutoff else None
        finish = partial(self.state.finish_export, delivery_claim=claim) if claim else self.state.finish_export
        for attempt in range(2):
            try:
                finish(self.key, result, state_digest=self.digest,
                       input_fingerprint=self.fingerprint, output_receipts=receipts)
                break
            except BaseException as error:
                if not self.protected:
                    raise
                self.unresolved = True  # An observation error cannot turn unknown into failed.
                if self._committed(result, receipts):
                    # A lost acknowledgment must not undo or relabel durable success.
                    self.late_error = error
                    break
                self.unresolved = False
                if (not isinstance(error, DeliveryConflictError) or claim is None or error.claim is not claim
                        or cutoff is None):
                    raise
                if not error.busy:
                    raise DeliveryStoppedError(cutoff) from error
                # Only after verified rollback, with neither SQLite nor the
                # store lock held. Retry the receipt, never publication or hooks.
                try:
                    with claim.hold(timeout=0.0 if attempt else 0.2):
                        pass
                except DeliveryConflictError as lost:
                    if lost.claim is claim and not lost.busy:
                        raise DeliveryStoppedError(cutoff) from lost
                    raise
                if attempt:
                    raise
                if (verify_artifacts(self.state, self.run_id, workspace=self.workspace) != self.artifacts
                        or capture_export_receipts(self.workspace, result) != receipts):
                    raise ValueError("等待交付确认时源文件或交付产物已变化，请重新导出") from error
        self.accepted = result
        self.unresolved = False


def _unchanged_verified_delivery(state: StateStore, workspace: Path, run_id: str) -> str | None:
    """Return the current verified baseline only when this run is a proved business no-op."""
    from ..services.verified_delivery import verified_rolling_delivery

    try:
        setup = state.checkpoint(run_id, "setup", "setup")
        current = setup["payload"] if setup and setup["status"] == "succeeded" else None
        if not isinstance(current, dict) or not isinstance(current.get("config_sha256"), str):
            return None
        after_rows = state.rows(
            "SELECT source_url, record_type, data_json FROM records WHERE run_id=? "
            "ORDER BY created_at, record_id", (run_id,),
        )
        if not after_rows:
            return None
        current_artifacts = verify_artifacts(state, run_id, workspace=workspace)
        if not current_artifacts.get("ok"):
            return None
        artifact_sql = ("SELECT request_fingerprint, source_url, local_path, content_type, size_bytes, sha256 "
                        "FROM run_artifacts WHERE run_id=? ORDER BY source_url, local_path, sha256")
        artifact_sig = state.rows(artifact_sql, (run_id,))
        rows = state.rows("""
            SELECT p.run_id
              FROM runs p JOIN run_identities pi ON p.run_id=pi.run_id
              JOIN run_identities ci ON ci.task_key=pi.task_key
              JOIN runs c ON ci.run_id=c.run_id
             WHERE c.run_id=? AND p.rowid<c.rowid
               AND p.status='succeeded'
             ORDER BY p.rowid DESC
        """, (run_id,))
        for row in rows:
            previous = str(row["run_id"])
            if not verified_rolling_delivery(workspace, previous):
                continue
            prior_setup = state.checkpoint(previous, "setup", "setup")
            prior = prior_setup["payload"] if prior_setup and prior_setup["status"] == "succeeded" else None
            if not isinstance(prior, dict):
                return None
            if any(prior.get(key) != current.get(key)
                   for key in ("config_sha256", "comparison_scope", "execution_plan")):
                return None
            before_rows = state.rows(
                "SELECT source_url, record_type, data_json FROM records WHERE run_id=? "
                "ORDER BY created_at, record_id", (previous,),
            )
            if before_rows != after_rows:
                return None
            prior_artifacts = verify_artifacts(state, previous, workspace=workspace)
            if not prior_artifacts.get("ok"):
                return None
            if state.rows(artifact_sql, (previous,)) != artifact_sig:
                return None
            return previous
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, RuntimeError):
        return None
    return None


class _PipelineExports(_PipelineBase):
    def _run_exports(self, run_id: str, *, force: bool = False, retry_exporter: str | None = None) -> dict[str, Any]:
        from ..pipeline_ops.record_batch_delivery import checked_batch_export
        checked_batch_export(self.config, self.state, run_id)
        if self._native_sse_response_policy and self._native_sse_response_policy.identity:
            from .ordered_sse import require_ordered_export_candidate

            require_ordered_export_candidate(self.state, run_id)
        privacy = delivery_privacy(self.config)
        with delivery_privacy_session(privacy), observe_readbacks():
            return self._run_configured_exports(run_id, force=force, privacy=privacy, retry_exporter=retry_exporter)

    def _run_configured_exports(self, run_id: str, *, force: bool, privacy: DeliveryPrivacy,
                                retry_exporter: str | None = None) -> dict[str, Any]:
        self._failed_delivery = None
        outputs = self.config.section("outputs")
        names = configured_exporters(outputs)
        primary = names[0]
        options_by_name = outputs.get("exporter_options", {})
        if not isinstance(options_by_name, dict):
            raise TypeError("outputs.exporter_options must be a mapping")
        verify_jsonl = verify_jsonl_requested(outputs)
        if verify_jsonl and self.registry.exporters.get("default") is not export_all:
            raise ValueError("outputs.verify_jsonl 仅支持内置主导出器 default")
        verify_csv = verify_records_csv_requested(outputs)
        if verify_csv and self.registry.exporters.get("default") is not export_all:
            raise ValueError("outputs.verify_records_csv 仅支持内置主导出器 default")
        verify_xlsx = verify_records_xlsx_requested(outputs)
        if verify_xlsx and self.registry.exporters.get("default") is not export_all:
            raise ValueError("outputs.verify_records_xlsx 仅支持内置主导出器 default")
        verify_parquet = verify_records_parquet_requested(outputs)
        if verify_parquet and self.registry.exporters.get("default") is not export_all:
            raise ValueError("outputs.verify_records_parquet 仅支持内置主导出器 default")
        verify_report = verify_artifact_report_requested(outputs)
        if verify_report and self.registry.exporters.get("default") is not export_all:
            raise ValueError("outputs.verify_artifact_report 仅支持内置主导出器 default")
        optional = optional_exporters(outputs)
        if self.config.section("plugins").get("fail_open", False):
            optional.update(names[1:])  # Preserve the legacy global continuation policy.
        selected = names
        if retry_exporter is not None:
            target = retry_exporter.strip().casefold()
            if target not in names[1:]:
                raise ValueError("只能补导本任务已配置的附加导出器")
            previous = self.state.export_commit(f"{run_id}:export:{target}")
            primary_commit = self.state.export_commit(f"{run_id}:export:{primary}")
            if not primary_commit or primary_commit["status"] != "succeeded":
                raise ValueError("指定运行没有已成功的主交付，不能独立补导")
            if not previous or previous["status"] not in {"failed", "retrying"}:
                raise ValueError("只允许补导指定运行中先前失败的导出项")
            selected, force = [target], False
        attempts: dict[str, dict[str, Any]] = {
            name: {"required": name not in optional, "status": "not_attempted"} for name in selected}

        for name in selected:
            if name not in self.registry.exporters and (name not in optional or retry_exporter is not None):
                raise KeyError(f"Unknown exporter plugin: {name}")
            if not isinstance(options_by_name.get(name, {}), dict):
                raise TypeError(f"Exporter options must be a mapping: {name}")
        # Even a targeted retry must pass the original task's complete pre-export gate.
        validations = self._emit("before_export", run_id=run_id, exporters=names)
        validation_reports = [privacy.sanitize(result["delivery_validation"]) for result in validations
                              if isinstance(result, dict) and isinstance(result.get("delivery_validation"), dict)]
        blocked = [r for r in validation_reports if r.get("fatal") is True]
        if blocked:
            # Never echo arbitrary plugin text, duplicate keys, field names or sample data
            # in this user-facing exception. Counts are scoped to each report.
            details = []
            for report in blocked:
                counts = report.get("counts")
                if not isinstance(counts, dict):
                    continue
                tally = []
                for key, label in (("missing", "缺失"), ("duplicates", "重复"), ("suspicious", "异常")):
                    count = counts.get(key)
                    if type(count) is int and 0 < count <= 2**31 - 1:
                        tally.append(f"{label} {count}")
                if tally:
                    details.append("，".join(tally))
            message = "交付校验命中任务设置的阻断条件，未写入本次导出"
            if details:
                message += "；校验报告计数：" + "；".join(details)
            raise ValueError(message + "。请核对记录和 fail_on 规则。")
        guard = guard_configured_primary(self.config, self.state, self.registry, run_id, names, optional,
                                         retry=retry_exporter is not None, force=force, privacy=privacy)
        sole_default = (names == ["default"] and guard is None and retry_exporter is None
                        and self.registry.exporters.get("default") is export_all and not self.state.conn.in_transaction)
        guarded_binary_reuse = sole_default and not force and (verify_xlsx or verify_parquet)
        guarded_reuse = guarded_binary_reuse or (sole_default and not force and (verify_jsonl or verify_csv))
        results: dict[str, Any] = {}
        for name in selected:
            options = options_by_name.get(name, {})
            idempotency_key = f"{run_id}:export:{name}"
            state_digest = self.state.export_input_digest(run_id) if name == "default" else None
            receipt: _DefaultReceipt | None = None
            cached: dict[str, Any] | None = None
            checkpoint: dict[str, Any] | None = None
            refresh = force
            if state_digest is not None:
                artifact_snapshot = verify_artifacts(self.state, run_id, workspace=self.workspace)
                input_fingerprint = hashlib.sha256(json.dumps(
                    {"state": state_digest, "config": self.config.raw, "artifacts": artifact_snapshot,
                     "privacy": privacy.fingerprint(),
                     # Older versions accepted unknown options without performing the check.
                     **({"artifact_report_readback_version": 1} if verify_report else {}),
                     **({"jsonl_readback_version": 1} if verify_jsonl else {}),
                     **({"records_csv_readback_version": 1} if verify_csv else {}),
                     # v1 accepted Excel error cells in place of literal strings.
                     **({"records_xlsx_readback_version": 2} if verify_xlsx else {}),
                     **({"records_parquet_readback_version": 1} if verify_parquet else {})},
                    sort_keys=True, ensure_ascii=False, default=str,
                ).encode("utf-8")).hexdigest()
                receipt = _DefaultReceipt(self.state, self.workspace, run_id, idempotency_key, state_digest,
                                          input_fingerprint, artifact_snapshot, sole_default)
                checkpoint = self.state.checkpoint(run_id, "export_input", idempotency_key)
                payload = checkpoint["payload"] if checkpoint is not None else {}
                if guarded_binary_reuse:
                    cached = self.state.export_commit(idempotency_key)
                    if cached and cached["status"] == "succeeded":
                        _require_prior_binary_readback_input(run_id, cached, checkpoint)
                    if not isinstance(payload, dict):
                        payload = {}
                refresh = force or checkpoint is None or payload.get("fingerprint") != input_fingerprint
                if not refresh and checkpoint is not None:
                    if not guarded_binary_reuse:
                        cached = self.state.export_commit(idempotency_key)
                    receipts = payload.get("output_receipts")
                    if guarded_reuse:
                        refresh = (
                            checkpoint["status"] != "succeeded" or cached is None
                            or cached["run_id"] != run_id or cached["exporter"] != "default"
                            or cached["status"] != "succeeded" or not isinstance(cached["result"], dict)
                            or cached["result"].get("run_id") != run_id
                            or not export_receipts_match(
                                self.workspace, cached["result"], receipts, verify_jsonl=verify_jsonl,
                                verify_csv=verify_csv, verify_xlsx=verify_xlsx, verify_parquet=verify_parquet,
                            )
                        )
                        if guarded_binary_reuse and cached and cached["status"] == "succeeded":
                            if refresh:
                                raise RuntimeError("同一输入的已成功交付无法按格式和回执核验，未刷新交付")
                            results[name] = _checked_warm_readback_result(
                                cached, self.state.export_commit(idempotency_key), checkpoint,
                                self.state.checkpoint(run_id, "export_input", idempotency_key),
                            )
                            attempts[name]["status"] = "succeeded"
                            continue  # A verified warm hit never starts an export transaction.
                    else:
                        refresh = cached is None or not export_receipts_match(
                            self.workspace, cached["result"], receipts,
                        )
            if not self.state.begin_export(run_id, name, idempotency_key):
                commit = self.state.export_commit(idempotency_key)
                if not refresh and commit and commit["status"] == "succeeded":
                    if guarded_reuse:
                        results[name] = _checked_warm_readback_result(
                            cached, commit, checkpoint,
                            self.state.checkpoint(run_id, "export_input", idempotency_key),
                        )
                    else:
                        results[name] = commit["result"]
                    attempts[name]["status"] = "succeeded"
                    continue
                # S2.5.2：force（reprocess）路径绕过幂等提交缓存，重新导出刷新输出文件
                if refresh:
                    if commit is None:
                        raise RuntimeError(f"导出器{name}提交状态异常，拒绝重复提交")
                    if guarded_binary_reuse and commit["status"] == "succeeded":
                        # Only the previously read, successful input proof may authorize a changed-input refresh.
                        _checked_warm_readback_result(
                            cached, commit, checkpoint,
                            self.state.checkpoint(run_id, "export_input", idempotency_key),
                        )
                    if not self.state.begin_export(run_id, name, idempotency_key, force=True):
                        raise RuntimeError(f"导出器{name}已有未完成提交，拒绝重复提交")
                else:
                    raise RuntimeError(f"导出器{name}已有未完成提交，拒绝重复提交")
            exporter_raised = False
            unavailable = name not in self.registry.exporters
            try:
                if unavailable:
                    # Still create an export ledger entry, so installing or
                    # repairing this extra later does not force a new crawl.
                    raise RuntimeError("附加导出器未安装、未启用或未通过加载检查")
                if privacy.enabled:
                    from ..plugins.plugin_subprocess_adapter import SubprocessExporterAdapter

                    exporter = self.registry.exporters[name]
                    if exporter is not export_all and not isinstance(exporter, SubprocessExporterAdapter):
                        raise ValueError("此导出器未接入宿主管理的数据视图")
                try:
                    if receipt is not None and receipt.protected:
                        try:
                            value = _observed_export(self.config, self.state, run_id, confirm=receipt.finish)
                        finally:
                            # Do not add work between the SQLite commit and release
                            # of the product rollback context.
                            if receipt.accepted is not None and receipt.candidate is not None:
                                active = DeliveryCutoff.for_run(self.state, run_id)
                                if active is not None:
                                    active.confirmed = receipt.candidate
                        if receipt.late_error is not None:
                            if not isinstance(receipt.late_error, Exception):
                                # Cancellation/interrupt is control flow, not a lost
                                # acknowledgement; it must still reach the caller.
                                raise receipt.late_error
                            # The receipt was verified as durably committed after the
                            # write acknowledgement was lost.  Keep the committed
                            # success instead of relabelling the run failed and
                            # letting an unchanged retry publish a second receipt.
                            logging.getLogger(__name__).warning(
                                "交付回执写入回读异常，已按持久化提交确认成功（%s）",
                                type(receipt.late_error).__name__,
                            )
                    elif guard is not None and name == primary:
                        value = guard.write_default(self.config, self.state)
                    else:
                        value = run_exporter(self.registry.exporters[name], self.config, self.state, run_id, options)
                except Exception:
                    exporter_raised = True
                    raise
                result_value = value if isinstance(value, dict) else {"value": value}
                if receipt is None:
                    self.state.finish_export(idempotency_key, result_value)
                elif not receipt.protected:
                    receipt.finish(result_value)
                elif receipt.accepted is None:
                    raise RuntimeError("内置交付缺少确认回执")
                results[name] = result_value
                attempts[name]["status"] = "succeeded"
            except BaseException as exc:
                if receipt is not None and receipt.protected:
                    if receipt.accepted is not None or receipt.unresolved:
                        committed = receipt.accepted is not None
                        attempts[name]["status"] = "succeeded" if committed else "unknown"
                        failure: dict[str, Any] = {"delivery_outcome": {
                            "status": "failed", "primary": primary, "exporters": attempts,
                            "publication": {"status": "committed" if committed else "unknown"},
                        }}
                        if receipt.accepted is not None:
                            failure["files"] = receipt.accepted["files"]
                        self._failed_delivery = (run_id, failure)
                        raise
                    if isinstance(exc, DeliveryStoppedError) and exc.cutoff is DeliveryCutoff.for_run(self.state, run_id):
                        self.state.fail_export(idempotency_key, "cancelled")
                        raise
                    if (isinstance(exc, DeliveryWorkspaceLimitError)
                            and exc.cutoff is DeliveryCutoff.for_run(self.state, run_id)):
                        self.state.fail_export(idempotency_key, str(exc))
                        raise
                    if not isinstance(exc, Exception):
                        self.state.fail_export(idempotency_key, "交付在确认前中断")
                if not isinstance(exc, Exception):
                    raise
                # Never downgrade custody/privacy/integrity or ledger failures.
                tolerated = (exporter_raised or unavailable) and name in optional and retry_exporter is None
                code = _export_error_code(exc)
                if unavailable:
                    detail = self.registry.task_plugins.get(name, {})
                    code = "E_PERMISSION" if detail.get("reason") == "E_PERMISSION" else "exporter_unavailable"
                attempts[name].update(status="failed", reason=code)
                if (exporter_raised and name == primary == "default"
                        and self.registry.exporters.get(name) is export_all):
                    surface = ReadbackSurface.identify(exc)
                    if surface is not None and {
                        ReadbackSurface.JSONL: verify_jsonl,
                        ReadbackSurface.CSV: verify_csv,
                        ReadbackSurface.XLSX: verify_xlsx,
                        ReadbackSurface.PARQUET: verify_parquet,
                        ReadbackSurface.ARTIFACT_REPORT: verify_report,
                    }[surface]:
                        attempts[name]["readback"] = surface.value
                self.state.fail_export(idempotency_key, f"{code}: 附加导出器未能完成交付" if tolerated else str(exc))
                if not tolerated:
                    saved: dict[str, Any] = {"delivery_outcome": {"status": "failed", "primary": primary,
                                                                   "exporters": attempts}}
                    if primary == "default" and primary in results:
                        saved["files"] = results[primary].get("files", {})
                    self._failed_delivery = (run_id, saved)
                    raise
                hint = "请检查安装、启用状态和项目授权" if unavailable else "请检查该导出器的配置与输入格式"
                self.registry.record_error(f"exporter:{name}", "附加交付失败；" + hint)
        if guard is not None:
            try:
                guard.promote(self.state, results[primary])
            except Exception:
                self._failed_delivery = (run_id, {
                    "files": results[primary]["files"],
                    "delivery_outcome": {"status": "failed", "primary": primary, "exporters": attempts,
                                         "publication": {"status": "failed"}},
                })
                raise
        self._emit("after_export", run_id=run_id, results=results)
        primary_result = results.get(primary, {})
        if not isinstance(primary_result, dict):
            primary_result = {"result": primary_result}
        else:
            primary_result = dict(primary_result)
        # Reserved host metadata, never a plugin's self-reported success/failure.
        primary_result.pop("delivery_outcome", None)
        primary_result["plugin_exporters"] = {
            name: value for name, value in results.items() if name != primary
        }
        if len(names) > 1:
            primary_result["delivery_outcome"] = {
                "status": "partial_success" if any(a["status"] == "failed" for a in attempts.values()) else "succeeded",
                "primary": primary, "exporters": attempts,
            }
            if retry_exporter is not None:
                primary_result["delivery_outcome"].update(scope="retry", run_id=run_id)
        if validation_reports:
            primary_result["validation"] = validation_reports
        return primary_result

    def _stage_exports(
        self,
        run_id: str,
        status: str,
        processed: int,
        pdf_summary: dict[str, Any] | None,
        callback: Callable[[str, dict[str, Any]], None] | None,
        *,
        resource_limited: bool = False,
        workspace_admission_failed: bool = False,
        egress_limited: bool = False,
        browser_navigation_incomplete: bool = False,
        stream_budget: dict[str, Any] | None = None,
        collection_contract_mismatch: bool = False,
    ) -> dict[str, Any]:
        """Run exporters, assemble summary, emit lifecycle hooks and persist."""
        export_started = time.monotonic()
        if self.config.trial:
            trial = {"run_id": run_id, "status": status, "processed": processed, **self.state.stats(run_id),
                     "delivery_outcome": {"status": "not_published", "reason": "trial"}}
            self.state.finish_run(run_id, status, trial)
            if callback:
                callback("completed", trial)
            return trial
        if "plugin_batch" in self.config.section("extract"):
            from ..pipeline_ops.record_batch_delivery import BatchDeliveryIncompleteError, seal_batch_delivery

            try:
                seal_batch_delivery(self.config, self.state, run_id, status)
            except BatchDeliveryIncompleteError as exc:
                if status != "cancelled":
                    raise
                # Cancellation is a run outcome, not a failure to diagnose.
                # Its unsealed batch is still barred from publication/recovery.
                cancelled_summary: dict[str, Any] = {
                    "run_id": run_id, "status": status, "processed": processed,
                    **self.state.stats(run_id),
                    "batch_delivery": {"status": "not_published", "reason": "cancelled", "message": str(exc)},
                }
                self._write_pipeline_summary(cancelled_summary)
                self.state.finish_run(run_id, status, cancelled_summary)
                if callback:
                    callback("completed", cancelled_summary)
                return cancelled_summary
        empty_stream_hold = ""
        if stream_budget is not None and not self.state.stats(run_id)["records"]:
            if stream_budget.get("deadline_reached") and self.config.source_kind in {"sse", "long_poll"}:
                empty_stream_hold = "stream_window_expired"
            elif stream_budget.get("continuity") == "ordered-decimal-v1":
                empty_stream_hold = "no_new_ordered_events"
            elif stream_budget.get("resumed"):
                empty_stream_hold = "empty_stream_resume"
        if empty_stream_hold and status == "succeeded":
            status = "partial_success"
        publication_hold = "browser_navigation_incomplete" if browser_navigation_incomplete else empty_stream_hold
        if collection_contract_mismatch:
            publication_hold = "collection_contract_mismatch"
        elif (not publication_hold and not resource_limited and not egress_limited
              and status not in {"succeeded", "cancelled"} and "paper_metadata" in self.config.section("extract")):
            # One explicit source is the whole metadata collection. A rejected or
            # incomplete fetch (including a blocked redirect) cannot publish it.
            publication_hold = "paper_metadata_incomplete"
        delivery = None
        if (not publication_hold and not resource_limited and not egress_limited and status != "cancelled"
                and self.config.section("download").get("verified_pdf_manifest", False)):
            from ..pipeline_ops.provenance import write_configured_pdf_source_manifest
            delivery = write_configured_pdf_source_manifest(self.config, self.state, run_id=run_id)
        removals = None
        # A successful stream window can prove presence, never absence.
        if (status == "succeeded" and stream_budget is None
                and self.config.section("updates").get("notifications", {}).get("include_removed") is True):
            from ..services.record_deletions import finalize_removed

            # Collection completion is evidence for deletion comparison, not a
            # successful delivery. Exporters must see the confirmed changes in
            # their initial input so the files and their receipts agree.
            removals = finalize_removed(self.config, self.state, run_id, provisional_collection_status=status)
        held = (not resource_limited and status != "succeeded" and bool(self.config.section("http").get("render_missing_fields"))
                and self.config.section("http").get("auto_browser_fallback") is True)
        held = held or bool(publication_hold)
        exported: dict[str, Any]
        unchanged_previous: str | None = None
        if status != "cancelled":
            if publication_hold:
                exported = {"delivery_outcome": {"status": "not_published", "reason": publication_hold}}
            elif egress_limited:
                exported = {"delivery_outcome": {"status": "not_published", "reason": "egress_limit"}}
            elif resource_limited:
                exported = {"delivery_outcome": {"status": "not_published", "reason": "resource_limit"}}
            elif held:
                exported = {"delivery_outcome": {"status": "not_published", "reason": "incomplete_field_run"}}
            else:
                outputs_settings = self.config.section("outputs")
                if (status == "succeeded" and retain_verified_previous_requested(outputs_settings)
                        and outputs_settings.get("page_markdown") is not True
                        and configured_exporters(outputs_settings) == ["default"]
                        and self.registry.exporters.get("default") is export_all):
                    unchanged_previous = _unchanged_verified_delivery(self.state, self.workspace, run_id)
                if unchanged_previous is not None:
                    exported = {
                        "delivery_outcome": {
                            "status": "not_published", "reason": "no_business_change",
                            "previous_run_id": unchanged_previous,
                        },
                    }
                else:
                    try:
                        exported = self._run_exports(run_id)
                    except DeliveryStoppedError as stop:
                        if stop.cutoff is not DeliveryCutoff.for_run(self.state, run_id) or self._failed_delivery is not None:
                            raise
                        status = "cancelled"
                        self.egress.disconnect_task()
        if status == "cancelled":
            # A stopped run may leave valid working rows, not a new delivery.
            # Keep its diagnostics available without touching the verified output.
            from ..quality.error_center import build_error_center
            from ..security.paths import require_workspace_path

            exported = {"delivery_outcome": {"status": "not_published", "reason": "cancelled"}}
            try:
                report_dir = self.workspace.resolve() / "diagnostics" / "cancelled" / run_id
                if require_workspace_path(report_dir, root=self.workspace) != report_dir:
                    raise ValueError("cancelled-run diagnostics directory was redirected")
                policy = delivery_privacy(self.config, sharing=True)
                exported["error_center"] = build_error_center(
                    self.state, report_dir, run_id, sanitize=policy.sanitize,
                )
            except (OSError, ValueError):
                exported["diagnostics_status"] = "unavailable"
        if status == "succeeded" and exported.get("delivery_outcome", {}).get("status") == "partial_success":
            status = "partial_success"
        batch_retry = self.state.checkpoint(run_id, "plugin_batch_retry", "parent")
        if status == "succeeded" and batch_retry is not None:
            from ..pipeline_ops.record_batch_retry import settle_retried_frontier

            settle_retried_frontier(self.state, run_id)
        self.metrics.record_stage("export", time.monotonic() - export_started)
        summary: dict[str, Any] = {
            "run_id": run_id, "status": status, "processed": processed,
            **self.state.stats(run_id), "export": exported, "pdf": pdf_summary,
        }
        if browser_navigation_incomplete:
            summary["failure_reason"] = "browser_navigation_incomplete"
        if workspace_admission_failed:
            summary["failure_reason"] = "resource_limit"
        if collection_contract_mismatch:
            summary["failure_reason"] = "collection_contract_mismatch"
        elif publication_hold == "paper_metadata_incomplete":
            summary["failure_reason"] = publication_hold
        if stream_budget is not None:
            summary["stream_budget"] = stream_budget
        summary["coverage"] = self.state.discovery_coverage(run_id, limit=20)
        if self._html_text_cuts is not None and self._html_text_cuts[0] == run_id:
            summary["html_fallback_text_truncations"] = self._html_text_cuts[1]
        if batch_retry is not None:
            summary["batch_retry"] = batch_retry["payload"]
        if delivery is not None:
            summary["pdf_delivery"] = delivery
        summary["api_discovery"] = {
            "bundles": len(self._api_discoveries),
            "endpoints": sum(_as_int(item.get("endpoints", 0)) for item in self._api_discoveries),
            "items": self._api_discoveries,
        }
        adaptive_checkpoint = self.state.checkpoint(run_id, "adaptive", "admission") or {}
        summary["adaptive"] = adaptive_checkpoint.get("payload", {})
        summary["template_health"] = self.template_monitor.summary()
        summary["resource_profile"] = profile_for(self.config).to_dict()
        if (unchanged_previous is None and status != "cancelled" and not held
                and not resource_limited and not egress_limited):
            summary["metrics"] = self.metrics.write(self.workspace / "output", self.workspace)
        summary["plugins"] = self.registry.describe()
        summary["storage"] = self.record_sinks.status()
        summary["storage_warnings"] = summary["storage"]["recent_errors"]
        from ..services.record_notifications import dispatch, report

        try:
            summary["notifications"] = dispatch(self.config, egress=self.egress) if status == "succeeded" else report(self.config)
        except Exception as exc:
            summary["notifications"] = {"status": "unavailable", "error_type": type(exc).__name__}
        if removals is not None:
            summary["notifications"]["removals"] = removals
        summary["egress_audit"] = self.egress.audit_status()
        self._emit("after_run", run_id=run_id, summary=summary)
        requested = not held and self.config.section("outputs").get("page_markdown") is True and status in SUCCESS_RUN_STATES
        if requested:
            summary["page_markdown"] = {"status": "pending"}
        cutoff = DeliveryCutoff.for_run(self.state, run_id) if status == "succeeded" else None
        settled = False
        ordered_cancelled = status == "cancelled" and stream_budget is not None and (
            stream_budget.get("continuity") == "ordered-decimal-v1"
        )
        if not held and not egress_limited and not workspace_admission_failed and not ordered_cancelled:
            if unchanged_previous is not None:
                summary["pipeline_summary_status"] = "unchanged_previous_delivery"
            else:
                try:
                    self._write_pipeline_summary(summary)
                except OSError:
                    if requested or cutoff is None or not self._finish_without_legacy_summary(cutoff, summary):
                        raise
                    settled = True
        if not settled:
            if (cutoff is not None and not requested and not held and not egress_limited
                    and not workspace_admission_failed and not resource_limited and pdf_summary is None
                    and self._local_page_resources and not self.record_sinks.sinks
                    and not self.registry.task_plugins and not self.config.section("plugins").get("hook_fail_open")):
                from ..services.storage_backends import LocalObjectStore
                from ..services.verified_delivery import record_terminal_readiness

                if type(self.object_store) is LocalObjectStore:
                    try:
                        record_terminal_readiness(self.config, cutoff, summary)
                    except (OSError, ValueError, TypeError, sqlite3.Error, RecursionError) as exc:
                        # Failure to record optional readiness never claims a cold success.
                        logging.getLogger(__name__).warning("未记录原键冷态确认资格（%s）", type(exc).__name__)
            self.state.finish_run(run_id, status, summary)
        if cutoff is not None:
            cutoff.finish_terminal_export()
        if requested:
            # Archive delivery requires a committed terminal snapshot. Never let an
            # optional output error invalidate the already-committed primary run.
            from ..services.page_markdown_stage import try_automatic_delivery
            summary["page_markdown"] = try_automatic_delivery(self.config, self.state, run_id)
            try:
                self._write_pipeline_summary(summary)
            except OSError:
                summary["page_markdown_summary_warning"] = "未能更新摘要文件；请查看运行的数据库回执。"
        if callback:
            callback("completed", summary)
        return summary

    def _finish_without_legacy_summary(self, cutoff: DeliveryCutoff, summary: dict[str, Any]) -> bool:
        """A legacy summary failure must not erase an otherwise reverified ordinary handoff."""
        received = cutoff.confirmed
        export = summary.get("export")
        if (summary.get("run_id") != cutoff.run_id or summary.get("status") != "succeeded"
                or not cutoff.preserving_previous or received is None or not isinstance(export, dict)
                or export.get("plugin_exporters", {}) != {}
                or {key: value for key, value in export.items() if key != "plugin_exporters"} != received.result):
            return False
        lock = require_workspace_path(
            self.workspace / ".export-delivery.lock", root=self.workspace, what="delivery lock",
        )
        with file_lock(lock, timeout=0):
            if cutoff.stopped(poll=False) or not received.matches(
                self.state, cutoff.run_id, self.workspace, cutoff.generation,
            ):
                return False
            summary.pop("pipeline_summary", None)
            summary["pipeline_summary_status"] = "unavailable"
            claim = DeliveryClaim(cutoff.control.path, cutoff.generation)
            self.state.finish_run(
                cutoff.run_id, "succeeded", summary, delivery_claim=claim,
                verify_delivery_state=lambda: received.matches_state(self.state, cutoff.run_id, cutoff.generation),
            )
        logging.getLogger(__name__).warning("已核验交付；未能更新旧格式运行摘要，请按运行回执读取")
        return True

    def _write_pipeline_summary(self, summary: dict[str, Any]) -> dict[str, Any]:
        summary_path = self.workspace / "output" / "pipeline_summary.json"
        summary["pipeline_summary"] = str(summary_path)
        atomic_write(
            summary_path,
            json.dumps(summary, ensure_ascii=False, indent=2, default=str).encode("utf-8"),
        )
        return summary
