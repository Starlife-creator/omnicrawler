"""Qt row identity for markets that can show the same ID from multiple creators."""
from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QListWidget, QListWidgetItem

_ID_ROLE = Qt.ItemDataRole.UserRole
_CREATOR_ROLE = Qt.ItemDataRole.UserRole + 1
_RowKey = tuple[str, str | None]


def catalog_row(text: str, entry: dict[str, Any]) -> QListWidgetItem:
    package_id = str(entry.get("id") or "")
    fingerprint = str(entry.get("creator_fingerprint") or "")
    item = QListWidgetItem(text)
    item.setToolTip(package_id)
    item.setData(_ID_ROLE, package_id)
    # Empty string is a legacy catalog entry; None means a local-only row.
    item.setData(_CREATOR_ROLE, fingerprint)
    if entry.get("_conflict"):
        # Titles and publisher names need not be unique. Keep the full fingerprint
        # available to keyboard/screen-reader users and the compact hint visible.
        publisher = str(entry.get("publisher") or "")
        hint = " · ".join(part for part in (publisher, fingerprint[:12]) if part)
        if hint:
            item.setText(f"{text}  ·  {hint}")
        item.setData(Qt.ItemDataRole.AccessibleDescriptionRole, " · ".join(filter(None, (publisher, fingerprint))))
        if fingerprint:
            item.setToolTip(f"{package_id}\n{fingerprint}")
    return item


def row_key(item: QListWidgetItem | None) -> _RowKey | None:
    if item is None:
        return None
    return str(item.data(_ID_ROLE) or ""), item.data(_CREATOR_ROLE)


def restore_row(widget: QListWidget, key: _RowKey | None) -> int | None:
    if key is None:
        return None
    same_id = []
    for row in range(widget.count()):
        candidate = row_key(widget.item(row))
        if candidate == key:
            return row
        if candidate is not None and candidate[0] == key[0]:
            same_id.append(row)
    # A formerly offline-only selection has no creator yet: restore by ID only
    # if there is exactly one catalog choice.
    return same_id[0] if key[1] is None and len(same_id) == 1 else None


def entry_for_row(
    entries: Sequence[dict[str, Any]], current: QListWidgetItem | None, package_id: str,
) -> dict[str, Any] | None:
    key = row_key(current)
    matches = (entry for entry in entries if entry.get("id") == package_id)
    if key is not None and key[0] == package_id:
        matches = (entry for entry in matches if str(entry.get("creator_fingerprint") or "") == key[1])
    # An ID-only caller must never silently choose between conflicting authors.
    only = next(matches, None)
    return only if next(matches, None) is None else None
