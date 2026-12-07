from __future__ import annotations

import math
import statistics
from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from typing import Any

from ..core.models import ExtractedRecord
from ..core.safe_data import safe_regex_search
from .numeric_literal import numeric_value
from .schema_registry import inspect_target_fields
from .table_fidelity import assess_table_fidelity

# ── B-P3-1：质量评分权重（模块顶部命名常量，取值依据见注释）────────────────────────────
# 取值依据：
#   * 0.4 完整性：已填字段占比，反映记录整体覆盖度；
#   * 0.6 必填满足率：必填缺失属于契约硬伤，权重高于整体覆盖；
#   * 0.1/错误 扣分：每个校验错误扣 0.1 分；单条记录扣分上限 0.5，
#     避免少量格式瑕疵把总分压到 0。
_SCORE_WEIGHT_COMPLETENESS = 0.4
_SCORE_WEIGHT_REQUIRED = 0.6
_SCORE_ERROR_PENALTY_PER_ERROR = 0.1
_SCORE_ERROR_PENALTY_CAP = 0.5


def _compile_confidence_thresholds(fields: dict[str, Any]) -> dict[str, float]:
    """B-P3-1：规则加载期一次性解析并校验 ``min_confidence`` 阈值（0..1）。

    批量评估路径在 ``assess_records`` 入口调用一次，避免每条记录逐字段重复
    ``float()`` 转换与范围校验；独立单条评估时由 ``assess_record`` 内部编译。
    """
    thresholds: dict[str, float] = {}
    for name, raw_rule in fields.items():
        if not isinstance(raw_rule, dict) or raw_rule.get("min_confidence") is None:
            continue
        threshold = float(_numeric_value(raw_rule["min_confidence"]))
        if not 0 <= threshold <= 1:
            raise ValueError("min_confidence 必须在0到1之间")
        thresholds[str(name)] = threshold
    return thresholds


def _numeric_value(value: Any, *, money: bool = False) -> Decimal:
    """Read a finite decimal without deleting units or arbitrary characters.

    ★ 判据本体在叶子模块 :mod:`omnicrawler.quality.numeric_literal` ——
      ``table_fidelity`` 也要用同一个十进制判据，而两者互相 import 会构成
      import 环（`check_architecture` 的环预算单调门禁会判红）。下沉到叶子模块
      后**仍是一份真源**，没有复制正则。
    """
    return numeric_value(value, money=money)


def _missing(value: Any) -> bool:
    return value is None or value == "" or value == []


def _field_missing(data: dict[str, Any], name: str, rule: Any) -> bool:
    if name not in data:
        return True
    value = data[name]
    if isinstance(rule, dict) and rule.get("strict_json"):
        if value is None and rule.get("nullable") is True:
            return False
        if (value == "" or value == []) and rule.get("allow_empty"):
            return False
    return _missing(value)


def _required_fields(record: ExtractedRecord, fields: dict[str, Any]) -> list[str]:
    required: list[str] = []
    for name, rule in fields.items():
        if not isinstance(rule, dict):
            continue
        condition = rule.get("required_if")
        condition_met = False
        if isinstance(condition, dict) and condition.get("field"):
            other = record.data.get(str(condition["field"]))
            if "equals" in condition:
                condition_met = other == condition["equals"]
            elif "in" in condition and isinstance(condition["in"], list):
                condition_met = other in condition["in"]
            else:
                condition_met = not _missing(other)
        if rule.get("required") or condition_met:
            required.append(str(name))
    return required


