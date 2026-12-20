"""Dual-version XML training fixture and effective-state projection for K18."""
from __future__ import annotations

import hashlib
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from .edit_intents import EditIntentLedger, EffectiveView, StaleReviewError

_MAX_BYTES = 4 * 1024 * 1024
_MAX_ROWS = 5000


@dataclass(frozen=True)
class XmlRecord:
    record_id: str
    values: dict[str, str]


@dataclass(frozen=True)
class XmlVersion:
    project: str
    version: str
    records: tuple[XmlRecord, ...]
    digest: str
    raw: bytes = b""
    path: Path | None = None

    @property
    def by_id(self) -> dict[str, XmlRecord]:
        return {item.record_id: item for item in self.records}


@dataclass(frozen=True)
class XmlCellView:
    record_id: str
    field: str
    value: str
    state: str
    changed: bool
    withdrawn: bool


def read_xml_version(path: Path, *, required_fields: tuple[str, ...] = ("deadline",)) -> XmlVersion:
    data = path.read_bytes()
    if len(data) > _MAX_BYTES:
        raise ValueError("XML version exceeds review size limit")
    try:
        root = ElementTree.fromstring(data)
    except ElementTree.ParseError as exc:
        raise ValueError(f"invalid XML version: {exc}") from exc
    project = (root.get("project") or "").strip()
    if not project:
        raise ValueError("XML root needs a project attribute")
    version = (root.get("version") or "").strip() or hashlib.sha256(data).hexdigest()[:16]
    records: list[XmlRecord] = []
    seen: set[str] = set()
    for item in list(root):
        record_id = (item.get("id") or "").strip()
        if not record_id or record_id in seen:
            raise ValueError("XML records need unique non-empty id attributes")
        seen.add(record_id)
        values: dict[str, str] = {}
        for child in list(item):
            name = child.tag.split("}")[-1]
            if name in values:
                raise ValueError(f"duplicate XML field {name} on {record_id}")
            values[name] = (child.text or "").strip()
        for required in required_fields:
            values.setdefault(required, "")
        records.append(XmlRecord(record_id, values))
        if len(records) > _MAX_ROWS:
            raise ValueError("too many XML review records")
    if not records:
        raise ValueError("XML version has no records")
    return XmlVersion(project, version, tuple(records), hashlib.sha256(data).hexdigest(), data, path.resolve())


def compare_versions(old: XmlVersion, new: XmlVersion) -> dict[str, Any]:
    if old.project != new.project:
        raise ValueError("two XML versions belong to different projects")
    before, after = old.by_id, new.by_id
    changed: list[dict[str, str]] = []
    withdrawn: list[str] = []
    added: list[str] = []
    for record_id in sorted(set(before) | set(after)):
        if record_id not in after:
            withdrawn.append(record_id)
            continue
        if record_id not in before:
            added.append(record_id)
        old_record = before.get(record_id)
        new_record = after[record_id]
        fields = set(old_record.values if old_record is not None else {}) | set(new_record.values)
        for field in sorted(fields):
            old_value = old_record.values.get(field, "") if old_record is not None else ""
            new_value = new_record.values.get(field, "")
            if old_value != new_value:
                changed.append({"record_id": record_id, "field": field, "old": old_value, "new": new_value})
    return {"project": old.project, "old_version": old.version, "new_version": new.version,
            "changed": tuple(changed), "withdrawn": tuple(withdrawn), "added": tuple(added)}


