from __future__ import annotations

import html
import json
import logging
import math
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from ..core.config import AppConfig
from ..core.safe_data import safe_json_loads
from ..core.utils import atomic_write, utcnow
from ..security.security_audit import pii_summary
from ..state import StateStore
from .schema_registry import DatasetContract, contract_drift_kinds, contract_from_field_rules
from .semantic_changes import (
    DRIFT_ENUM_MAX_DISTINCT,
    DRIFT_ENUM_MAX_DISTINCT_RATIO,
    DRIFT_ENUM_MIN_SUPPORT,
    DRIFT_MAGNITUDE_MIN_NUMERIC_RATIO,
    DRIFT_MAGNITUDE_RATIO,
    DRIFT_MIN_RECORDS,
    DriftFinding,
    _is_missing,
    _numeric,
    detect_semantic_drift,
    normalize_value,
)

LOGGER = logging.getLogger(__name__)


def notifiable_changes(report: dict[str, Any]) -> dict[str, int]:
    """给 UI / 通知层的**显式入口**：需要提示用户的变化（已排除首轮基线）。

    语义分工（2026-09-13，用户裁决方案 C）：

    - ``semantic_changes`` 是**全部事实**，包含首轮把初始记录记为 ``added`` 的部分；
    - ``semantic_changes_baseline`` 标出其中属于**首个同步周期基线**的部分；
    - **要不要提示由消费方决定**——要提示就调本函数；报表 / 看板需要完整事实时
      直接读 ``semantic_changes``（基线也计入）。数据层不替用户判断"是否打扰"。
    """
    total = {str(key): int(value) for key, value in (report.get("semantic_changes") or {}).items()}
    baseline = {
        str(key): int(value)
        for key, value in (report.get("semantic_changes_baseline") or {}).items()
    }
    return {
        key: value - baseline.get(key, 0)
        for key, value in total.items()
        if value - baseline.get(key, 0) > 0
    }


def notifiable_drift(report: dict[str, Any]) -> list[dict[str, Any]]:
    """返回当前交付中可提示用户的漂移发现。"""
    drift = report.get("semantic_drift", {})
    return list(drift.get("findings", ())) if drift.get("status") == "compared" else []


def _assessed_score(quality: dict[str, Any]) -> float | None:
    score = quality.get("score")
    if quality.get("assessment") == "unassessed" or isinstance(score, bool) or not isinstance(score, (int, float, str)):
        return None
    try:
        numeric = float(score)
    except (OverflowError, ValueError):
        return None
    return numeric if math.isfinite(numeric) and 0 <= numeric <= 1 else None


def _drift_population(
    state: StateStore, run_id: str, fallback: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]] | None, str]:
    """Use complete per-response observations rather than a delta delivery."""
    responses = state.rows(
        "SELECT request_fingerprint, MIN(changed) AS changed FROM responses "
        "WHERE run_id=? GROUP BY request_fingerprint", (run_id,),
    )
    expected = {row["request_fingerprint"] for row in responses}
    snapshots = state.rows(
        "SELECT idempotency_key, status, payload_json FROM stage_checkpoints "
        "WHERE run_id=? AND stage='record_observation'", (run_id,),
    )
    observed: dict[str, list[dict[str, Any]]] = {}
    for row in snapshots:
        key = row["idempotency_key"]
        if key not in expected:
            continue
        # A present but unconfirmed observation must not trigger the missing-snapshot fallback.
        if row["status"] != "succeeded":
            return None, "incremental_coverage_incomplete"
        payload = safe_json_loads(row["payload_json"], default=None)
        records = payload.get("records") if isinstance(payload, dict) else None
        if not isinstance(records, list):
            return None, "incremental_coverage_incomplete"
        data = []
        for item in records:
            # A corrupt snapshot cannot certify coverage, even if delivery rows
            # are available. An explicitly observed empty list is valid.
            if not isinstance(item, dict) or not isinstance(item.get("data"), dict):
                return None, "incremental_coverage_incomplete"
            data.append(item["data"])
        observed[key] = data
    if expected and expected <= observed.keys():
        return [item for key in sorted(expected) for item in observed[key]], "response_observations"
    if any(not row["changed"] for row in responses):
        return None, "incremental_coverage_incomplete"
    return fallback, "delivery_records"