def _compare_fields(
    record: ExtractedRecord,
    name: str,
    value: Any,
    rule: dict[str, Any],
    errors: list[str],
) -> None:
    equals = rule.get("equals_field")
    if equals and value != record.data.get(str(equals)):
        errors.append(f"{name}: must equal field {equals}")
    differs = rule.get("not_equals_field")
    if differs and value == record.data.get(str(differs)):
        errors.append(f"{name}: must differ from field {differs}")
    comparisons: tuple[tuple[str, Callable[[Decimal, Decimal], bool]], ...] = (
        ("gt_field", lambda left, right: left > right),
        ("gte_field", lambda left, right: left >= right),
        ("lt_field", lambda left, right: left < right),
        ("lte_field", lambda left, right: left <= right),
    )
    for operator, predicate in comparisons:
        other_name = rule.get(operator)
        if not other_name or _missing(record.data.get(str(other_name))):
            continue
        try:
            left = _numeric_value(value, money=rule.get("type") == "money")
            right = _numeric_value(record.data[str(other_name)], money=rule.get("type") == "money")
        except (TypeError, ValueError):
            errors.append(f"{name}: cannot compare numerically with field {other_name}")
        else:
            if not predicate(left, right):
                errors.append(f"{name}: violates {operator}={other_name}")


