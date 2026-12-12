"""Read-only projection of an explicitly linked history of observed field patches."""
from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from ..quality.semantic_changes import values_equal

_SHA256 = re.compile(r"[0-9a-f]{64}")
Scalar = str | int | float | bool | None
Identity = tuple[str, ...]


@dataclass(frozen=True)
class _Revision:
    revision: str
    parent: str | None
    source: str
    digest: str
    writes: dict[Identity, dict[str, tuple[Scalar, str]]]


def _text(value: Any, label: str, limit: int = 256) -> str:
    if not isinstance(value, str) or not value or value.strip() != value or len(value) > limit:
        raise ValueError(f"{label} 必须是非空、去除首尾空格的文本（最多 {limit} 字符）")
    return value


def _identity(value: Any) -> Identity:
    if not isinstance(value, list) or not 1 <= len(value) <= 8:
        raise ValueError("业务键须包含 1–8 个有序文本部分")
    return tuple(_text(part, "业务键") for part in value)


def _scalar(value: Any) -> Scalar:
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    if isinstance(value, str) and len(value) <= 4_096:
        return value
    raise ValueError("修订字段须是有限 JSON 标量；缺席字段请直接省略")


def _parse_revision(item: Any) -> _Revision:
    if not isinstance(item, dict) or set(item) != {"revision", "parent", "evidence", "writes"}:
        raise ValueError("修订项必须含 revision、parent、evidence、writes")
    revision = _text(item["revision"], "修订 ID")
    parent = None if item["parent"] is None else _text(item["parent"], "前驱 ID")
    if revision == parent:
        raise ValueError("修订 ID 不能引用自身为前驱")
    evidence = item["evidence"]
    if not isinstance(evidence, dict) or set(evidence) != {"source", "sha256"}:
        raise ValueError("修订凭据须含来源和 SHA-256")
    source = _text(evidence["source"], "凭据来源", 2_048)
    digest = _text(evidence["sha256"], "凭据 SHA-256", 64)
    if not _SHA256.fullmatch(digest):
        raise ValueError("凭据 SHA-256 须为 64 位小写十六进制")
    raw = item["writes"]
    if not isinstance(raw, list) or len(raw) > 2_000:
        raise ValueError("writes 须是最多 2000 项的列表")
    writes = {}
    for row in raw:
        if not isinstance(row, dict) or set(row) != {"key", "values", "locators"}:
            raise ValueError("字段补丁须含 key、values、locators")
        key, values, locators = _identity(row["key"]), row["values"], row["locators"]
        if key in writes:
            raise ValueError("同一修订不能重复提供同一业务键")
        if (not isinstance(values, dict) or not isinstance(locators, dict) or not 1 <= len(values) <= 64
                or set(values) != set(locators)):
            raise ValueError("字段与证据定位符须一一对应")
        writes[key] = {
            _text(name, "字段名"): (_scalar(value), _text(locators[name], "证据定位符", 2_048))
            for name, value in values.items()
        }
    return _Revision(revision, parent, source, digest, writes)


def _same_revision(left: _Revision, right: _Revision) -> bool:
    if ((left.parent, left.source, left.digest) != (right.parent, right.source, right.digest)
            or left.writes.keys() != right.writes.keys()):
        return False
    for key, fields in left.writes.items():
        other = right.writes[key]
        if fields.keys() != other.keys():
            return False
        if any(where != other[name][1] or type(value) is not type(other[name][0]) or value != other[name][0]
               for name, (value, where) in fields.items()):
            return False
    return True


def _selection(raw: Any) -> tuple[set[Identity] | None, set[str] | None]:
    if not isinstance(raw, dict) or set(raw) - {"keys", "fields"}:
        raise ValueError("selection 仅支持 keys 和 fields")
    for name, limit in (("keys", 2_000), ("fields", 64)):
        if name in raw and (not isinstance(raw[name], list) or len(raw[name]) > limit):
            raise ValueError(f"selection.{name} 须为受限列表")
    keys = {_identity(item) for item in raw["keys"]} if "keys" in raw else None
    fields = {_text(item, "所选字段") for item in raw["fields"]} if "fields" in raw else None
    return keys, fields