def _drift_report(
    config: AppConfig, state: StateStore, run_id: str | None, current_data: list[Any],
) -> dict[str, Any]:
    rules = config.section("extract").get("fields")
    contract = contract_from_field_rules(config.project_name, rules if isinstance(rules, dict) else None)
    if not contract.fields:
        return {"status": "no_contract", "findings": []}
    if not run_id:
        return {"status": "single_run_required", "findings": []}
    current, current_source = _drift_population(
        state, run_id, [row for row in current_data if isinstance(row, dict)],
    )
    if current is None:
        return {"status": "incremental_coverage_incomplete", "findings": []}
    if len(current) < DRIFT_MIN_RECORDS:
        return {"status": "insufficient_samples", "findings": []}

    setup = state.checkpoint(run_id, "setup", "setup") or {}
    scope = setup.get("payload", {}).get("comparison_scope")
    if not scope:
        return {"status": "scope_unavailable", "findings": []}

    # 复用采集写下的任务标识和比较范围，只选择之前成功的同任务运行。
    # 一个工作区可能服务于多个任务，直接取最近一个 run 会混入不同的数据集。
    baseline = state.rows(
        """
        SELECT previous.run_id
        FROM runs AS current
        JOIN run_identities AS current_task ON current_task.run_id = current.run_id
        JOIN run_identities AS previous_task ON previous_task.task_key = current_task.task_key
        JOIN runs AS previous ON previous.run_id = previous_task.run_id
        JOIN stage_checkpoints AS setup ON setup.run_id = previous.run_id
        WHERE current.run_id = ? AND previous.rowid < current.rowid
          AND previous.status = 'succeeded' AND setup.stage = 'setup'
          AND setup.idempotency_key = 'setup'
          AND json_extract(setup.payload_json, '$.comparison_scope') = ?
        ORDER BY previous.rowid DESC LIMIT 1
        """,
        (run_id, scope),
    )
    if not baseline:
        return {"status": "no_baseline", "findings": []}
    previous_id = baseline[0]["run_id"]
    previous_rows = state.rows("SELECT data_json FROM records WHERE run_id=?", (previous_id,))
    previous_delivery = [
        payload for row in previous_rows
        if isinstance(payload := safe_json_loads(row["data_json"], default=None), dict)
    ]
    previous, previous_source = _drift_population(state, previous_id, previous_delivery)
    if previous is None:
        return {"status": "incremental_coverage_incomplete", "baseline_run_id": previous_id, "findings": []}
    if len(previous) < DRIFT_MIN_RECORDS:
        return {"status": "insufficient_samples", "baseline_run_id": previous_id, "findings": []}

    findings = []
    for field in contract.fields:
        kinds = contract_drift_kinds(DatasetContract(contract.dataset, contract.version, (field,)))
        name = field.name
        for finding in detect_semantic_drift(
            {name: [row.get(name) for row in previous]},
            {name: [row.get(name) for row in current]},
            kinds=kinds,
        ):
            entry = finding.to_dict()
            if finding.kind == "enum_set":
                before_values = set(finding.before["values"])
                after_values = set(finding.after["values"])
                entry["before"] = {"distinct_values": len(before_values), "records": len(previous)}
                entry["after"] = {"distinct_values": len(after_values), "records": len(current)}
                entry["detail"] = (
                    f"枚举值新增 {len(after_values - before_values)} 种、消失 {len(before_values - after_values)} 种"
                )
            findings.append(entry)
    return {
        "status": "compared", "baseline_run_id": previous_id, "findings": findings,
        "comparison_population": {"current": current_source, "baseline": previous_source},
    }


