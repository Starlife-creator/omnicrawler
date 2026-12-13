"""Compare labeled snapshots through the production extractor, without network I/O."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

from ..core.config import AppConfig
from ..core.models import ExtractedRecord, FetchResult
from ..core.record_storage_identity import storage_identity
from ..extraction.extractors import HTMLProcessor
from .semantic_changes import stored_record_identity
from .shadow_repair import RepairCandidate, ShadowComparison, config_digest, shadow_config


@dataclass(frozen=True, slots=True)
class ComparisonSample:
    """A captured response and manually accepted, ordered production record data."""

    sample_id: str
    response: FetchResult
    expected: tuple[dict[str, Any], ...]


def _row_key(data: dict[str, Any]) -> str:
    # Python considers True == 1 (also inside lists and dictionaries).
    return json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _supports_rule(record: ExtractedRecord, candidate: RepairCandidate, *, multiple: bool) -> bool:
    # A default, fallback selector or missing field can reproduce the label
    # without testing this rule. A scalar must not just pick the first of many.
    trace = record.evidence.get(candidate.field)
    key = "selector" if candidate.rule_type == "css" else candidate.rule_type
    if (record.data.get(candidate.field) is None or not isinstance(trace, dict)
            or trace.get(key) != candidate.new_rule or trace.get("confidence") != 1.0):
        return False
    matches = trace.get("matches")
    return type(matches) is int and matches > 0 and (multiple or matches == 1)


def _ambiguous_rows(
    config: AppConfig, sample: ComparisonSample, records: Sequence[ExtractedRecord],
    actual: list[str], expected: list[str],
) -> set[int]:
    # A table can intentionally repeat identical values at distinct ordered
    # positions. Don't infer a business key from their data or from a title.
    blocked: set[int] = set()
    if actual != expected:
        observed, labeled = Counter(actual), Counter(expected)
        blocked.update(i for i, row in enumerate(actual) if observed[row] != labeled[row])

    identity = tuple(config.section("updates").get("identity_fields", ()))
    dedup = tuple(config.section("extract").get("deduplicate_by", ()))
    if not identity and not dedup:
        return blocked
    seen: dict[str, int] = {}
    for i, record in enumerate(records):
        # Check collisions in a single labeled snapshot only. A different
        # snapshot can legitimately show a later version of the same entity.
        keys: list[str] = []
        if identity:
            try:
                keys.append(stored_record_identity(record.data, identity_fields=identity))
            except ValueError:
                blocked.add(i)
        if dedup:
            key, stable = storage_identity("repair", sample.response.request, record, i + 1, dedup)
            if stable:
                keys.append(key)
        for key in keys:
            first = seen.setdefault(key, i)
            if first != i:
                blocked.update((first, i))
    return blocked


def compare_snapshots(
    config: AppConfig,
    candidate: RepairCandidate,
    current: Sequence[ComparisonSample],
    historical: Sequence[ComparisonSample],
) -> ShadowComparison:
    """Require improvement on current data and exact preservation of accepted history.

    Missing evidence, duplicate sample IDs and mismatched baseline rules fail closed.
    Generated selectors additionally need direct, unambiguous support per current row.
    Full record comparisons preserve item scope, attributes, regex and list semantics.
    Expected records must include all extracted fields, not only the repaired field.
    """
    unknown = ShadowComparison(0, 0, 0.0, 0.0, 0, False)
    samples = [*current, *historical]
    ids = [sample.sample_id for sample in samples]
    if not current or not historical or any(not value for value in ids) or len(set(ids)) != len(ids):
        return unknown
    if any(not sample.expected or not 200 <= sample.response.status < 300 for sample in samples):
        return unknown
    fields = config.section("extract").get("fields", {})
    field = fields.get(candidate.field, {}) if isinstance(fields, dict) else {}
    key = "selector" if candidate.rule_type == "css" else candidate.rule_type
    if not isinstance(field, dict) or field.get(key) != candidate.old_rule:
        return unknown
    old_processor = HTMLProcessor(config)
    shadow = shadow_config(config.raw, candidate)
    new_processor = HTMLProcessor(replace(config, raw=shadow))
    old_count = new_count = old_correct = new_correct = false_matches = expected_count = 0
    missing = unsupported = 0
    supporting: list[str] = []
    compatible = True
    for index, sample in enumerate(samples):
        old = [_row_key(record.data) for record in old_processor.process(sample.response).records]
        records = new_processor.process(sample.response).records
        new = [_row_key(record.data) for record in records]
        expected = [_row_key(row) for row in sample.expected]
        if index >= len(current):
            compatible = compatible and old == expected and new == expected
            continue
        old_count += len(old)
        new_count += len(new)
        expected_count += len(expected)
        old_correct += sum(value == expected[i] for i, value in enumerate(old) if i < len(expected))
        missing += max(0, len(expected) - len(new))
        generated = candidate.origin == "llm"
        ambiguous = _ambiguous_rows(config, sample, records, new, expected) if generated else set()
        for i, value in enumerate(new):
            if i >= len(expected) or value != expected[i]:
                false_matches += 1
                continue
            new_correct += 1
            if not generated:
                continue
            if i in ambiguous or not _supports_rule(records[i], candidate, multiple=field.get("all") is True):
                unsupported += 1
            else:
                supporting.append(f"{sample.sample_id}:{i}")
    return ShadowComparison(
        old_count, new_count, old_correct / expected_count,
        new_correct / expected_count, false_matches, compatible,
        config_digest(config.raw), config_digest(shadow),
        hashlib.sha256(json.dumps([
            {"id": sample.sample_id, "body": sample.response.content_hash,
             "url": sample.response.final_url, "expected": sample.expected,
             "historical": index >= len(current)}
            for index, sample in enumerate(samples)
        ], ensure_ascii=False, sort_keys=True).encode()).hexdigest(),
        missing_records=missing, unsupported_records=unsupported, supporting_samples=tuple(supporting),
    )
