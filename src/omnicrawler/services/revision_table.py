"""Strict opt-in local integer CSV intake for the existing revision workflow."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

from .delivery_views import load_unique_json
from .document_facade import preview_revisions
from .revision_export import export_revision_bytes
from .revision_materials import read_local_input

_MAX_CSV = 256 * 1024
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_SHA = re.compile(r"[a-f0-9]{64}")
_INTEGER = re.compile(r"(?:0|-?[1-9][0-9]{0,14})")


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _token(value, what):
    if not isinstance(value, str) or not _TOKEN.fullmatch(value):
        raise ValueError(f"无效的修订表格{what}")
    return value


def _object(value, keys, what):
    if not isinstance(value, dict) or value.keys() != set(keys.split()):
        raise ValueError(f"无效的修订表格{what}")
    return value


def _digest(value):
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        raise ValueError("需要 64 位小写 SHA-256")
    return value


def _read(root, name, expected, key_column, value_column):
    # Simple basenames only. Never open archives or resolve user-directed subdirectories.
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}\.csv", name):
        raise ValueError("仅接受声明目录下的普通 CSV 文件名")
    path = root / name
    try:
        raw = read_local_input(path, _MAX_CSV)
    except OSError:
        raise ValueError("无法读取声明的本机 CSV") from None
    if _sha(raw) != expected:
        raise ValueError("修订表格原件摘要不一致")
    try:
        reader = csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
        if next(reader, None) != [key_column, value_column] or reader.line_num != 1:
            raise ValueError("表头必须与声明的两列及顺序完全一致")
        cells = {}
        for line, row in enumerate(reader, 2):
            if line != reader.line_num or len(row) != 2 or line > 2001:
                raise ValueError("修订表格行格式或数量不符")
            key = _token(row[0], "主键")
            if key in cells or not _INTEGER.fullmatch(row[1]):
                raise ValueError("修订表格主键重复或值不是受限整数")
            cells[key] = (int(row[1]), line)
    except (csv.Error, UnicodeError):
        raise ValueError("修订表格必须是格式正确的 UTF-8 CSV") from None
    if not cells:
        raise ValueError("修订表格不能没有数据")
    return cells


def _prepare(recipe: Path):
    try:
        raw = read_local_input(recipe, 32 * 1024)
    except OSError:
        raise ValueError("无法读取修订表格声明") from None
    cfg = _object(load_unique_json(raw), "schema_version source series unit key_column value_field versions", "声明")
    if type(cfg["schema_version"]) is not int or cfg["schema_version"] != 1:
        raise ValueError("不支持的修订表格声明版本")
    source = cfg["source"]
    if not isinstance(source, str) or len(source) > 512 or not re.fullmatch(r"https://[A-Za-z0-9._~:/%+-]+", source):
        raise ValueError("来源必须是明确声明的 HTTPS 标识")
    try:
        parsed = urlsplit(source)
        port = parsed.port
    except ValueError:
        raise ValueError("无效的 HTTPS 来源端口") from None
    if parsed.netloc.endswith(":") or port == 0:
        raise ValueError("无效的 HTTPS 来源端口")
    if not parsed.hostname or parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment:
        raise ValueError("无效的 HTTPS 来源标识")
    series = _token(cfg["series"], "系列")
    unit = _token(cfg["unit"], "单位")
    key_column = _token(cfg["key_column"], "键列")
    field = _token(cfg["value_field"], "值字段")
    versions = cfg["versions"]
    if not isinstance(versions, list) or len(versions) != 2:
        raise ValueError("必须明确声明两个有序版本")
    files: dict[str, str] = {}
    revisions: list[dict[str, object]] = []
    keys = None
    for v in versions:
        v = _object(v, "id file sha256 value_column", "版本")
        vintage = _token(v["id"], "版本标签")
        value_column = _token(v["value_column"], "值列")
        if vintage.casefold() in {x.casefold() for x in files} or value_column == key_column:
            raise ValueError("修订版本标签或表头重复")
        name = v["file"]
        if isinstance(name, str) and name.casefold() in {x.casefold() for x in files.values()}:
            raise ValueError("两版必须各有一份明确的 CSV")
        digest = _digest(v["sha256"])
        cells = _read(recipe.parent, name, digest, key_column, value_column)
        if keys is not None and cells.keys() != keys:
            raise ValueError("两份 CSV 的业务键集合必须完全相同")
        keys = cells.keys()
        revisions.append({
            "revision": vintage, "parent": revisions[-1]["revision"] if revisions else None,
            "evidence": {"source": source, "sha256": digest},
            "writes": [{"key": [series, unit, key], "values": {field: value},
                        "locators": {field: f"{name}:row={line}:col=2:{value_column}"}}
                       for key, (value, line) in cells.items()],
        })
        files[vintage] = name
    bundle = {"schema_version": 1, "base_revision": revisions[0]["revision"], "revisions": revisions}
    encoded = json.dumps(bundle, separators=(",", ":"), ensure_ascii=True).encode()
    if len(encoded) > 2 * 1024 * 1024:
        raise ValueError("修订表格生成输入过大")
    confirmation = _sha(b"revision-table-v1\0" + bytes.fromhex(_sha(raw)) + bytes.fromhex(_sha(encoded)))
    return bundle, encoded, files, confirmation, _sha(raw)


def review_revision_table(recipe: Path, *, confirm=None, with_baseline=False, output=None):
    """Re-read the same declaration and source digest when explicitly exporting."""
    bundle, encoded, files, token, recipe_sha = _prepare(recipe)
    scope = {"mode": "revision_table", "csv_max_bytes_per_file": _MAX_CSV,
             "filesystem_snapshot": False, "source_identity_authenticated": False,
             "recipe_sha256": recipe_sha, "confirm_sha256": token, "input_sha256": _sha(encoded)}
    if confirm is None:
        if with_baseline or output is not None:
            raise ValueError("导出需要确认摘要")
        return {**preview_revisions(bundle), **scope,
                "source_bytes_verified": True, "published": False}
    if confirm != token or output is None or not with_baseline:
        raise ValueError("需核对当前声明和原件，并显式指定完整基线和新输出")
    result = export_revision_bytes(encoded, files, recipe.parent.resolve(), _sha(encoded), output,
                                   material_file_limit=_MAX_CSV, material_total_limit=2 * _MAX_CSV)
    return {**result, **scope, "output": output.name}