def build_quality_report(
    config: AppConfig,
    state: StateStore,
    run_id: str | None,
    *,
    parsed_evidence: list[Any] | None = None,
    parsed_data: list[Any] | None = None,
    record_total: int | None = None,
    output_dir: Path | None = None,
    streaming: bool = False,
) -> dict[str, Any]:
    """汇总质量报告。

    ``parsed_evidence`` / ``record_total`` 是**性能用的可选入参**（2026-11-25）：

    调用方（``pipeline.exporters._export_delivery``）已经把同一批记录的
    ``evidence_json`` 解析过了。此前本函数会**再 SELECT 一遍 + 再解析一遍** ——
    2 万条记录实测多付一次读库（59ms）+ 一次解析（46ms）。

    传入已解析列表即可复用，语义完全不变：

    * 不传（默认 ``None``）⇒ 保持原行为，自己 SELECT + parse；
    * 传了 ⇒ 只用它，不再碰数据库里的 records 表。

    不把签名改成必填：本函数有 10 处测试与其它调用方在用，
    强制迁移是另一件事，不该混在性能改动里。
    """
    if streaming:
        return _build_streaming_quality_report(config, state, run_id,
                                                parsed_evidence=parsed_evidence,
                                                parsed_data=parsed_data,
                                                record_total=record_total, output_dir=output_dir)
    where, params = (" WHERE run_id=?", (run_id,)) if run_id else ("", ())
    qualities: list[dict[str, Any]] = []
    resolved_entities = 0
    skipped_malformed = 0
    data_payloads: list[Any] = []
    if parsed_evidence is not None:
        # 复用调用方已解析的结果：不再 SELECT、不再 json.loads。
        candidates: list[Any] = list(parsed_evidence)
        total_rows = len(parsed_evidence) if record_total is None else int(record_total)
        data_payloads = list(parsed_data) if parsed_data is not None else []
    else:
        rows = state.rows(f"SELECT data_json, evidence_json FROM records{where}", params)
        candidates = [safe_json_loads(row["evidence_json"], default=None) for row in rows]
        # data_json 只解析一次，结果同时供 pii_summary 使用
        # （此前 pii_summary 那里又 `safe_json_loads(row["data_json"])` 重解析一遍）。
        data_payloads = [safe_json_loads(row["data_json"], default=None) for row in rows]
        total_rows = len(candidates)
    for evidence in candidates:
        if not isinstance(evidence, dict):
            skipped_malformed += 1
            continue
        quality = evidence.get("_quality", {})
        if isinstance(quality, dict):
            qualities.append(quality)
        resolutions = evidence.get("_entity_resolution", [])
        resolved_entities += len(resolutions) if isinstance(resolutions, list) else 0
    changes = state.rows(
        f"SELECT change_type, COUNT(*) AS count FROM semantic_changes{where} GROUP BY change_type",
        params,
    )
    # 首轮同步会把初始记录记为 added —— 那是**基线**而不是"发生了变化"。这里单独计数，
    # 让消费方可以自行取舍（见 notifiable_changes）；数据层不替用户判断"要不要提示"。
    baseline_where, baseline_params = (
        (" WHERE run_id=? AND baseline=1", (run_id,)) if run_id else (" WHERE baseline=1", ())
    )
    baseline_changes = state.rows(
        f"SELECT change_type, COUNT(*) AS count FROM semantic_changes{baseline_where} "
        "GROUP BY change_type",
        baseline_params,
    )
    fields = state.quality_stats(run_id) if run_id else []
    total = total_rows
    review = sum(bool(item.get("review_required")) for item in qualities)
    near_duplicates = sum(bool(item.get("near_duplicate")) for item in qualities)
    # 走查 R1.1：参与去重比对的记录数。必须与 near_duplicates 一起看 ——
    # 「比对为 0」时 near_duplicates 的 0 是**判据没运行**，不是「没有重复」。
    dedup_compared = 0
    pair_checks: int | None = 0
    for item in qualities:
        if not item.get("dedup_compared"):
            continue
        dedup_compared += 1
        value = item.get("dedup_pair_checks")
        # Historical evidence only reports eligibility. Never turn an unknown count into zero.
        if type(value) is not int or value < 0:
            pair_checks = None
        elif pair_checks is not None:
            pair_checks += value

    scored_records = 0

    def assessed_scores() -> Iterator[float]:
        nonlocal scored_records
        for item in qualities:
            if (score := _assessed_score(item)) is not None:
                scored_records += 1
                yield score

    score_sum = math.fsum(assessed_scores())
    average_score = round(score_sum / scored_records, 4) if scored_records else None
    report: dict[str, Any] = {
        "project": config.project_name,
        "run_id": run_id,
        "generated_at": utcnow(),
        "records": total,
        "skipped_malformed": skipped_malformed,
        "average_quality_score": average_score,
        "scored_records": scored_records,
        "unscored_records": total - scored_records,
        "review_required": review,
        "near_duplicates": near_duplicates,
        "dedup_compared": dedup_compared,
        "dedup_pair_checks": pair_checks,
        "dedup_scope": "page_batch",
        "dedup_scope_notice": "仅在同一页的同一批记录中筛选并比较候选；未进行跨页或全库比对。",
        "dedup_notice": (
            "近似重复判据未参与比对（0 条记录可用于比较）"
            "—— near_duplicates 的 0 不代表「没有重复」"
            if total and dedup_compared == 0
            else "有可用记录，但没有实际候选对比较；0 不代表全局没有重复。"
            if total and pair_checks == 0
            else "旧记录未保存实际候选对比次数；不能据此判断全局无重复。"
            if pair_checks is None
            else ""
        ),
        "entities_resolved": resolved_entities,
        "semantic_changes": {row["change_type"]: row["count"] for row in changes},
        "semantic_changes_baseline": {
            row["change_type"]: row["count"] for row in baseline_changes
        },
        "fields": fields,
        "semantic_drift": _drift_report(config, state, run_id, data_payloads),
        "pii_candidates": pii_summary(
            [payload for payload in data_payloads if isinstance(payload, dict)]
        ),
    }
    output = output_dir if output_dir is not None else config.workspace / "output"
    output.mkdir(parents=True, exist_ok=True)
    json_path = output / "quality_report.json"
    html_path = output / "quality_report.html"
    atomic_write(json_path, json.dumps(report, ensure_ascii=False, indent=2).encode("utf-8"))
    atomic_write(html_path, _render_html(report).encode("utf-8"))
    report["files"] = {"json": str(json_path), "html": str(html_path)}
    return report