def _cyclic_revisions(revisions: dict[str, _Revision], conflicts: set[str]) -> set[str]:
    cyclic: set[str] = set()
    done = set(conflicts)
    for name in revisions:
        trail: dict[str, int] = {}
        node: str | None = name
        while node is not None and node in revisions and node not in done:
            if node in trail:
                start = trail[node]
                cyclic.update(item for item, index in trail.items() if index >= start)
                break
            trail[node] = len(trail)
            node = revisions[node].parent
        done.update(trail)
    return cyclic


def preview_revisions(bundle: Any) -> dict[str, Any]:
    """Project the uncontested prefix. No date inference, external writes or source approval."""
    if (not isinstance(bundle, dict) or set(bundle) - {"schema_version", "base_revision", "revisions", "selection"}
            or type(bundle.get("schema_version")) is not int or bundle["schema_version"] != 1):
        raise ValueError("未知修订包结构或格式版本")
    base_id = _text(bundle.get("base_revision"), "明确选定的基线修订 ID")
    keys, fields = _selection(bundle.get("selection", {}))
    raw = bundle.get("revisions")
    if not isinstance(raw, list) or not 1 <= len(raw) <= 512:
        raise ValueError("revisions 须为 1–512 项的列表")
    revisions: dict[str, _Revision] = {}
    conflicted: set[str] = set()
    children: dict[str, set[str]] = defaultdict(set)
    for item in raw:
        rev = _parse_revision(item)
        previous = revisions.setdefault(rev.revision, rev)
        if not _same_revision(previous, rev):
            conflicted.add(rev.revision)
        if rev.parent is not None:
            children[rev.parent].add(rev.revision)
    base = revisions.get(base_id)
    entries: dict[Identity, dict[str, dict[str, Any]]] = {}
    applied: list[str] = []
    deltas: list[dict[str, Any]] = []
    total_changes = 0

    def selected(key: Identity, name: str) -> bool:
        return (keys is None or key in keys) and (fields is None or name in fields)

    stop_reason = ""
    frontier: set[str] = set()
    if base is None or base_id in conflicted or base.parent is not None:
        stop_reason = "base_unavailable"
        current = None
    else:
        current = base
    while current is not None:
        for key, patch in current.writes.items():
            for name, (value, locator) in patch.items():
                record = entries.setdefault(key, {})
                old = record.get(name)
                if old is not None and values_equal(old["value"], value):
                    continue  # Preserve the evidence that first established this value.
                new = {"value": value, "revision": current.revision, "source": current.source,
                       "sha256": current.digest, "locator": locator}
                record[name] = new
                if applied:
                    total_changes += 1
                    if selected(key, name):
                        deltas.append({"key": list(key), "field": name, "before": old, "after": new})
        applied.append(current.revision)
        frontier = children.get(current.revision, set())
        if not frontier:
            break
        if len(frontier) > 1:
            stop_reason = "competing_successors"
            break
        successor = next(iter(frontier))
        if successor in conflicted or successor in applied:
            stop_reason = "conflicting_revision"
            break
        current = revisions[successor]
    visible = [(key, {name: value for name, value in data.items() if selected(key, name)})
               for key, data in sorted(entries.items())]
    cyclic = _cyclic_revisions(revisions, conflicted)
    unresolved = []
    for name in sorted(revisions.keys() - set(applied)):
        parent = revisions[name].parent
        if name in conflicted:
            reason = "conflicting_revision"
        elif stop_reason == "competing_successors" and name in frontier:
            reason = "competing_successor"
        elif parent is not None and parent not in revisions:
            reason = "missing_predecessor"
        elif name in cyclic:
            reason = "cyclic_predecessor"
        else:
            reason = "not_on_uncontested_prefix"
        unresolved.append({"revision": name, "reason": reason})
    return {
        "mode": "revision_preview",
        "status": stop_reason if stop_reason else "incomplete" if unresolved else "ready_for_review",
        "base_revision": base_id,
        "head_revision": applied[-1] if applied else None,
        "applied_to_preview": applied,
        "unresolved": unresolved,
        "changes": deltas,
        "records": [{"key": list(key), "fields": value} for key, value in visible if value],
        "change_counts": {"total_on_prefix": total_changes, "selected": len(deltas)},
        "source_bytes_verified": False,
        "published": False,
    }
