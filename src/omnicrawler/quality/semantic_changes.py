from __future__ import annotations

import hashlib
import json
import math
import re
import statistics
from dataclasses import asdict, dataclass
from difflib import SequenceMatcher
from itertools import product
from typing import Any


@dataclass(frozen=True, slots=True)
class SemanticChange:
    change_type: str
    identity: str
    similarity: float
    added_fields: tuple[str, ...] = ()
    removed_fields: tuple[str, ...] = ()
    modified_fields: tuple[str, ...] = ()
    before: dict[str, Any] | None = None
    after: dict[str, Any] | None = None
    #: 该变化是否属于**首个同步周期的基线**（首轮把初始记录记为 added 时置 True）。
    #: 它是**事实**：数据层只如实标注；是否据此提示用户由 UI / 通知层决定
    #: （见 quality_report.notifiable_changes）。放在字段末尾以免既有位置参数构造错位。
    baseline: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class ObservedFieldChange(SemanticChange):
    """Coverage diagnostics about partial rows, never additional change events."""

    unobserved_fields: tuple[str, ...] = ()
    observed_again_after_gap: tuple[str, ...] = ()
    unknown_fields: tuple[str, ...] = ()


def classify_observed_fields(
    change: SemanticChange, *, earlier_values: dict[str, Any] | None = None,
) -> SemanticChange:
    """Reclassify *only* a caller-verified, same-source observation pair.

    The caller owns coverage, identity, source and historical evidence checks.
    A field absent from a partial row is not a removal. A field newly visible
    after a gap is comparable only to a proven earlier value, including null.
    Keep the two original snapshots intact, even when that comparison succeeds.
    """
    if (change.change_type != "modified" or change.before is None or change.after is None
            or not (change.added_fields or change.removed_fields)):
        return change
    prior = earlier_values or {}
    seen_again = tuple(name for name in change.added_fields if name in prior)
    unknown = tuple(name for name in change.added_fields if name not in prior)
    modified = list(change.modified_fields)
    modified.extend(name for name in seen_again if not values_equal(prior[name], change.after[name]))
    return ObservedFieldChange(
        "modified" if modified else "unchanged", change.identity, change.similarity,
        modified_fields=tuple(sorted(modified)), before=change.before, after=change.after, baseline=change.baseline,
        unobserved_fields=change.removed_fields, observed_again_after_gap=seen_again, unknown_fields=unknown,
    )


def entity_checkpoint_key(record_type: str, identity: str) -> str:
    """Address a presence tombstone without scanning checkpoint payloads."""
    return "entity:" + hashlib.sha256(json.dumps([record_type, identity], ensure_ascii=False).encode()).hexdigest()


def normalize_value(value: Any) -> Any:
    if isinstance(value, str):
        return re.sub(r"\s+", " ", value).strip()
    if isinstance(value, dict):
        return {str(key): normalize_value(item) for key, item in sorted(value.items())}
    if isinstance(value, list):
        return [normalize_value(item) for item in value]
    return value


def _equal_normalized(left: Any, right: Any) -> bool:
    if type(left) is bool or type(right) is bool:
        return type(left) is type(right) and left == right
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_equal_normalized(value, right[key]) for key, value in left.items())
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(_equal_normalized(one, two) for one, two in zip(left, right, strict=True))
    return left == right


def values_equal(left: Any, right: Any) -> bool:
    """Normalize text while preserving boolean types throughout nested values."""
    return _equal_normalized(normalize_value(left), normalize_value(right))


def _key_number_form(value: Any) -> Any:
    """Canonicalize only exactly integral JSON floats; never coerce bool, strings or large ints."""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, list):
        return [_key_number_form(item) for item in value]
    if isinstance(value, dict):
        return {key: _key_number_form(item) for key, item in value.items()}
    return value


def _key_digest(parts: list[tuple[str, Any]]) -> str:
    stable = json.dumps(parts, ensure_ascii=False, default=str)
    return "key:" + hashlib.sha256(stable.encode()).hexdigest()


