"""Portable definitions for named delivery field projections and quality filters."""
from __future__ import annotations

import json
import os
import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from .result_facets import STATUSES

_VERSION = 1
_MAX_VIEW_BYTES = 256 * 1024
_NAME = re.compile(r"[\w-](?:[\w -]{0,46}[\w-])?")
_FILELIKE_FIELD = re.compile(r"[/\\\x00-\x1f\x7f]|^[a-zA-Z]:")


def load_unique_json(raw: str | bytes) -> Any:
    """Decode JSON without silently collapsing repeated keys, including nested ones."""
    def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"JSON 包含重复字段：{key!r}")
            result[key] = value
        return result

    return json.loads(raw, object_pairs_hook=unique_object)


def field_names(fields: Iterable[str]) -> list[str]:
    """The legacy delivery field contract also used by new named views."""
    if isinstance(fields, (str, bytes)):
        raise ValueError("必须指定 1–256 个不重复的字段名")
    names = list(fields)
    if not 1 <= len(names) <= 256 or any(
        not isinstance(name, str) or not name.strip() or len(name) > 200 for name in names
    ) or len(names) != len(set(names)):
        raise ValueError("必须指定 1–256 个不重复的字段名")
    return names


def _view_name(value: object) -> str:
    if not isinstance(value, str) or _NAME.fullmatch(value) is None:
        raise ValueError("交付视图名称须为 1–48 个字母、数字、空格、下划线或连字符，首尾不能有空格")
    return value


@dataclass(frozen=True, slots=True)
class DeliveryView:
    name: str
    fields: tuple[str, ...]
    quality: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _view_name(self.name)
        fields = field_names(self.fields)
        if any(field in {".", ".."} or _FILELIKE_FIELD.search(field) for field in fields):
            raise ValueError("交付视图的字段名不得使用本地路径")
        if isinstance(self.quality, str) or any(status not in STATUSES for status in self.quality):
            raise ValueError(f"未知质量状态，可选：{', '.join(STATUSES)}")
        if len(self.quality) != len(set(self.quality)):
            raise ValueError("质量状态不能重复")
        object.__setattr__(self, "fields", tuple(fields))
        object.__setattr__(self, "quality", tuple(self.quality))

    def to_dict(self) -> dict[str, Any]:
        return {"version": _VERSION, "name": self.name, "fields": list(self.fields), "quality": list(self.quality)}


def parse_view(definition: object, *, field_ids: Collection[str] | None = None) -> DeliveryView:
    """Validate a v1 JSON object, optionally against the task's field catalog."""
    if not isinstance(definition, dict) or set(definition) - {"version", "name", "fields", "quality"}:
        raise ValueError("交付视图必须是只含 version、name、fields、quality 的 JSON 对象")
    version = definition.get("version")
    if type(version) is not int or version != _VERSION:
        raise ValueError("不支持的交付视图版本")
    fields, quality = definition.get("fields"), definition.get("quality", [])
    if not isinstance(fields, list) or not isinstance(quality, list):
        raise ValueError("交付字段和质量状态须为 JSON 数组")
    view = DeliveryView(_view_name(definition.get("name")), tuple(fields), tuple(quality))
    if field_ids is not None and any(field not in field_ids for field in view.fields):
        raise ValueError("交付视图包含字段目录中不存在的字段")
    return view


def _view_path(directory: Path, name: str) -> Path:
    # The prefix avoids Windows reserved device names; matching is case-insensitive
    # on all platforms. The embedded name keeps the user's preferred spelling.
    return directory / f"view-{_view_name(name).casefold()}.json"


def save_view(
    directory: Path, definition: object, *, field_ids: Collection[str] | None = None,
) -> DeliveryView:
    """Validate and atomically replace this name, persisting only portable choices."""
    view = parse_view(definition, field_ids=field_ids)
    destination = _view_path(directory, view.name)
    payload = (json.dumps(view.to_dict(), ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if len(payload) > _MAX_VIEW_BYTES:
        raise ValueError("交付视图超过大小限制")
    directory.mkdir(parents=True, exist_ok=True)
    handle = NamedTemporaryFile(dir=directory, prefix=".view-", delete=False)
    temporary = Path(handle.name)
    try:
        with handle:
            handle.write(payload)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return view


def load_view(directory: Path, name: str, *, field_ids: Collection[str] | None = None) -> DeliveryView:
    """Load a named definition; never let its contents dictate any local paths."""
    path = _view_path(directory, name)
    if path.is_symlink():
        raise ValueError("不能从符号链接读取交付视图")
    with path.open("rb") as handle:
        payload = handle.read(_MAX_VIEW_BYTES + 1)
    if len(payload) > _MAX_VIEW_BYTES:
        raise ValueError("交付视图超过大小限制")
    view = parse_view(load_unique_json(payload.decode("utf-8")), field_ids=field_ids)
    if view.name.casefold() != name.casefold():
        raise ValueError("已保存的交付视图与所选名称不符")
    return view


def project_fields(row: Mapping[str, Any], fields: Iterable[str]) -> dict[str, Any]:
    """Keep only selected keys, distinguishing an absent key from a present null."""
    return {field: row[field] for field in fields if field in row}