def assess_record(
    record: ExtractedRecord,
    fields: dict[str, Any],
    threshold: float = 0.8,
    *, review_policy: str = "contract",
    confidence_thresholds: dict[str, float] | None = None,
    review_low_confidence: bool = True,
) -> dict[str, Any]:
    """给单条记录打分并判定是否需要人工复核。

    ``review_low_confidence``（默认 True）：分数低于阈值时是否自动进复核队列。

    ★ 2026-11-29 接线：这个键此前**零读取点** —— 它在 ``config_defaults`` 里声明、
    被 40+ 个模板引用（``review_low_confidence: true``），却没有任何代码读它。
    分数阈值那一支是**无条件生效**的，所以把它设成 ``false`` 不会有任何效果。

    语义边界（刻意保守）：它只影响「**分数不够**」这一支。缺必填、校验错、
    证据不足仍然**一律**进复核 —— 那些是「数据不对」，不是「置信度不高」，
    不该因为关掉一个阈值开关而被静默放行。
    """
    if review_policy not in {"recall", "contract"}:
        raise ValueError("review_policy 必须是 recall 或 contract")
    # B-P3-1：min_confidence 阈值一次性解析校验；批量路径由调用方传入编译结果。
    if confidence_thresholds is None:
        confidence_thresholds = _compile_confidence_thresholds(fields)
    required = _required_fields(record, fields)
    missing = [name for name in required if _field_missing(record.data, name, fields.get(name))]
    nested_missing: list[str] = []
    errors: list[str] = []
    present = 0
    for name, raw_rule in fields.items():
        field_name = str(name)
        value = record.data.get(field_name)
        if not _field_missing(record.data, field_name, raw_rule):
            present += 1
        if not isinstance(raw_rule, dict):
            continue
        if raw_rule.get("strict_json"):
            try:
                outcome = inspect_target_fields(
                    {field_name: value} if field_name in record.data else {}, {field_name: raw_rule},
                )
            except ValueError as exc:
                errors.append(f"{field_name}: {exc}")
            else:
                # Top-level presence (including required_if) belongs to the whole
                # row. A present object may still violate its nested contract.
                errors.extend(f"{field_name}: {message}" for message in outcome.violations)
                children = [path for path in outcome.missing if path != field_name]
                if children:
                    nested_missing.extend(children)
                    errors.append(f"{field_name}: missing required fields: {', '.join(children)}")
            if not _missing(value) or raw_rule.get("allow_empty") or raw_rule.get("nullable") is True:
                _compare_fields(record, field_name, value, raw_rule, errors)
            continue
        if _missing(value):
            continue
        rule = raw_rule
        # B06-002：pattern 匹配统一走 safe_regex_search（与 normalizers 对齐），防病态正则自 DOS。
        if rule.get("pattern") and not safe_regex_search(str(rule["pattern"]), str(value)):
            errors.append(f"{field_name}: does not match pattern")
        expected = str(rule.get("type", "string")).casefold()
        if expected in {"int", "integer"}:
            try:
                numeric = _numeric_value(value)
                if numeric != numeric.to_integral_value():
                    raise ValueError("not an integer")
                if rule.get("min") is not None and numeric < _numeric_value(rule["min"]):
                    errors.append(f"{field_name}: below minimum")
                if rule.get("max") is not None and numeric > _numeric_value(rule["max"]):
                    errors.append(f"{field_name}: above maximum")
            except ValueError:
                errors.append(f"{field_name}: is not an integer")
        elif expected in {"float", "number", "money"}:
            try:
                numeric = _numeric_value(value, money=expected == "money")
                if rule.get("min") is not None and numeric < _numeric_value(rule["min"]):
                    errors.append(f"{field_name}: below minimum")
                if rule.get("max") is not None and numeric > _numeric_value(rule["max"]):
                    errors.append(f"{field_name}: above maximum")
            except ValueError:
                errors.append(f"{field_name}: is not numeric")
        elif expected in {"date", "datetime"}:
            try:
                datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            except ValueError:
                errors.append(f"{field_name}: is not an ISO date or datetime")
        elif expected == "enum":
            choices = {str(item) for item in rule.get("values", [])}
            if choices and str(value) not in choices:
                errors.append(f"{field_name}: is outside the enum")
        if rule.get("min_length") is not None and len(str(value)) < int(rule["min_length"]):
            errors.append(f"{field_name}: shorter than minimum length")
        if rule.get("max_length") is not None and len(str(value)) > int(rule["max_length"]):
            errors.append(f"{field_name}: longer than maximum length")
        _compare_fields(record, field_name, value, rule, errors)

    total = max(1, len(fields))
    completeness = present / total
    required_score = 1.0 if not required else (len(required) - len(missing)) / len(required)
    score = max(
        0.0,
        min(
            1.0,
            completeness * _SCORE_WEIGHT_COMPLETENESS
            + required_score * _SCORE_WEIGHT_REQUIRED
            - min(_SCORE_ERROR_PENALTY_CAP, len(errors) * _SCORE_ERROR_PENALTY_PER_ERROR),
        ),
    )
    evidence_status: dict[str, str] = {}
    evidence_issues: list[str] = []
    from .semantic_changes import values_equal

    for name, raw_rule in fields.items():
        if _field_missing(record.data, str(name), raw_rule):
            continue
        rule = raw_rule if isinstance(raw_rule, dict) else {}
        trace = record.evidence.get(str(name))
        status = "unassessed"
        if isinstance(trace, dict):
            status = "supported" if trace.get("matches", 0) and trace.get("source_url") == record.source_url else "unsupported"
            if trace.get("conflicts"):
                status = "conflict"
            clean = trace.get("clean_value")
            normalizations = record.evidence.get("_normalization", {})
            normalization = normalizations.get(str(name), {}) if isinstance(normalizations, dict) else {}
            normalization = normalization if isinstance(normalization, dict) else {}
            observed = normalization.get("original", record.data.get(str(name)))
            if "clean_value" in trace and not values_equal(clean, observed):
                status = "value_mismatch"
            if rule.get("expected_label") is not None and trace.get("label") != rule["expected_label"]:
                status = "label_mismatch"
        evidence_status[str(name)] = status
        if ((rule.get("evidence_required") or rule.get("critical") or review_policy == "recall")
                and status != "supported") or status in {"conflict", "value_mismatch", "label_mismatch"}:
            evidence_issues.append(f"{name}: evidence {status}")
        # ★ 阈值按**本轮**字段名查表。``confidence_thresholds`` 的键由
        #   _compile_confidence_thresholds 用 ``str(name)`` 编译；此前这里用的是
        #   ``field_name`` —— 上一个循环结束时残留的**最后一个**字段名，
        #   于是非最后字段配的阈值完全不生效、最后字段的阈值被套到所有字段上。
        #   守卫：tests/unit/quality/test_min_confidence_field_binding.py
        if str(name) in confidence_thresholds:
            confidence_threshold = confidence_thresholds[str(name)]
            confidence = trace.get("confidence") if isinstance(trace, dict) else None
            if (not isinstance(confidence, (int, float)) or isinstance(confidence, bool) or not math.isfinite(confidence)
                    or not 0 <= confidence <= 1 or confidence < confidence_threshold):
                evidence_issues.append(f"{name}: source confidence insufficient")
    missing_fields = [str(name) for name in fields if _field_missing(record.data, str(name), fields[name])]
    field_checks = {
        str(name): {
            "presence": "missing" if str(name) in missing_fields else "present",
            "required": str(name) in required,
            "validation_errors": [error for error in errors if error.startswith(f"{name}:")],
            "evidence": evidence_status.get(str(name), "not_applicable"),
            "evidence_issues": [issue for issue in evidence_issues if issue.startswith(f"{name}:")],
        }
        for name in fields
    }
    # B4-2：表格结构保真度二值判据。抽取侧（TableProcessor）把源结构事实写进
    # evidence["_table_structure"]，这里判定并把「任一项不过」并入 review_required。
    # ★ 只有 applicable（确实是表格行）时才参与 —— 非表格记录不受影响。
    table_fidelity = assess_table_fidelity(record.evidence)
    table_fidelity_issues = table_fidelity["problems"] if table_fidelity["applicable"] else []
    return {
        "table_fidelity": table_fidelity,
        "review_policy": review_policy,
        "missing_fields": missing_fields,
        "field_checks": field_checks,
        "score_semantics": "contract_compliance_v1",
        "score": round(score, 4),
        "completeness": round(completeness, 4),
        "missing_required": [*missing, *nested_missing],
        "validation_errors": errors,
        "evidence_status": evidence_status,
        "evidence_issues": evidence_issues,
        "dimensions": {"contract": "failed" if missing or errors else "passed",
                       "evidence": "failed" if evidence_issues else "unassessed" if any(value == "unassessed" for value in evidence_status.values()) else "assessed",
                       "conflicts": "present" if any(value == "conflict" for value in evidence_status.values()) else "none_observed"},
        "review_required": bool(
            missing
            or errors
            or evidence_issues
            or table_fidelity_issues
            # ★ 只有这一支受 review_low_confidence 控制：其余几条都是
            #   「数据不对」而不是「置信度不高」，不该被一个阈值开关放行。
            or (review_low_confidence and score < threshold)
            or (review_policy == "recall" and missing_fields)
        ),
    }


