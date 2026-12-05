"""Versioned dataset contracts and pre-run compatibility analysis.

## 一份契约驱动三处（2026-12-05）

同一个 :class:`FieldContract` 以前只被用来**校验**。现在它同时是三处输出的唯一真源：

1. :func:`contract_json_schema` —— 发给 LLM 的 ``json_schema``；
2. :func:`inspect_contract_values` / :func:`inspect_target_fields` —— 本地校验
   （**不依赖 provider**、**不抛异常**，返回缺失项与违规项）；
3. :func:`export_sql_type` / :func:`export_types_from_rules` —— 导出时的列类型。

三处各自只需要一张「契约类型 → 目标词汇」的**派生表**
（:data:`JSON_SCHEMA_TYPES` / :data:`EXPORT_SQL_TYPES`），
**没有任何一处再手写字段名、必填、枚举或范围**。这就是「不为同一契约建立
第二份手工真源」的落点：改契约 ⇒ 三处同时变。

``validate_target_fields`` 保留抛异常的老语义（严格调用方依赖它），
但实现改为委托 :func:`inspect_target_fields` —— 判据只有一份。
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Literal
from urllib.parse import urlparse

Sensitivity = Literal["public", "internal", "sensitive", "personal", "highly_sensitive"]

#: 契约 ``data_type`` → JSON Schema 类型名的**唯一**映射。
#: 以前这张表写在 ``field_contract_schema`` 的函数体里，而校验侧另有一套
#: ``if kind in {...}`` 分支 —— 两份表漂移过一次（``enum`` 在校验侧被当字符串、
#: 在 schema 侧也是字符串，但 ``dict``/``array`` 的别名只在其中一边）。
JSON_SCHEMA_TYPES: dict[str, str] = {
    "text": "string", "string": "string", "date": "string", "datetime": "string",
    "url": "string", "enum": "string", "number": "number", "float": "number", "money": "number",
    "integer": "integer", "int": "integer", "boolean": "boolean", "bool": "boolean",
    "list": "array", "array": "array", "object": "object", "dict": "object",
}

#: 契约 ``data_type`` → 导出列类型（DuckDB 方言）的**唯一**映射。
#:
#: **未列出的类型不产生类型意见**（返回 ``None``）——导出器据此退回样本推断。
#: 这是刻意的：``text`` / ``date`` / ``url`` / ``enum`` / ``list`` / ``object`` 在
#: 交付里本来就以字符串落地，替它们「声明」VARCHAR 等于用契约去覆盖一个
#: 没有争议的事实，只会掩盖样本异常。
EXPORT_SQL_TYPES: dict[str, str] = {
    "integer": "INTEGER", "int": "INTEGER",
    "number": "DOUBLE", "float": "DOUBLE", "money": "DOUBLE",
    "boolean": "BOOLEAN", "bool": "BOOLEAN",
}

#: 允许出现在导出 DDL 里的类型名白名单。契约来的类型名**同样**要过这道校验 ——
#: 与列名走 ``_validate_column_names`` 是同一条纪律：声明不能绕过校验。
ALLOWED_EXPORT_SQL_TYPES: frozenset[str] = frozenset(EXPORT_SQL_TYPES.values()) | {"VARCHAR"}

#: 漂移判据名（与 ``quality.semantic_changes.DRIFT_CHECKS`` 的键一一对应）。
DRIFT_KINDS: tuple[str, ...] = ("enum_set", "null_rate", "magnitude")


@dataclass(frozen=True, slots=True)
class FieldContract:
    name: str
    data_type: str
    meaning: str
    required: bool = False
    unique: bool = False
    enum: tuple[Any, ...] = ()
    evidence_required: bool = True
    sensitivity: Sensitivity = "public"
    nullable: bool | None = None
    allow_empty: bool = False
    minimum: float | None = None
    maximum: float | None = None
    items: dict[str, Any] | None = None
    properties: dict[str, Any] | None = None
    additional_properties: bool = False
    min_length: int | None = None
    max_length: int | None = None
    #: 是否写进**发给 provider 的 json_schema**。
    #:
    #: 存在的原因：本地校验必须容忍历史兼容键（``messages`` / ``nodes`` / ``edges``
    #: / ``summary``），而请求体必须保持严格（``additionalProperties: false``）。
    #: 与其为此写第二份契约，不如在**同一份**契约上声明「这一项不外发」——
    #: 声明本身就是可审的，而不是两份表靠人同步。
    provider_visible: bool = True

    def to_rule(self) -> dict[str, Any]:
        rule = {"type": self.data_type, "required": self.required, "allow_empty": self.allow_empty,
                "values": list(self.enum), "min": self.minimum, "max": self.maximum,
                "items": self.items, "properties": self.properties,
                "additional_properties": self.additional_properties,
                "min_length": self.min_length, "max_length": self.max_length}
        if self.nullable is not None:
            rule["nullable"] = self.nullable
        return rule


@dataclass(frozen=True, slots=True)
class DatasetContract:
    dataset: str
    version: str
    fields: tuple[FieldContract, ...]
    quality_threshold: float = 0.8
    retention_days: int | None = None
    consumers: tuple[str, ...] = ()

    def to_mapping(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class ContractImpact:
    compatibility: Literal["compatible", "migration_required", "breaking"]
    added: tuple[str, ...]
    removed: tuple[str, ...]
    type_changes: tuple[str, ...]
    required_changes: tuple[str, ...]
    affected_consumers: tuple[str, ...]
    historical_reprocess_required: bool
    constraint_changes: tuple[str, ...] = ()
    meaning_changes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ValidationOutcome:
    """一次本地校验的**全部**结果（不抛异常）。

    * ``missing``：必填但没有有效值的字段；
    * ``violations``：类型/枚举/范围/长度/未声明键等**硬违规**。

    「不抛」是结构化输出加固的关键：模型输出不合 schema 时调用方要**保留原文
    并记 review_required**，而不是让异常把整批数据带走。
    """

    missing: tuple[str, ...] = ()
    violations: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.missing and not self.violations


def _tightens_rule(before: dict[str, Any], after: dict[str, Any], depth: int = 0) -> bool:
    """Conservatively detect restrictions that may invalidate stored JSON values."""
    if depth > 20:
        return before != after
    if before.get("type", "text") != after.get("type", "text"):
        return True
    for key in ("required",):
        if after.get(key, False) and not before.get(key, False):
            return True
    if after.get("nullable") is False and before.get("nullable") is not False:
        return True
    if before.get("nullable") is True and after.get("nullable") is not True:
        return True
    if before.get("allow_empty", False) and not after.get("allow_empty", False):
        return True
    for key in ("min", "min_length", "max", "max_length"):
        old, new = before.get(key), after.get(key)
        if new is not None and (old is None or (new > old if key.startswith("min") else new < old)):
            return True
    if after.get("type") == "enum" and any(item not in after.get("values", []) for item in before.get("values", [])):
        return True
    old_items, new_items = before.get("items"), after.get("items")
    if new_items is not None and (old_items is None or _tightens_rule(old_items, new_items, depth + 1)):
        return True
    old_properties, new_properties = before.get("properties"), after.get("properties")
    if new_properties is not None:
        if old_properties is None:
            return True
        if before.get("additional_properties", False) and not after.get("additional_properties", False):
            return True
        if set(old_properties) - set(new_properties) and not after.get("additional_properties", False):
            return True
        for name, rule in new_properties.items():
            if name not in old_properties:
                if rule.get("required", False) or before.get("additional_properties", False):
                    return True
            elif _tightens_rule(old_properties[name], rule, depth + 1):
                return True
    return False


def analyse_contract_change(before: DatasetContract, after: DatasetContract) -> ContractImpact:
    old = {field.name: field for field in before.fields}
    new = {field.name: field for field in after.fields}
    added = tuple(sorted(set(new) - set(old)))
    removed = tuple(sorted(set(old) - set(new)))
    type_changes = tuple(sorted(name for name in set(old) & set(new) if old[name].data_type != new[name].data_type))
    required = tuple(sorted(name for name in set(old) & set(new) if not old[name].required and new[name].required))
    constraints = tuple(sorted(name for name in set(old) & set(new) if (
        _tightens_rule(old[name].to_rule(), new[name].to_rule())
        or (new[name].unique and not old[name].unique)
        or (new[name].evidence_required and not old[name].evidence_required)
    )))
    meanings = tuple(sorted(name for name in set(old) & set(new) if old[name].meaning != new[name].meaning))
    if removed or type_changes or meanings:
        level: Literal["compatible", "migration_required", "breaking"] = "breaking"
    elif required or constraints or any(new[name].required for name in added) or after.quality_threshold > before.quality_threshold:
        level = "migration_required"
    else:
        level = "compatible"
    return ContractImpact(level, added, removed, type_changes, required, tuple(sorted(set(before.consumers) | set(after.consumers))), level != "compatible", constraints, meanings)


class SchemaRegistry:
    def __init__(self) -> None:
        self._contracts: dict[tuple[str, str], DatasetContract] = {}

    def register(self, contract: DatasetContract) -> None:
        key = (contract.dataset, contract.version)
        if key in self._contracts and self._contracts[key] != contract:
            raise ValueError("同一数据契约版本不可覆盖")
        if len({field.name for field in contract.fields}) != len(contract.fields):
            raise ValueError("数据契约字段名不能重复")
        self._contracts[key] = contract

    def get(self, dataset: str, version: str) -> DatasetContract:
        return self._contracts[(dataset, version)]

    def contracts(self) -> tuple[DatasetContract, ...]:
        return tuple(self._contracts.values())



def compile_field_contract(name: str, rule: dict[str, Any]) -> FieldContract:
    """Compile the existing selector/AI rule shape without converting source values."""
    if not isinstance(rule, dict):
        raise ValueError(f"字段 {name} 契约必须是对象")
    for key in ("required", "nullable", "allow_empty", "additional_properties"):
        if key in rule and rule[key] is not None and type(rule[key]) is not bool:
            raise ValueError(f"字段 {name} 的 {key} 必须是布尔值")
    for key in ("min", "max"):
        bound = rule.get(key)
        if bound is not None and (type(bound) not in (int, float) or not math.isfinite(bound)):
            raise ValueError(f"字段 {name} 的 {key} 必须是有限数字")
    for key in ("min_length", "max_length"):
        bound = rule.get(key)
        if bound is not None and (type(bound) is not int or bound < 0):
            raise ValueError(f"字段 {name} 的 {key} 必须是非负整数")
    if rule.get("min") is not None and rule.get("max") is not None and rule["min"] > rule["max"]:
        raise ValueError(f"字段 {name} 数值范围倒置")
    for key in ("items", "properties"):
        if rule.get(key) is not None and not isinstance(rule[key], dict):
            raise ValueError(f"字段 {name} 的 {key} 必须是对象")
    return FieldContract(name, str(rule.get("type", "text")).casefold(), str(rule.get("description", "")),
                         required=rule.get("required", False), enum=tuple(rule.get("values", [])),
                         nullable=rule.get("nullable"), allow_empty=rule.get("allow_empty", False),
                         minimum=rule.get("min"), maximum=rule.get("max"), items=rule.get("items"),
                         properties=rule.get("properties"), additional_properties=rule.get("additional_properties", False),
                         min_length=rule.get("min_length"), max_length=rule.get("max_length"))


def _json_schema_property(contract: FieldContract, *, enforce_required: bool, _depth: int) -> dict[str, Any]:
    """契约 → JSON Schema 属性项。**这是 schema 侧唯一的实现**。"""
    if contract.data_type not in JSON_SCHEMA_TYPES:
        raise ValueError(f"字段 {contract.name} 未知类型: {contract.data_type}")
    kind = JSON_SCHEMA_TYPES[contract.data_type]
    nullable = contract.nullable is True or (contract.nullable is None and not contract.required)
    item: dict[str, Any] = {"type": [kind, "null"] if nullable else kind}
    if contract.meaning:
        item["description"] = contract.meaning
    if contract.data_type == "enum":
        if not contract.enum:
            raise ValueError(f"字段 {contract.name} 枚举不能为空")
        item["enum"] = [*contract.enum, *([None] if nullable else [])]
    if kind in {"number", "integer"}:
        for key, bound in (("minimum", contract.minimum), ("maximum", contract.maximum)):
            if bound is not None:
                item[key] = bound
    if kind in {"string", "array", "object"}:
        suffix = {"string": "Length", "array": "Items", "object": "Properties"}[kind]
        for prefix, bound in (("min", contract.min_length), ("max", contract.max_length)):
            if bound is not None:
                item[prefix + suffix] = bound
    if kind == "array" and contract.items is not None:
        child = field_contract_schema({"item": {**contract.items, "required": True}}, _depth=_depth + 1)
        item["items"] = child["properties"]["item"]
    if kind == "object":
        if contract.properties is None:
            item["additionalProperties"] = True
        else:
            children = field_contract_schema(contract.properties, enforce_required=enforce_required, _depth=_depth + 1)
            item.update(properties=children["properties"], required=children["required"],
                        additionalProperties=contract.additional_properties)
    return item


def field_contract_schema(
    schema: dict[str, dict[str, Any]], *, enforce_required: bool = True, _depth: int = 0,
) -> dict[str, Any]:
    """Compile the same field rules for provider guidance; local validation remains authoritative."""
    if _depth > 20:
        raise ValueError("字段契约超过嵌套深度限制")
    properties: dict[str, Any] = {}
    required = []
    for name, rule in schema.items():
        contract = compile_field_contract(name, rule)
        properties[name] = _json_schema_property(contract, enforce_required=enforce_required, _depth=_depth)
        if enforce_required and contract.required:
            required.append(name)
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


def contract_json_schema(contract: DatasetContract, *, enforce_required: bool = True) -> dict[str, Any]:
    """(a) 发给 LLM 的 ``json_schema`` —— 由注册契约派生，不手写字段。

    ``provider_visible=False`` 的字段不外发（本地校验仍然认它们）。
    """
    properties: dict[str, Any] = {}
    required: list[str] = []
    for field in contract.fields:
        if not field.provider_visible:
            continue
        properties[field.name] = _json_schema_property(field, enforce_required=enforce_required, _depth=0)
        if enforce_required and field.required:
            required.append(field.name)
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


def _type_matches(kind: str, item: Any) -> bool:
    if kind in {"number", "float", "money"}:
        return type(item) is int or (type(item) is float and math.isfinite(item))
    if kind in {"integer", "int"}:
        return type(item) is int
    if kind in {"boolean", "bool"}:
        return type(item) is bool
    if kind in {"text", "string", "date", "datetime", "url", "enum"}:
        return isinstance(item, str)
    if kind in {"list", "array"}:
        return isinstance(item, list)
    if kind in {"object", "dict"}:
        return isinstance(item, dict)
    raise ValueError(f"未知类型: {kind}")


def inspect_target_fields(
    value: dict[str, Any], schema: dict[str, dict[str, Any]], *, allow_extra: bool = False, _depth: int = 0,
) -> ValidationOutcome:
    """本地校验的**唯一实现**：收集全部问题，不抛异常。

    与老 :func:`validate_target_fields` 的差别只有「抛 / 不抛」：遍历顺序、
    判据与错误文案逐字相同，所以严格调用方拿到的第一个异常与以前一致。

    保留老语义的两点（不要在加固时顺手改掉）：

    * 缺失值按 ``nullable`` / ``allow_empty`` 区分「合法的空」与「缺失」；
    * 必填字段在分块合并后由调用方再判一次。
    """
    missing: list[str] = []
    violations: list[str] = []
    if not isinstance(value, dict) or _depth > 20:
        violations.append("目标字段必须是有限深度的 JSON 对象")
        return ValidationOutcome(tuple(missing), tuple(violations))
    unknown = set(value) - set(schema)
    if unknown and not allow_extra:
        violations.append(f"AI 目标字段未声明: {', '.join(sorted(str(key) for key in unknown))}")
    for name, rule in schema.items():
        contract = compile_field_contract(name, rule)
        if name not in value:
            if contract.required:
                missing.append(name)
            continue
        item = value[name]
        if item is None:
            if contract.nullable is False:
                violations.append(f"AI 目标字段 {name} 不允许 null")
            if contract.required and contract.nullable is not True:
                missing.append(name)
            continue
        if (item == "" or item == []) and not contract.allow_empty:
            if contract.required:
                missing.append(name)
            continue
        kind = contract.data_type
        try:
            valid = _type_matches(kind, item)
        except ValueError:
            violations.append(f"AI 目标字段 {name} 未知类型: {kind}")
            continue
        if not valid:
            violations.append(f"AI 目标字段 {name} 类型错误: 需要 {kind}")
            continue
        if kind in {"date", "datetime"}:
            try:
                datetime.fromisoformat(item.replace("Z", "+00:00"))
            except ValueError:
                violations.append(f"AI 目标字段 {name} 需要 ISO 日期")
                continue
        if kind == "url":
            parsed = urlparse(item)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                violations.append(f"AI 目标字段 {name} 需要 HTTP(S) URL")
                continue
        if kind == "enum" and item not in contract.enum:
            violations.append(f"AI 目标字段 {name} 不在枚举范围")
            continue
        if type(item) in (int, float):
            if contract.minimum is not None and item < contract.minimum:
                violations.append(f"AI 目标字段 {name} 超出 min 范围")
                continue
            if contract.maximum is not None and item > contract.maximum:
                violations.append(f"AI 目标字段 {name} 超出 max 范围")
                continue
        if isinstance(item, (str, list, dict)):
            if contract.min_length is not None and len(item) < contract.min_length:
                violations.append(f"AI 目标字段 {name} 短于最小长度")
                continue
            if contract.max_length is not None and len(item) > contract.max_length:
                violations.append(f"AI 目标字段 {name} 长于最大长度")
                continue
        if isinstance(item, list) and contract.items is not None:
            for index, child in enumerate(item):
                child_name = f"{name}[{index}]"
                child_rule = {**contract.items, "required": True}
                child_outcome = inspect_target_fields({child_name: child}, {child_name: child_rule}, _depth=_depth + 1)
                if child_outcome.violations:
                    violations.extend(child_outcome.violations)
                elif child_outcome.missing:
                    violations.append(f"AI 目标字段 {child_name} 缺少有效值")
        if isinstance(item, dict) and contract.properties is not None:
            child_outcome = inspect_target_fields(item, contract.properties,
                                                  allow_extra=contract.additional_properties, _depth=_depth + 1)
            missing.extend(f"{name}.{child}" for child in child_outcome.missing)
            violations.extend(child_outcome.violations)
    return ValidationOutcome(tuple(missing), tuple(violations))


def validate_target_fields(
    value: dict[str, Any], schema: dict[str, dict[str, Any]], *, allow_extra: bool = False, _depth: int = 0,
) -> list[str]:
    """严格版本：有任何硬违规即抛 ``ValueError``（第一个违规，顺序与遍历一致）。

    判据与 :func:`inspect_target_fields` **同源**（本函数只做「收集 → 抛第一个」）。
    结构化输出加固后，AI 提取路径改用不抛的 :func:`inspect_target_fields`；
    这里保留给仍然要求 fail-closed 的调用方。
    """
    outcome = inspect_target_fields(value, schema, allow_extra=allow_extra, _depth=_depth)
    if outcome.violations:
        raise ValueError(outcome.violations[0])
    return list(outcome.missing)


def inspect_contract_values(contract: DatasetContract, value: dict[str, Any]) -> ValidationOutcome:
    """(b) 用注册契约做本地校验（不依赖 provider、不抛异常）。"""
    schema = {field.name: field.to_rule() for field in contract.fields}
    return inspect_target_fields(value, schema)


def export_sql_type(field: FieldContract) -> str | None:
    """(c) 契约 → 导出列类型；该类型不产生意见时返回 ``None``。"""
    return EXPORT_SQL_TYPES.get(field.data_type)


def contract_export_types(contract: DatasetContract) -> dict[str, str]:
    return {field.name: sql for field in contract.fields if (sql := export_sql_type(field)) is not None}


def export_types_from_rules(rules: dict[str, Any] | None) -> dict[str, str]:
    """从 ``extract.fields`` 规则派生导出类型意见。

    ★ **只收显式声明了 ``type`` 的字段**。理由：``compile_field_contract`` 对缺省
    ``type`` 取 ``"text"``，若把缺省也当成声明，导出器会把大量「配置没写类型、
    数据其实是整数」的列从 INTEGER 改成 VARCHAR —— 那是引入契约造成的**行为回归**，
    不是加固。规则编译失败（脏配置）同样不给意见，让导出走原路径。
    """
    declared: dict[str, str] = {}
    for name, rule in (rules or {}).items():
        if not isinstance(rule, dict) or "type" not in rule:
            continue
        try:
            contract = compile_field_contract(str(name), rule)
        except ValueError:
            continue
        sql = export_sql_type(contract)
        if sql is not None:
            declared[str(name)] = sql
    return declared


def contract_from_field_rules(dataset: str, rules: dict[str, Any] | None, *, version: str = "1") -> DatasetContract:
    """把 ``extract.fields`` 规则编译成一份契约；脏规则跳过（不抛）。"""
    fields: list[FieldContract] = []
    for name, rule in (rules or {}).items():
        if not isinstance(rule, dict):
            continue
        try:
            fields.append(compile_field_contract(str(name), rule))
        except ValueError:
            continue
    return DatasetContract(dataset, version, tuple(fields))


def contract_drift_kinds(contract: DatasetContract) -> tuple[str, ...]:
    """这份契约挂哪些漂移判据 —— **由字段类型派生**，不手写第二张表。

    门禁 ``check_schema_drift_coverage`` 要求每个注册契约至少得到一条判据，
    防「契约存在但从不检查」。
    """
    kinds: list[str] = []
    if any(field.data_type == "enum" or field.enum for field in contract.fields):
        kinds.append("enum_set")
    # 可空 / 非必填 ⇒ 空值率有意义；全字段「必填且明确不可空」时该判据无对象可查。
    if any(field.nullable is not False or not field.required for field in contract.fields):
        kinds.append("null_rate")
    if any(field.data_type in {"number", "float", "money", "integer", "int"} for field in contract.fields):
        kinds.append("magnitude")
    return tuple(kind for kind in DRIFT_KINDS if kind in kinds)


# ── 生产注册表：AI 结构化输出的三份契约（唯一真源）────────────────────────

#: ``extraction/ai_graph`` 每个分块的响应外壳。
#:
#: ``messages`` / ``nodes`` / ``edges`` / ``summary`` 是历史兼容键：本地校验**认**
#: 它们（老响应仍能过），但 ``provider_visible=False`` ⇒ 不进请求体的 json_schema，
#: 请求保持 ``additionalProperties: false`` 的严格形态。
AI_EXTRACTION_RESPONSE = DatasetContract(
    "ai_extraction_response", "1", (
        FieldContract("fields", "object", "模型提取的字段值映射", required=True),
        FieldContract("confidence", "number", "模型自报置信度（0 到 1）",
                      minimum=0.0, maximum=1.0, nullable=False),
        FieldContract("evidence", "object", "逐字段原文证据", required=True),
        FieldContract("messages", "list", "历史兼容：图节点消息", provider_visible=False),
        FieldContract("nodes", "list", "历史兼容：图节点", provider_visible=False),
        FieldContract("edges", "list", "历史兼容：图边", provider_visible=False),
        FieldContract("summary", "text", "历史兼容：摘要", provider_visible=False),
    ),
)

#: 单个字段的原文证据。
AI_EVIDENCE_TRACE = DatasetContract(
    "ai_evidence_trace", "1", (
        FieldContract("quote", "text", "Exact source text containing the extracted value",
                      required=True, min_length=1),
        FieldContract("raw_value", "text", "模型给出的原始值", nullable=True),
    ),
)

#: ``extraction/adaptive_extractor`` 的选择器候选。
SELECTOR_CANDIDATE = DatasetContract(
    "selector_candidate", "1", (
        FieldContract("rule_type", "enum", "选择器类型", required=True, enum=("css", "xpath")),
        FieldContract("selector", "text", "候选选择器", required=True),
    ),
)

#: 生产里真实注册的契约。门禁读它，判「契约存在但从不检查」。
PRODUCTION_CONTRACTS: tuple[DatasetContract, ...] = (
    AI_EXTRACTION_RESPONSE,
    AI_EVIDENCE_TRACE,
    SELECTOR_CANDIDATE,
)


def production_registry() -> SchemaRegistry:
    registry = SchemaRegistry()
    for contract in PRODUCTION_CONTRACTS:
        registry.register(contract)
    return registry