def legacy_identity_lookups(data: dict[str, Any], fields: tuple[str, ...]) -> set[str] | None:
    """Old indexed keys for equivalent values. Complex keys fall back to observed data, never 2**N lookups."""
    values = [normalize_value(data[key]) for key in fields]
    variants: list[list[Any]] = []
    count = 1
    for value in values:
        if isinstance(value, (list, dict)):
            return None
        forms = [value]
        if type(value) is int or (isinstance(value, float) and value.is_integer()):
            integer = int(value)
            forms = [integer]
            try:
                real = float(integer)
            except OverflowError:
                real = math.inf
            if real == integer:
                forms.append(real)
                if integer == 0:
                    forms.append(-0.0)
        count *= len(forms)
        if count > 16:
            return None
        variants.append(forms)
    return {_key_digest(list(zip(fields, values, strict=True))) for values in product(*variants)}


def legacy_key_digest(data: dict[str, Any], fields: tuple[str, ...]) -> str:
    return _key_digest([(key, normalize_value(data[key])) for key in fields])


_INFERRED_FIELDS = (
    "id", "identifier", "uuid", "doi", "编号", "url", "link", "链接地址", "title", "标题", "name", "名称",
)
# Legacy inferred keys used Python's str(value). Only text that could have been
# the actual spelling of a JSON scalar needs a new namespace; "001" stays "001".
_NUMERIC_SPELLING = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:e[+-][0-9]+)?")


def _legacy_scalar_text(value: str) -> bool:
    if value in {"True", "False", "inf", "-inf", "nan"}:
        return True
    if not _NUMERIC_SPELLING.fullmatch(value):
        return False
    if "." not in value and "e" not in value:
        return value != "-0"
    return str(float(value)) == value


def _inferred_field(data: dict[str, Any]) -> tuple[str, Any] | None:
    for key in _INFERRED_FIELDS:
        if (value := data.get(key)) not in (None, "", []):
            return key, normalize_value(value)
    return None


def historical_record_data(payload: Any) -> dict[str, Any]:
    """A historical key alone cannot prove the type of a saved record."""
    try:
        record = json.loads(payload)
    except (TypeError, ValueError) as error:
        raise ValueError("Cannot verify historical identity: invalid stored record") from error
    if not isinstance(record, dict):
        raise ValueError("Cannot verify historical identity: invalid stored record")
    return record


def inferred_legacy_keys(data: dict[str, Any]) -> set[str]:
    """Bounded, indexed prior spellings. A candidate is never proof without its stored payload."""
    selected = _inferred_field(data)
    if selected is None:
        return set()
    field, value = selected
    if type(value) not in (int, float, bool) and not (isinstance(value, str) and _legacy_scalar_text(value)):
        return set()
    forms = {str(value)}
    number = _key_number_form(value)
    if type(number) is int:
        forms.add(str(number))
        try:
            real = float(number)
        except OverflowError:
            real = math.inf
        if real == number:
            forms.add(str(real))
            if number == 0:
                forms.add("-0.0")
    return {f"{field}:{form}" for form in forms}


def public_record_identity(identity: str) -> str:
    """Keep existing numeric/boolean labels in reviews without confusing them with numeric-looking strings."""
    if identity.startswith(("number:", "boolean:")):
        return identity.split(":", 1)[1]
    return identity


def record_identity(data: dict[str, Any], source_url: str = "", *, identity_fields: tuple[str, ...] = ()) -> str:
    return public_record_identity(stored_record_identity(data, source_url, identity_fields=identity_fields))


def stored_record_identity(data: dict[str, Any], source_url: str = "", *, identity_fields: tuple[str, ...] = ()) -> str:
    if identity_fields:
        if any(data.get(key) in (None, "", []) for key in identity_fields):
            raise ValueError("显式业务主键缺失；不能退化为标题或内容身份")
        return _key_digest([(key, _key_number_form(normalize_value(data[key]))) for key in identity_fields])
    selected = _inferred_field(data)
    if selected is not None:
        key, value = selected
        if isinstance(value, bool):
            return f"boolean:{key}:{value}"
        if isinstance(value, (int, float)):
            return f"number:{key}:{_key_number_form(value)}"
        if isinstance(value, str) and _legacy_scalar_text(value):
            return f"text:{key}:{value}"
        return f"{key}:{value}"
    stable = json.dumps(normalize_value(data), ensure_ascii=False, sort_keys=True, default=str)
    return "hash:" + hashlib.sha256(f"{source_url}|{stable}".encode()).hexdigest()[:24]