def _annotate_anomalies(records: list[ExtractedRecord], fields: dict[str, Any]) -> int:
    anomalies = 0
    for name, rule in fields.items():
        if not isinstance(rule, dict) or not rule.get("anomaly", False):
            continue
        groups: dict[tuple[str, ...], list[tuple[ExtractedRecord, float]]] = {}
        group_fields = rule.get("anomaly_group_by", [])
        if not isinstance(group_fields, list) or any(not isinstance(field, str) for field in group_fields):
            raise ValueError("anomaly_group_by 必须是字段名称列表")
        for record in records:
            try:
                value = float(_numeric_value(record.data.get(str(name), ""), money=rule.get("type") == "money"))
            except (TypeError, ValueError):
                continue
            if not math.isfinite(value):
                continue
            key = tuple(str(record.data.get(str(field), "")) for field in group_fields)
            groups.setdefault(key, []).append((record, value))
        minimum = max(3, int(rule.get("anomaly_min_samples", 5)))
        for numeric in groups.values():
            for record, _value in numeric:
                record.evidence["_quality"].setdefault("anomaly_assessment", {})[str(name)] = "insufficient_samples" if len(numeric) < minimum else "assessed"
            if len(numeric) < minimum:
                continue
            scale = max(abs(value) for _record, value in numeric) or 1.0
            values = [value / scale for _record, value in numeric]
            method = str(rule.get("anomaly_method", "zscore" if "anomaly_zscore" in rule else "mad"))
            if method not in {"zscore", "mad"}:
                raise ValueError("anomaly_method 必须是 zscore 或 mad")
            center = statistics.fmean(values) if method == "zscore" else statistics.median(values)
            deviation = statistics.pstdev(values) if method == "zscore" else statistics.median(abs(value - center) for value in values) * 1.4826
            threshold_z = max(0.1, float(rule.get("anomaly_zscore", 3.0)))
            for record, value in numeric:
                zscore = abs(value / scale - center) / deviation if deviation else None
                if (zscore is not None and zscore <= threshold_z) or (zscore is None and value / scale == center):
                    continue
                quality = record.evidence["_quality"]
                quality.setdefault("anomalies", []).append(
                    {"field": str(name), "value": value, "zscore": round(zscore, 4) if zscore is not None else None,
                     "method": method, "reason": "outlier" if deviation else "differs_from_constant_majority"}
                )
                quality["review_required"] = True
                anomalies += 1
    return anomalies