class XmlReviewWorkbench:
    """Persist review intent over XML versions; never mutates either XML file."""

    def __init__(self, ledger: EditIntentLedger, old: XmlVersion, new: XmlVersion,
                 *, activate: bool = True):
        self.ledger = ledger
        self.old = old
        self.new = new
        self.diff = compare_versions(old, new)
        self.project = "xml:" + old.project
        current = ledger.current_version(self.project)
        old_key, new_key = self._version_key(old), self._version_key(new)
        if not activate:
            if current is not None and current != new_key:
                raise StaleReviewError("XML 版本或内容已变化，旧建议不能读取或导出")
        elif current is None:
            self._activate(current=False)
            self._activate(current=True)
        elif current == old_key:
            self._activate(current=True)
        elif current != new_key:
            raise StaleReviewError("XML 版本或内容已变化，旧建议不能提交")

    @staticmethod
    def _version_key(doc: XmlVersion) -> str:
        return f"{doc.version}:{doc.digest[:16]}"

    def _activate(self, *, current: bool) -> None:
        doc = self.new if current else self.old
        snapshot = {"project": doc.project, "version": doc.version,
                    "records": {item.record_id: item.values for item in doc.records}}
        self.ledger.activate(self.project, self._version_key(doc), snapshot=snapshot, actor="xml-review")

    def switch_to_old(self) -> None:
        self._activate(current=False)

    def switch_to_new(self) -> None:
        self._activate(current=True)

    def view(self) -> EffectiveView:
        base = {item.record_id: item.values for item in self.new.records}
        return self.ledger.view(self.project, base, {item.record_id: item.record_id for item in self.new.records})

    def propose(self, *, op_id: str, kind: str, record_id: str, field: str, value: str,
                actor: str = "reviewer", reason: str = "", where: dict[str, Any] | None = None,
                targets: tuple[str, ...] = ()) -> dict[str, Any]:
        rule = None
        if kind in {"rule", "candidate"}:
            rule = {"scope": record_id, "where": dict(where or {})}
        if kind == "batch" and not targets:
            raise ValueError("frozen batch targets are required")
        return self.ledger.propose(op_id=op_id, kind=kind, project=self.project,
                                   base_version=self._version_key(self.new), actor=actor, reason=reason,
                                   field=field, targets=(record_id,) if kind == "cell" else tuple(targets),
                                   value=value, rule=rule)

    def revoke(self, *, event_id: str, target_op: str, actor: str = "reviewer", reason: str = "") -> dict[str, Any]:
        return self.ledger.revoke(event_id=event_id, project=self.project, target_op=target_op,
                                  actor=actor, reason=reason)

    def write_effective_xml(self, target: Path) -> dict[str, Any]:
        """Write the effective post-review XML to a new regular path; originals stay frozen."""
        target = Path(target).resolve()
        if self.new.path is not None and target == self.new.path.resolve():
            raise ValueError("effective XML must not overwrite the new frozen version")
        if self.old.path is not None and target == self.old.path.resolve():
            raise ValueError("effective XML must not overwrite the old frozen version")
        if not self.new.raw:
            raise ValueError("new XML version has no raw bytes")
        root = ElementTree.fromstring(self.new.raw)
        view = self.view()
        manual = rule = 0
        for item in list(root):
            record_id = (item.get("id") or "").strip()
            effective = view.records.get(record_id)
            if effective is None:
                continue
            manual += len(effective.manual_fields)
            rule += len(effective.rule_fields)
            changed = set(effective.manual_fields) | set(effective.rule_fields)
            present: set[str] = set()
            for child in list(item):
                name = child.tag.split("}")[-1]
                present.add(name)
                if name in effective.values:
                    value = effective.values[name]
                    child.text = "" if value is None else str(value)
            # A supplement (previously missing field) or a rule can legitimately
            # materialize a field absent from the new XML version.
            for name in sorted(changed - present):
                if name not in effective.values:
                    continue
                child = ElementTree.SubElement(item, name)
                value = effective.values[name]
                child.text = "" if value is None else str(value)
        output = ElementTree.tostring(root, encoding="utf-8", xml_declaration=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        handle = tempfile.NamedTemporaryFile(dir=target.parent, delete=False, suffix=".xml.tmp")
        temp = handle.name
        try:
            with handle:
                handle.write(output)
            os.replace(temp, target)
        except BaseException:
            try:
                os.unlink(temp)
            except FileNotFoundError:
                pass
            raise
        return {"target": str(target), "digest": hashlib.sha256(output).hexdigest(),
                "rows": len(self.new.records), "manual_fields": manual, "rule_fields": rule}

    def cells(self) -> tuple[XmlCellView, ...]:
        view = self.view()
        old_rows, new_rows = self.old.by_id, self.new.by_id
        changes = {(item["record_id"], item["field"]) for item in self.diff["changed"]}
        output: list[XmlCellView] = []
        for record_id in sorted(set(old_rows) | set(new_rows)):
            old_record = old_rows.get(record_id)
            new_record = new_rows.get(record_id)
            fields = sorted(set(old_record.values if old_record is not None else {})
                            | set(new_record.values if new_record is not None else {}))
            for field in fields:
                effective = view.records.get(record_id)
                withdrawn = record_id not in new_rows
                if effective is not None:
                    value = effective.values.get(field, "")
                    if field in effective.manual_fields:
                        state = "人工"
                    elif field in effective.rule_fields:
                        state = "规则"
                    elif withdrawn:
                        state = "撤回"
                    elif not value:
                        state = "补采"
                    elif (record_id, field) in changes:
                        state = "待核"
                    else:
                        state = "稳定"
                else:
                    value = old_rows[record_id].values.get(field, "")
                    state = "撤回"
                output.append(XmlCellView(record_id, field, value, state,
                                          (record_id, field) in changes, withdrawn))
        return tuple(output)