def _streaming_record_payloads(state: StateStore, run_id: str | None) -> list[Any]:
    where, params = (" WHERE run_id=?", (run_id,)) if run_id else ("", ())
    rows = state.rows(f"SELECT data_json FROM records{where}", params)
    return [payload for row in rows if isinstance(payload := safe_json_loads(row["data_json"], default=None), dict)]


class _ValueSpool:
    """A one-pass disk spool that behaves as a reusable sequence for drift checks."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.count = 0
        self._stream = path.open("w", encoding="utf-8")

    def add(self, value: Any) -> None:
        self._stream.write(json.dumps(value, ensure_ascii=False) + "\n")
        self.count += 1

    def close(self) -> None:
        self._stream.close()

    def __len__(self) -> int:
        return self.count

    def __iter__(self) -> Iterator[Any]:
        with self.path.open(encoding="utf-8") as stream:
            for line in stream:
                yield json.loads(line)


def _spool_population(state: StateStore, run_id: str, fields: Any, tmp: Path, label: str):
    """Yield the same drift population as _drift_population, but into per-field files."""
    spools = {field.name: _ValueSpool(tmp / f"{label}-{index}.jsonl") for index, field in enumerate(fields)}
    def add(data: Any) -> None:
        for field in fields:
            spools[field.name].add(data.get(field.name))
    def close() -> None:
        for spool in spools.values():
            spool.close()
    responses = state.rows(
        "SELECT request_fingerprint, MIN(changed) AS changed FROM responses "
        "WHERE run_id=? GROUP BY request_fingerprint", (run_id,),
    )
    expected = {row["request_fingerprint"] for row in responses}
    observed: set[str] = set()
    cursor = state.conn.execute(
        "SELECT idempotency_key, status, payload_json FROM stage_checkpoints "
        "WHERE run_id=? AND stage='record_observation'", (run_id,),
    )
    for row in cursor:
        key = row["idempotency_key"]
        if key not in expected:
            continue
        if row["status"] != "succeeded":
            cursor.close()
            close()
            return None
        payload = safe_json_loads(row["payload_json"], default=None)
        records = payload.get("records") if isinstance(payload, dict) else None
        if not isinstance(records, list):
            cursor.close()
            close()
            return None
        for item in records:
            if not isinstance(item, dict) or not isinstance(item.get("data"), dict):
                cursor.close()
                close()
                return None
            add(item["data"])
        observed.add(key)
    cursor.close()
    if expected and expected <= observed:
        close()
        return spools, "response_observations"
    if any(not row["changed"] for row in responses):
        close()
        return None
    cursor = state.conn.execute("SELECT data_json FROM records WHERE run_id=?", (run_id,))
    for row in cursor:
        payload = safe_json_loads(row["data_json"], default=None)
        if isinstance(payload, dict):
            add(payload)
    cursor.close()
    close()
    return spools, "delivery_records"


def _streaming_enum_finding(before: Any, after: Any, field: str) -> DriftFinding | None:
    if len(before) < DRIFT_MIN_RECORDS or len(after) < DRIFT_MIN_RECORDS:
        return None
    before_counts: dict[str, int] = {}
    after_counts: dict[str, int] = {}
    def collect(values: Any, counts: dict[str, int]) -> bool:
        for value in values:
            if _is_missing(value):
                continue
            key = json.dumps(normalize_value(value), ensure_ascii=False, sort_keys=True, default=str)
            counts[key] = counts.get(key, 0) + 1
            if len(counts) > DRIFT_ENUM_MAX_DISTINCT:
                return False
        return True
    if not collect(before, before_counts) or not collect(after, after_counts):
        return None
    for counts, values in ((before_counts, before), (after_counts, after)):
        if len(counts) / max(1, len(values)) > DRIFT_ENUM_MAX_DISTINCT_RATIO:
            return None
    before_values = {key for key, count in before_counts.items() if count >= DRIFT_ENUM_MIN_SUPPORT}
    after_values = {key for key, count in after_counts.items() if count >= DRIFT_ENUM_MIN_SUPPORT}
    added = sorted(after_values - before_values)
    removed = sorted(before_values - after_values)
    if not added and not removed:
        return None
    return DriftFinding(
        field, "enum_set",
        {"values": sorted(before_values), "records": len(before)},
        {"values": sorted(after_values), "records": len(after)},
        f"枚举值新增 {added}、消失 {removed}",
    )


def _numeric_spool_summary(values: Any, db_path: Path) -> tuple[int, int, float | None]:
    import sqlite3
    connection = sqlite3.connect(db_path)
    try:
        connection.execute("PRAGMA temp_store=FILE")
        connection.execute("PRAGMA cache_size=-4096")
        connection.execute("CREATE TABLE nums(v REAL)")
        batch: list[tuple[float]] = []
        numeric = present = 0
        for value in values:
            if not _is_missing(value):
                present += 1
            number = _numeric(value)
            if number is None:
                continue
            numeric += 1
            batch.append((number,))
            if len(batch) >= 1024:
                connection.executemany("INSERT INTO nums VALUES(?)", batch)
                connection.commit()
                batch.clear()
        if batch:
            connection.executemany("INSERT INTO nums VALUES(?)", batch)
            connection.commit()
        if numeric == 0:
            return numeric, present, None
        position = (numeric - 1) // 2
        first = connection.execute(
            "SELECT v FROM nums ORDER BY v LIMIT 1 OFFSET ?", (position,),
        ).fetchone()[0]
        if numeric % 2:
            return numeric, present, float(first)
        second = connection.execute(
            "SELECT v FROM nums ORDER BY v LIMIT 1 OFFSET ?", (position + 1,),
        ).fetchone()[0]
        return numeric, present, (float(first) + float(second)) / 2
    finally:
        connection.close()


def _streaming_magnitude_finding(
    before: Any, after: Any, field: str, tmp_dir: Path, index: int,
) -> DriftFinding | None:
    before_numbers, before_present, before_median = _numeric_spool_summary(before, tmp_dir / f"before-{index}.sqlite3")
    after_numbers, after_present, after_median = _numeric_spool_summary(after, tmp_dir / f"after-{index}.sqlite3")
    if before_numbers < DRIFT_MIN_RECORDS or after_numbers < DRIFT_MIN_RECORDS:
        return None
    before_present = before_present or 1
    after_present = after_present or 1
    if before_numbers / before_present < DRIFT_MAGNITUDE_MIN_NUMERIC_RATIO:
        return None
    if after_numbers / after_present < DRIFT_MAGNITUDE_MIN_NUMERIC_RATIO:
        return None
    if before_median is None or after_median is None or before_median == 0 or after_median == 0:
        return None
    ratio = max(abs(before_median), abs(after_median)) / min(abs(before_median), abs(after_median))
    if ratio < DRIFT_MAGNITUDE_RATIO:
        return None
    return DriftFinding(
        field, "magnitude",
        {"median": before_median, "numeric_records": before_numbers},
        {"median": after_median, "numeric_records": after_numbers},
        f"中位数 {before_median:g} -> {after_median:g}（{ratio:.1f} 倍）",
    )

def _streaming_drift_compare(
    config: AppConfig, state: StateStore, run_id: str, previous_id: str,
    contract: DatasetContract, total: int,
) -> dict[str, Any]:
    import tempfile
    with tempfile.TemporaryDirectory(prefix="oc-drift-") as td:
        tmp = Path(td)
        current = _spool_population(state, run_id, contract.fields, tmp, "cur")
        if current is None:
            return {"status": "incremental_coverage_incomplete", "findings": []}
        current_spools, current_source = current
        if total < DRIFT_MIN_RECORDS:
            return {"status": "insufficient_samples", "findings": []}
        previous = _spool_population(state, previous_id, contract.fields, tmp, "old")
        if previous is None:
            return {"status": "incremental_coverage_incomplete", "baseline_run_id": previous_id, "findings": []}
        previous_spools, previous_source = previous
        if len(previous_spools[contract.fields[0].name]) < DRIFT_MIN_RECORDS:
            return {"status": "insufficient_samples", "baseline_run_id": previous_id, "findings": []}
        findings = []
        for field_index, field in enumerate(contract.fields):
            kinds = contract_drift_kinds(DatasetContract(contract.dataset, contract.version, (field,)))
            name = field.name
            previous_values, current_values = previous_spools[name], current_spools[name]
            for kind in kinds:
                if kind == "magnitude":
                    candidates: Any = (_streaming_magnitude_finding(
                        previous_values, current_values, name, tmp, field_index,
                    ),)
                elif kind == "enum_set":
                    candidates = (_streaming_enum_finding(previous_values, current_values, name),)
                else:
                    candidates = detect_semantic_drift(
                        {name: previous_values}, {name: current_values}, kinds=(kind,),
                    )
                for finding in candidates:
                    if finding is None:
                        continue
                    entry = finding.to_dict()
                    if finding.kind == "enum_set":
                        before_values = set(finding.before["values"])
                        after_values = set(finding.after["values"])
                        entry["before"] = {"distinct_values": len(before_values), "records": len(previous_values)}
                        entry["after"] = {"distinct_values": len(after_values), "records": len(current_values)}
                        entry["detail"] = (
                            f"枚举值新增 {len(after_values - before_values)} 种、消失 {len(before_values - after_values)} 种"
                        )
                    findings.append(entry)
        return {
            "status": "compared", "baseline_run_id": previous_id, "findings": findings,
            "comparison_population": {"current": current_source, "baseline": previous_source},
        }

def _streaming_drift_report(config: AppConfig, state: StateStore, run_id: str | None, total: int) -> dict[str, Any]:
    """Skip materializing the current JSON payloads when a large run has no baseline."""
    rules = config.section("extract").get("fields")
    contract = contract_from_field_rules(config.project_name, rules if isinstance(rules, dict) else None)
    if not contract.fields:
        return {"status": "no_contract", "findings": []}
    if not run_id:
        return {"status": "single_run_required", "findings": []}
    if total < DRIFT_MIN_RECORDS:
        return {"status": "insufficient_samples", "findings": []}
    setup = state.checkpoint(run_id, "setup", "setup") or {}
    scope = setup.get("payload", {}).get("comparison_scope")
    if not scope:
        return {"status": "scope_unavailable", "findings": []}
    baseline = state.rows(
        """
        SELECT previous.run_id
        FROM runs AS current
        JOIN run_identities AS current_task ON current_task.run_id = current.run_id
        JOIN run_identities AS previous_task ON previous_task.task_key = current_task.task_key
        JOIN runs AS previous ON previous.run_id = previous_task.run_id
        JOIN stage_checkpoints AS setup ON setup.run_id = previous.run_id
        WHERE current.run_id = ? AND previous.rowid < current.rowid
          AND previous.status = 'succeeded' AND setup.stage = 'setup'
          AND setup.idempotency_key = 'setup'
          AND json_extract(setup.payload_json, '$.comparison_scope') = ?
        ORDER BY previous.rowid DESC LIMIT 1
        """,
        (run_id, scope),
    )
    if not baseline:
        return {"status": "no_baseline", "findings": []}
    return _streaming_drift_compare(config, state, run_id, baseline[0]["run_id"], contract, total)

def _build_streaming_quality_report(
    config: AppConfig, state: StateStore, run_id: str | None, *,
    parsed_evidence: Iterable[Any] | None = None, parsed_data: Iterable[Any] | None = None,
    record_total: int | None = None, output_dir: Path | None = None,
) -> dict[str, Any]:
    """Build the same quality summary while iterating either SQLite rows or lazy readers."""
    where, params = (" WHERE run_id=?", (run_id,)) if run_id else ("", ())
    total_rows = 0
    skipped_malformed = 0
    resolved_entities = 0
    review = near_duplicates = dedup_compared = 0
    pair_checks: int | None = 0
    scored_records = 0
    score_chunks: list[float] = []
    score_sums: list[float] = []
    pii = {"email": 0, "phone": 0, "id_card_candidate": 0}
    if parsed_evidence is not None and parsed_data is not None:
        pairs: Iterable[tuple[Any, Any]] = zip(parsed_data, parsed_evidence, strict=True)
        cursor = None
    else:
        cursor = state.conn.execute(f"SELECT data_json,evidence_json FROM records{where}", params)
        pairs = ((safe_json_loads(row["data_json"], default=None),
                  safe_json_loads(row["evidence_json"], default=None)) for row in cursor)
    for payload, evidence in pairs:
        total_rows += 1
        if isinstance(payload, dict):
            found = pii_summary([payload])
            for key in pii:
                pii[key] += int(found.get(key, 0))
        if not isinstance(evidence, dict):
            skipped_malformed += 1
            continue
        quality = evidence.get("_quality", {})
        if isinstance(quality, dict):
            review += int(bool(quality.get("review_required")))
            near_duplicates += int(bool(quality.get("near_duplicate")))
            if quality.get("dedup_compared"):
                dedup_compared += 1
                value = quality.get("dedup_pair_checks")
                if type(value) is not int or value < 0:
                    pair_checks = None
                elif pair_checks is not None:
                    pair_checks += value
            score = _assessed_score(quality)
            if score is not None:
                scored_records += 1
                score_chunks.append(score)
                if len(score_chunks) >= 1024:
                    score_sums.append(math.fsum(score_chunks))
                    score_chunks.clear()
        resolutions = evidence.get("_entity_resolution", [])
        if isinstance(resolutions, list):
            resolved_entities += len(resolutions)
    if cursor is not None:
        cursor.close()
    if score_chunks:
        score_sums.append(math.fsum(score_chunks))
    score_sum = math.fsum(score_sums)
    average_score = round(score_sum / scored_records, 4) if scored_records else None
    total = int(record_total) if record_total is not None else total_rows
    changes = state.rows(
        f"SELECT change_type, COUNT(*) AS count FROM semantic_changes{where} GROUP BY change_type", params,
    )
    baseline_where, baseline_params = (
        (" WHERE run_id=? AND baseline=1", (run_id,)) if run_id else (" WHERE baseline=1", ())
    )
    baseline_changes = state.rows(
        f"SELECT change_type, COUNT(*) AS count FROM semantic_changes{baseline_where} "
        "GROUP BY change_type", baseline_params,
    )
    fields = state.quality_stats(run_id) if run_id else []
    # A contract with no baseline does not need the full data payload to report that
    # fact. Only an actual previous-run comparison uses the established drift path.
    drift_report = _streaming_drift_report(config, state, run_id, total)
    report: dict[str, Any] = {
        "project": config.project_name,
        "run_id": run_id,
        "generated_at": utcnow(),
        "records": total,
        "skipped_malformed": skipped_malformed,
        "average_quality_score": average_score,
        "scored_records": scored_records,
        "unscored_records": total - scored_records,
        "review_required": review,
        "near_duplicates": near_duplicates,
        "dedup_compared": dedup_compared,
        "dedup_pair_checks": pair_checks,
        "dedup_scope": "page_batch",
        "dedup_scope_notice": "仅在同一页的同一批记录中筛选并比较候选；未进行跨页或全库比对。",
        "dedup_notice": (
            "近似重复判据未参与比对（0 条记录可用于比较）"
            "—— near_duplicates 的 0 不代表「没有重复」"
            if total and dedup_compared == 0
            else "有可用记录，但没有实际候选对比较；0 不代表全局没有重复。"
            if total and pair_checks == 0
            else "旧记录未保存实际候选对比次数；不能据此判断全局无重复。"
            if pair_checks is None
            else ""
        ),
        "entities_resolved": resolved_entities,
        "semantic_changes": {row["change_type"]: row["count"] for row in changes},
        "semantic_changes_baseline": {
            row["change_type"]: row["count"] for row in baseline_changes
        },
        "fields": fields,
        "semantic_drift": drift_report,
        "pii_candidates": pii,
    }
    output = output_dir if output_dir is not None else config.workspace / "output"
    output.mkdir(parents=True, exist_ok=True)
    json_path = output / "quality_report.json"
    html_path = output / "quality_report.html"
    atomic_write(json_path, json.dumps(report, ensure_ascii=False, indent=2).encode("utf-8"))
    atomic_write(html_path, _render_html(report).encode("utf-8"))
    report["files"] = {"json": str(json_path), "html": str(html_path)}
    return report

def _render_html(report: dict[str, Any]) -> str:
    fields = report.get("fields", [])
    rows = "".join(
        "<tr>"
        f"<td>{html.escape(str(item.get('field_name', '')))}</td>"
        f"<td>{item.get('present', 0)}/{item.get('total', 0)}</td>"
        f"<td>{item.get('valid', 0)}</td><td>{item.get('anomalies', 0)}</td></tr>"
        for item in fields
    ) or '<tr><td colspan="4">暂无字段统计</td></tr>'
    average_score = report["average_quality_score"]
    cards = (
        ("记录", report["records"]),
        ("平均质量", "未评估" if average_score is None else f"{average_score:.1%}"),
        ("有评分", f"{report['scored_records']} / {report['records']}"),
        ("需复核", report["review_required"]),
        ("近似重复", report["near_duplicates"]),
        ("去重可用记录", report.get("dedup_compared", 0)),
        ("候选对实比次数", report["dedup_pair_checks"] if report.get("dedup_pair_checks") is not None else "未知"),
        ("实体归一", report["entities_resolved"]),
    )
    card_html = "".join(
        f'<div class="card"><span>{html.escape(str(label))}</span><strong>{html.escape(str(value))}</strong></div>'
        for label, value in cards
    )
    notice = " ".join(str(report.get(key) or "") for key in ("dedup_scope_notice", "dedup_notice")).strip()
    notice_html = (
        f'<section style="border-color:#e6b422;background:#fff9e8"><strong>注意</strong>：'
        f'{html.escape(notice)}</section>'
        if notice
        else ""
    )
    changes = html.escape(json.dumps(report.get("semantic_changes", {}), ensure_ascii=False))
    drift_items = "".join(
        f"<li>{html.escape(item['field'])} · {html.escape(item['detail'])}</li>"
        for item in notifiable_drift(report)
    )
    drift_html = f'<section><h2>语义漂移</h2><ul>{drift_items}</ul></section>' if drift_items else ""
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>OmniCrawler 数据质量报告</title>
<style>body{{font-family:system-ui,'Microsoft YaHei',sans-serif;background:#f5f7fb;color:#172033;margin:0;padding:32px}}
.wrap{{max-width:1040px;margin:auto}}h1{{margin-bottom:6px}}.sub{{color:#687386}}.cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin:24px 0}}
.card,section{{background:white;border:1px solid #e5e9f1;border-radius:12px;padding:18px;box-shadow:0 3px 14px #25324a0d}}.card span{{display:block;color:#687386}}.card strong{{font-size:28px}}
table{{width:100%;border-collapse:collapse}}th,td{{padding:10px;border-bottom:1px solid #edf0f5;text-align:left}}code{{white-space:pre-wrap}}</style></head>
<body><div class="wrap"><h1>数据质量报告</h1><div class="sub">{html.escape(str(report['project']))} · {html.escape(str(report.get('run_id') or '全部运行'))}</div>
<div class="cards">{card_html}</div>{notice_html}<section><h2>字段健康度</h2><table><thead><tr><th>字段</th><th>完整度</th><th>有效</th><th>异常</th></tr></thead><tbody>{rows}</tbody></table></section>
<section style="margin-top:12px"><h2>语义变化</h2><code>{changes}</code></section>{drift_html}</div></body></html>"""