def assess_records(
    records: list[ExtractedRecord],
    fields: dict[str, Any],
    threshold: float = 0.8,
    unique_by: list[str] | None = None,
    *, review_policy: str = "contract", review_low_confidence: bool = True,
) -> dict[str, Any]:
    duplicates = 0
    seen: set[tuple[str, ...]] = set()
    # B-P3-1：阈值在批量入口一次性编译校验，循环内不再重复解析。
    confidence_thresholds = _compile_confidence_thresholds(fields)
    for record in records:
        quality = assess_record(
            record, fields, threshold,
            review_policy=review_policy, confidence_thresholds=confidence_thresholds,
            review_low_confidence=review_low_confidence,
        )
        prior_quality = record.evidence.get("_quality", {})
        if isinstance(prior_quality, dict):
            for key, value in prior_quality.items():
                if key == "review_required":
                    quality[key] = bool(quality[key] or value)
                elif key == "table_fidelity":
                    # B4-2：两条保真度判据都要算数 —— 前置阶段判过的结构问题
                    # 不能被本次「表格看起来没问题」覆盖掉。
                    current = quality.get(key)
                    if isinstance(current, dict) and isinstance(value, dict):
                        if bool(value.get("review_required")):
                            current["review_required"] = True
                            current.setdefault("problems", [])
                            current["problems"] = [
                                *current.get("problems", []),
                                *(
                                    item for item in value.get("problems", [])
                                    if item not in current.get("problems", [])
                                ),
                            ]
                            quality["review_required"] = True
                elif key not in quality:
                    quality[key] = value
        if unique_by:
            key = tuple(str(record.data.get(name, "")) for name in unique_by)
            if key in seen:
                quality["duplicate"] = True
                quality["review_required"] = True
                duplicates += 1
            else:
                seen.add(key)
        record.evidence["_quality"] = quality

    anomalies = _annotate_anomalies(records, fields)
    field_stats: dict[str, dict[str, int]] = {}
    for name in fields:
        field_name = str(name)
        present = sum(not _field_missing(record.data, field_name, fields[name]) for record in records)
        invalid = sum(
            any(
                str(error).startswith(f"{field_name}:")
                for error in record.evidence["_quality"]["validation_errors"]
            )
            for record in records
        )
        field_anomalies = sum(
            any(
                item.get("field") == field_name
                for item in record.evidence["_quality"].get("anomalies", [])
            )
            for record in records
        )
        field_stats[field_name] = {
            "total": len(records),
            "present": present,
            "valid": max(0, present - invalid),
            "anomalies": field_anomalies,
        }
    review = sum(int(record.evidence["_quality"]["review_required"]) for record in records)
    return {
        "records": len(records),
        "review_required": review,
        "duplicates": duplicates,
        "anomalies": anomalies,
        "field_stats": field_stats,
    }