def _ignored_names(ignored_fields: set[str] | None) -> set[str]:
    return {"fetched_at", "updated_at", "crawl_time", "timestamp"} if ignored_fields is None else {
        key.casefold() for key in ignored_fields
    }


def semantic_hash(data: dict[str, Any], *, ignored_fields: set[str] | None = None) -> str:
    """Fingerprint the normalized JSON representation; equivalent numbers may have different spellings."""
    ignored = _ignored_names(ignored_fields)
    cleaned = {key: value for key, value in data.items() if key.casefold() not in ignored}
    payload = json.dumps(normalize_value(cleaned), ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _field_changes(
    before: dict[str, Any], after: dict[str, Any], ignored_fields: set[str] | None,
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    ignored = _ignored_names(ignored_fields)
    before_keys = {key for key in before if key.casefold() not in ignored}
    after_keys = {key for key in after if key.casefold() not in ignored}
    added = tuple(sorted(after_keys - before_keys))
    removed = tuple(sorted(before_keys - after_keys))
    modified = tuple(
        sorted(
            key for key in before_keys & after_keys
            if not values_equal(before[key], after[key])
        )
    )
    return added, removed, modified


def same_record_data(
    before: dict[str, Any], after: dict[str, Any], *, ignored_fields: set[str] | None = None,
) -> bool:
    """Check duplicate observations using the field diff, without computing display similarity."""
    return not any(_field_changes(before, after, ignored_fields))


def compare_record_data(
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
    *,
    identity: str = "",
    ignored_fields: set[str] | None = None,
) -> SemanticChange:
    if before is None and after is not None:
        return SemanticChange("added", identity, 0.0, added_fields=tuple(sorted(after)), after=after)
    if before is not None and after is None:
        return SemanticChange("removed", identity, 0.0, removed_fields=tuple(sorted(before)), before=before)
    before = before or {}
    after = after or {}
    added, removed, modified = _field_changes(before, after, ignored_fields)
    left = json.dumps(normalize_value(before), ensure_ascii=False, sort_keys=True, default=str)
    right = json.dumps(normalize_value(after), ensure_ascii=False, sort_keys=True, default=str)
    similarity = 1.0 if left == right else round(SequenceMatcher(None, left, right).ratio(), 4)
    change_type = "unchanged" if not (added or removed or modified) else "modified"
    return SemanticChange(change_type, identity, similarity, added, removed, modified, before, after)


# ══════════════════════════════════════════════════════════════════════
# 语义漂移（2026-12-05）—— 字段级 diff 抓不到的三类变化
# ══════════════════════════════════════════════════════════════════════
#
# :func:`compare_record_data` 比的是**一条记录的前后两个版本**，它能看见
# 「字段增删改」，但结构上**看不见**下面三类：
#
# * 枚举重标：字段还是那个字段，值域换了（"在售" → "已上架"）；
# * 空值率漂移：字段还在，只是最近一半的记录都空了；
# * 量级漂移：单位从「元」变成「万元」，中位数跳一个数量级。
#
# 三者都要**两批记录**才谈得上「漂移」，所以判据入口是
# ``{字段: [值, ...]}`` 的两批，而不是单条记录。
#
# ## 告警而非阻断
#
# 分布变化可能是**真实业务变化**（换季、促销、改版）。因此这里只产出
# :class:`DriftFinding` 供上层记 ``review_required`` 与提示用户，
# **不拒绝任何记录、不阻断采集**。
#
# ## 阈值为什么这么取
#
# 每一类都要求两批各自达到 :data:`DRIFT_MIN_RECORDS` —— 样本太少时
# 「中位数变了」「空值率变了」只是噪声，报出来会让复核队列失去意义。
# 枚举与量级两类另有**误报护栏**（见各自 docstring），因为它们的误报代价
# 最高：把「换了批商品」误报成「单位变了」。

#: 参与漂移判定的最小批大小（两批各自都要达到）。
DRIFT_MIN_RECORDS = 20

#: 空值率漂移的最小绝对差（0.2 = 20 个百分点）。
#: 取 0.2 而不是 0.05：空值率本身随采集时段波动，几个百分点的变化没有复核价值。
DRIFT_NULL_RATE_DELTA = 0.2

#: 量级漂移的倍数门槛（10 = 一个数量级）。
DRIFT_MAGNITUDE_RATIO = 10.0

#: 枚举判据只认「值域小且值会重复」的字段：两批的相异值数都不得超过该上限。
DRIFT_ENUM_MAX_DISTINCT = 50

#: 枚举判据要求两批的「相异值 / 记录数」都不超过该比例。
#: 接近 1 说明几乎每条都是新值（标题、编号、链接）—— 那不是枚举，
#: 拿它比集合只会把「换了一批商品」误报成「枚举变了」。
DRIFT_ENUM_MAX_DISTINCT_RATIO = 0.5

#: 一个枚举值要在某批里出现至少这么多次才算「存在」（单次出现视为噪声）。
DRIFT_ENUM_MIN_SUPPORT = 2

#: 量级判据要求数值占比不低于该比例（否则是「偶尔有几个数字的文本列」）。
DRIFT_MAGNITUDE_MIN_NUMERIC_RATIO = 0.9


@dataclass(frozen=True, slots=True)
class DriftFinding:
    """一条语义漂移告警。

    ``kind`` 取自 :data:`DRIFT_CHECKS` 的键；``before`` / ``after`` 是两批的
    **可审事实**（不是结论），让复核者能自己判断是业务变化还是采集坏了。
    """

    field: str
    kind: str
    before: dict[str, Any]
    after: dict[str, Any]
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _is_missing(value: Any) -> bool:
    return value is None or value == "" or value == []


def _numeric(value: Any) -> float | None:
    """只认真正的数字类型；布尔不是数字，字符串不做猜测解析。

    刻意**不**解析字符串：导出前的数值列常是 ``"1,299.00"`` 这类文本，
    在这里猜着解析会把「格式变了」与「量级变了」混成一谈。
    """
    if type(value) not in (int, float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _counts(values: list[Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for value in values:
        if _is_missing(value):
            continue
        key = json.dumps(normalize_value(value), ensure_ascii=False, sort_keys=True, default=str)
        counts[key] = counts.get(key, 0) + 1
    return counts


def _supported_values(values: list[Any]) -> set[str]:
    return {key for key, count in _counts(values).items() if count >= DRIFT_ENUM_MIN_SUPPORT}


def check_enum_set(
    before: list[Any], after: list[Any], *, field: str, min_records: int = DRIFT_MIN_RECORDS,
) -> DriftFinding | None:
    """(b) 枚举集合变化：新增 / 消失的枚举值。

    误报护栏（两条都要满足才比较）：

    * 两批各自的相异值数 ≤ :data:`DRIFT_ENUM_MAX_DISTINCT`；
    * 两批各自的「相异值 / 记录数」≤ :data:`DRIFT_ENUM_MAX_DISTINCT_RATIO`。

    两者一起把「标题 / 编号 / 链接」这类高基数列排除掉 —— 那些列每次抓都
    换一批值，比集合等于把「换了一批商品」报成「枚举重标」。
    """
    if len(before) < min_records or len(after) < min_records:
        return None
    before_counts, after_counts = _counts(before), _counts(after)
    for counts, values in ((before_counts, before), (after_counts, after)):
        if len(counts) > DRIFT_ENUM_MAX_DISTINCT:
            return None
        if len(counts) / max(1, len(values)) > DRIFT_ENUM_MAX_DISTINCT_RATIO:
            return None
    before_values, after_values = _supported_values(before), _supported_values(after)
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


def check_null_rate(
    before: list[Any], after: list[Any], *, field: str, min_records: int = DRIFT_MIN_RECORDS,
) -> DriftFinding | None:
    """(c) 空值率漂移：缺失（None / 空串 / 空列表）占比的绝对差 ≥ 阈值。"""
    if len(before) < min_records or len(after) < min_records:
        return None
    before_rate = sum(_is_missing(value) for value in before) / len(before)
    after_rate = sum(_is_missing(value) for value in after) / len(after)
    delta = after_rate - before_rate
    if abs(delta) < DRIFT_NULL_RATE_DELTA:
        return None
    return DriftFinding(
        field, "null_rate",
        {"null_rate": round(before_rate, 4), "records": len(before)},
        {"null_rate": round(after_rate, 4), "records": len(after)},
        f"空值率 {before_rate:.0%} -> {after_rate:.0%}（变化 {delta:+.0%}）",
    )


def check_magnitude(
    before: list[Any], after: list[Any], *, field: str, min_records: int = DRIFT_MIN_RECORDS,
) -> DriftFinding | None:
    """(a) 数值量级漂移：中位数变化超过一个数量级。

    ★ 这条**最容易被误报**，所以护栏最厚：

    * 两批各自 ≥ :data:`DRIFT_MIN_RECORDS` 条**数值**（不是记录数）；
    * 数值占该批非空记录的比例 ≥ :data:`DRIFT_MAGNITUDE_MIN_NUMERIC_RATIO`；
    * 两个中位数都非零（零没有量级，比值无意义）；
    * 只在倍数 ≥ :data:`DRIFT_MAGNITUDE_RATIO` 时报 —— 单价翻倍、汇率波动
      这类真实业务变化不会触发。

    判据是**中位数**而不是均值：均值会被一条异常大值拖走，而异常值正是
    采集脏数据最常见的形态，用它判「单位变了」会把脏数据报成漂移。
    """
    before_numbers = [number for value in before if (number := _numeric(value)) is not None]
    after_numbers = [number for value in after if (number := _numeric(value)) is not None]
    if len(before_numbers) < min_records or len(after_numbers) < min_records:
        return None
    before_present = sum(not _is_missing(value) for value in before) or 1
    after_present = sum(not _is_missing(value) for value in after) or 1
    if len(before_numbers) / before_present < DRIFT_MAGNITUDE_MIN_NUMERIC_RATIO:
        return None
    if len(after_numbers) / after_present < DRIFT_MAGNITUDE_MIN_NUMERIC_RATIO:
        return None
    before_median = statistics.median(before_numbers)
    after_median = statistics.median(after_numbers)
    if before_median == 0 or after_median == 0:
        return None
    ratio = max(abs(before_median), abs(after_median)) / min(abs(before_median), abs(after_median))
    if ratio < DRIFT_MAGNITUDE_RATIO:
        return None
    return DriftFinding(
        field, "magnitude",
        {"median": before_median, "numeric_records": len(before_numbers)},
        {"median": after_median, "numeric_records": len(after_numbers)},
        f"中位数 {before_median:g} -> {after_median:g}（{ratio:.1f} 倍）",
    )


#: 漂移判据的**唯一**注册表。
#:
#: 键与 ``quality.schema_registry.DRIFT_KINDS`` 一一对应；
#: 门禁 ``check_schema_drift_coverage`` 会**逐条真调**这里的每个判据，
#: 证明它不是空壳（装了缺口仍绿的那种守卫）。
DRIFT_CHECKS = {
    "enum_set": check_enum_set,
    "null_rate": check_null_rate,
    "magnitude": check_magnitude,
}


def detect_semantic_drift(
    before: dict[str, list[Any]],
    after: dict[str, list[Any]],
    *,
    kinds: tuple[str, ...] = tuple(DRIFT_CHECKS),
    min_records: int = DRIFT_MIN_RECORDS,
) -> tuple[DriftFinding, ...]:
    """对两批记录逐字段跑选中的漂移判据。

    Args:
        before: ``{字段名: [值, ...]}``（上一批）。
        after: 同形状（当前批）。
        kinds: 要跑的判据名；未知的名字**不静默跳过**而是抛错 ——
            契约声明了判据而实现里没有，是必须暴露的漂移。
        min_records: 每批的最小样本量。

    Returns:
        按 ``(字段, 判据)`` 排序的告警元组；没有漂移时为空元组。
    """
    unknown = [kind for kind in kinds if kind not in DRIFT_CHECKS]
    if unknown:
        raise ValueError(f"未注册的漂移判据: {', '.join(sorted(unknown))}")
    findings: list[DriftFinding] = []
    for field in sorted(set(before) & set(after)):
        before_values, after_values = before[field], after[field]
        for kind in kinds:
            finding = DRIFT_CHECKS[kind](before_values, after_values, field=field, min_records=min_records)
            if finding is not None:
                findings.append(finding)
    return tuple(findings)
