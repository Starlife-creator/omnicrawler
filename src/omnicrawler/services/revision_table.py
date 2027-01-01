"""Strict opt-in local integer CSV intake for the existing revision workflow."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import sqlite3
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any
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



_LIVE_MAX_INITIAL_ROWS = 200_000
_LIVE_MAX_BATCH = 200_000
_LIVE_MAX_PAGE_SIZE = 500
_LIVE_MAX_FREEZE = 1_000
_LIVE_MAX_FIELDS = 32
_LIVE_MAX_FIELD_TEXT = 512
_LIVE_SELECTION = re.compile(r"[a-f0-9]{64}")


def _live_field(name: Any) -> str:
    if not isinstance(name, str) or not _TOKEN.fullmatch(name):
        raise ValueError("无效的实时表字段名")
    return name


def _live_entity(value: Any) -> str:
    if not isinstance(value, str) or not _TOKEN.fullmatch(value):
        raise ValueError("无效的实时表实体标识")
    return value


def _live_value(value: Any) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        if not -(2**53) <= value <= 2**53:
            raise ValueError("实时表整数值超出安全范围")
        return value
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError("实时表浮点值必须是有限数")
        return value
    if isinstance(value, str):
        if len(value) > _LIVE_MAX_FIELD_TEXT:
            raise ValueError("实时表字段文本过长")
        return value
    raise ValueError("实时表字段只接受有限的标量值")


def _live_fields(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping) or not value or len(value) > _LIVE_MAX_FIELDS:
        raise ValueError("实时表字段必须是非空的对象")
    fields: dict[str, Any] = {}
    for name, item in value.items():
        field = _live_field(name)
        if field in fields:
            raise ValueError("实时表字段名重复")
        fields[field] = _live_value(item)
    return fields


def _live_json(fields: dict[str, Any]) -> str:
    return json.dumps(fields, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _live_filter(value: Any) -> Any:
    if isinstance(value, (Mapping, list, tuple, set)):
        raise ValueError("实时表筛选值必须是标量")
    return _live_value(value)


class LiveTable:
    """Append-only local table with global watermarks and immutable selections.

    Every write batch is atomic. A lower watermark is a late batch and changes
    nothing. A lower entity version is stale and is reported, never overwrites
    the current value. Query pages never load the whole table into Python.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        if self.path.exists() and (self.path.is_symlink() or not self.path.is_file()):
            raise ValueError("实时表路径必须是普通文件")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = self._connect()
        try:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS live_meta (
                    key TEXT PRIMARY KEY, value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS live_events (
                    entity TEXT NOT NULL, version INTEGER NOT NULL,
                    watermark INTEGER NOT NULL, fields TEXT NOT NULL,
                    PRIMARY KEY (entity, version)
                );
                CREATE INDEX IF NOT EXISTS live_events_watermark
                    ON live_events(watermark);
                CREATE TABLE IF NOT EXISTS live_selections (
                    token TEXT PRIMARY KEY, payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS live_previews (
                    token TEXT PRIMARY KEY, payload TEXT NOT NULL
                );
                """
            )
        finally:
            connection.close()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=30.0)

    @staticmethod
    def _current(connection: sqlite3.Connection) -> int:
        row = connection.execute("SELECT value FROM live_meta WHERE key='watermark'").fetchone()
        if row is None:
            return 0
        try:
            value = int(row[0])
        except (TypeError, ValueError):
            raise ValueError("实时表水位损坏") from None
        if value < 0:
            raise ValueError("实时表水位损坏")
        return value

    @staticmethod
    def _as_of(connection: sqlite3.Connection, as_of: int | None) -> tuple[int, int]:
        current = LiveTable._current(connection)
        if as_of is None:
            return current, current
        if type(as_of) is not int or as_of < 0:
            raise ValueError("实时表水位必须是非负整数")
        if as_of > current:
            raise ValueError("实时表查询水位超过当前水位")
        return current, as_of

    @staticmethod
    def _items(rows: Any, what: str, limit: int) -> list[Any]:
        if isinstance(rows, Mapping):
            items = list(rows.items())
        else:
            if isinstance(rows, (str, bytes)) or not isinstance(rows, Iterable):
                raise ValueError(f"{what}必须是实体列表")
            items = list(rows)
        if not items or len(items) > limit:
            raise ValueError(f"{what}数量超出范围")
        return items

    def init(self, rows: Mapping[str, Mapping[str, Any]] | Iterable[Mapping[str, Any]], *,
             watermark: int = 1, cancel: Callable[[], bool] | None = None) -> dict[str, Any]:
        items = self._items(rows, "初始行", _LIVE_MAX_INITIAL_ROWS)
        if type(watermark) is not int or watermark < 1:
            raise ValueError("初始水位必须是正整数")
        prepared: list[tuple[str, int, int, str]] = []
        seen: set[str] = set()
        if isinstance(rows, Mapping):
            def values():
                yield from items
        else:
            def values():
                for item in items:
                    if not isinstance(item, Mapping) or set(item) - {"entity", "fields"}:
                        raise ValueError("初始行须包含 entity 和 fields")
                    yield item.get("entity"), item.get("fields")
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            if self._current(connection) != 0:
                raise ValueError("实时表已有数据，不能重复初始化")
            for index, (entity, fields) in enumerate(values()):
                if cancel is not None and index % 256 == 0 and cancel():
                    raise InterruptedError("已取消实时表初始化")
                key = _live_entity(entity)
                if key in seen:
                    raise ValueError("实时表初始实体重复")
                seen.add(key)
                prepared.append((key, 1, watermark, _live_json(_live_fields(fields))))
            connection.executemany("INSERT INTO live_events(entity,version,watermark,fields) VALUES(?,?,?,?)", prepared)
            connection.execute("INSERT INTO live_meta(key,value) VALUES('watermark',?)", (str(watermark),))
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()
        return {"rows": len(prepared), "watermark": watermark, "digest": self.digest()}

    def apply(self, events: Iterable[Mapping[str, Any]], *, watermark: int | None = None,
              cancel: Callable[[], bool] | None = None) -> dict[str, Any]:
        items = self._items(events, "更新事件", _LIVE_MAX_BATCH)
        if watermark is not None and (type(watermark) is not int or watermark < 1):
            raise ValueError("更新水位必须是正整数")
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            current = self._current(connection)
            target = current + 1 if watermark is None else watermark
            if target <= current:
                return {"watermark": current, "applied": 0, "late_watermark": True,
                        "stale": len(items), "duplicates": 0, "digest": self.digest()}
            versions = {entity: int(version) for entity, version in
                        connection.execute("SELECT entity, MAX(version) FROM live_events GROUP BY entity")}
            known: dict[tuple[str, int], str] = {}
            seen: dict[tuple[str, int], str] = {}
            applied = stale = duplicates = 0
            for index, event in enumerate(items):
                if cancel is not None and index % 128 == 0 and cancel():
                    raise InterruptedError("已取消实时表更新")
                if not isinstance(event, Mapping) or set(event) - {"entity", "version", "fields"}:
                    raise ValueError("更新事件须包含 entity、version、fields")
                entity = _live_entity(event.get("entity"))
                version = event.get("version")
                if type(version) is not int or version < 1:
                    raise ValueError("实体版本必须是正整数")
                serialized = _live_json(_live_fields(event.get("fields")))
                key = (entity, version)
                if key in seen:
                    if seen[key] != serialized:
                        raise ValueError("同一实体同一版本出现冲突值")
                    duplicates += 1
                    continue
                seen[key] = serialized
                if version <= versions.get(entity, 0):
                    if key not in known:
                        row = connection.execute("SELECT fields FROM live_events WHERE entity=? AND version=?",
                                                 (entity, version)).fetchone()
                        known[key] = row[0] if row is not None else ""
                    if known[key] == serialized:
                        duplicates += 1
                    elif version == versions.get(entity, 0):
                        raise ValueError("同一实体同一版本出现冲突值")
                    else:
                        stale += 1
                    continue
                connection.execute("INSERT INTO live_events(entity,version,watermark,fields) VALUES(?,?,?,?)",
                                   (entity, version, target, serialized))
                versions[entity] = version
                applied += 1
            connection.execute("UPDATE live_meta SET value=? WHERE key='watermark'", (str(target),))
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()
        return {"watermark": target, "applied": applied, "late_watermark": False,
                "stale": stale, "duplicates": duplicates, "digest": self.digest()}

    @staticmethod
    def _where(as_of: int, filters: Mapping[str, Any] | None) -> tuple[str, list[Any]]:
        clauses = ["e.watermark <= ?", "e.version = (SELECT MAX(v.version) FROM live_events v "
                   "WHERE v.entity=e.entity AND v.watermark <= ?)"]
        params: list[Any] = [as_of, as_of]
        for name, value in (filters or {}).items():
            field = _live_field(name)
            clauses.append("json_extract(e.fields, ?) = ?")
            params.extend(["$." + field, _live_filter(value)])
        return " AND ".join(clauses), params

    def query(self, *, as_of: int | None = None, sort: str | None = None, descending: bool = False,
              filters: Mapping[str, Any] | None = None, page: int = 0, page_size: int = 100) -> dict[str, Any]:
        if type(page) is not int or page < 0:
            raise ValueError("实时表页码必须是非负整数")
        if type(page_size) is not int or not 1 <= page_size <= _LIVE_MAX_PAGE_SIZE:
            raise ValueError("实时表每页行数超出范围")
        if type(descending) is not bool:
            raise ValueError("实时表排序方向必须是布尔值")
        if filters is not None and not isinstance(filters, Mapping):
            raise ValueError("实时表筛选须为字段到值的对象")
        connection = self._connect()
        try:
            connection.execute("BEGIN")
            current, selected = self._as_of(connection, as_of)
            where, params = self._where(selected, filters)
            total = int(connection.execute(f"SELECT COUNT(*) FROM live_events e WHERE {where}", params).fetchone()[0])
            order = "e.entity" if sort is None else "json_extract(e.fields, ?)"
            order_params: list[Any] = [] if sort is None else ["$." + _live_field(sort)]
            rows = connection.execute(
                f"SELECT e.entity, e.fields FROM live_events e WHERE {where} "
                f"ORDER BY {order} {'DESC' if descending else 'ASC'}, e.entity LIMIT ? OFFSET ?",
                [*params, *order_params, page_size, page * page_size],
            ).fetchall()
            connection.rollback()
        finally:
            connection.close()
        pages = (total + page_size - 1) // page_size
        return {"watermark": current, "as_of": selected, "total": total, "page": page,
                "page_size": page_size, "pages": pages, "sort": sort, "descending": descending,
                "filters": dict(filters or {}),
                "rows": [{"entity": entity, "fields": json.loads(fields)} for entity, fields in rows],
                "applied": False}

    def freeze(self, *, as_of: int | None = None, ids: Sequence[str] | None = None,
               sort: str | None = None, descending: bool = False,
               filters: Mapping[str, Any] | None = None, page: int = 0,
               page_size: int = 500) -> dict[str, Any]:
        connection = self._connect()
        try:
            connection.execute("BEGIN")
            current, selected = self._as_of(connection, as_of)
            rows: list[dict[str, Any]]
            if ids is not None:
                if isinstance(ids, (str, bytes)) or not isinstance(ids, Sequence) or not ids or len(ids) > _LIVE_MAX_FREEZE:
                    raise ValueError("冻结选区实体数量超出范围")
                keys = [_live_entity(value) for value in ids]
                if len(set(keys)) != len(keys):
                    raise ValueError("冻结选区实体重复")
                placeholders = ",".join("?" for _ in keys)
                found = {entity: fields for entity, fields in connection.execute(
                    f"SELECT e.entity, e.fields FROM live_events e WHERE {self._where(selected, filters)[0]} "
                    f"AND e.entity IN ({placeholders})", [*self._where(selected, filters)[1], *keys])}
                rows = [{"entity": key, "fields": json.loads(found[key])} for key in keys if key in found]
            else:
                if type(page_size) is not int or not 1 <= page_size <= _LIVE_MAX_FREEZE:
                    raise ValueError("冻结选区每页行数超出范围")
                order = "e.entity" if sort is None else "json_extract(e.fields, ?)"
                order_params: list[Any] = [] if sort is None else ["$." + _live_field(sort)]
                where, params = self._where(selected, filters)
                if type(page) is not int or page < 0:
                    raise ValueError("冻结选区页码必须是非负整数")
                found_rows = connection.execute(
                    f"SELECT e.entity, e.fields FROM live_events e WHERE {where} "
                    f"ORDER BY {order} {'DESC' if descending else 'ASC'}, e.entity LIMIT ? OFFSET ?",
                    [*params, *order_params, page_size, page * page_size],
                ).fetchall()
                rows = [{"entity": entity, "fields": json.loads(fields)} for entity, fields in found_rows]
            payload = {"as_of": selected, "watermark": current, "rows": rows,
                       "ids": [row["entity"] for row in rows], "sort": sort, "descending": descending,
                       "filters": dict(filters or {}), "page": page, "page_size": page_size}
            connection.rollback()
        finally:
            connection.close()
        if not rows:
            raise ValueError("冻结选区没有成员")
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        token = _sha(raw.encode("utf-8"))
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("INSERT OR REPLACE INTO live_selections(token,payload) VALUES(?,?)", (token, raw))
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()
        return {**payload, "token": token,
                "rows": rows, "members": [row["entity"] for row in rows]}

    def resolve(self, token: str) -> dict[str, Any]:
        if not isinstance(token, str) or not _LIVE_SELECTION.fullmatch(token):
            raise ValueError("冻结选区摘要格式无效")
        connection = self._connect()
        try:
            row = connection.execute("SELECT payload FROM live_selections WHERE token=?", (token,)).fetchone()
        finally:
            connection.close()
        if row is None:
            raise ValueError("冻结选区不存在")
        return {**json.loads(row[0]), "token": token}

    def history(self, entity: str) -> list[dict[str, Any]]:
        key = _live_entity(entity)
        connection = self._connect()
        try:
            rows = connection.execute("SELECT version, watermark, fields FROM live_events WHERE entity=? ORDER BY version", (key,)).fetchall()
        finally:
            connection.close()
        return [{"version": version, "watermark": watermark, "fields": json.loads(fields)}
                for version, watermark, fields in rows]

    def digest(self, as_of: int | None = None) -> str:
        connection = self._connect()
        try:
            connection.execute("BEGIN")
            _, selected = self._as_of(connection, as_of)
            where, params = self._where(selected, None)
            digest = hashlib.sha256()
            for entity, fields in connection.execute(
                    f"SELECT e.entity, e.fields FROM live_events e WHERE {where} ORDER BY e.entity", params):
                digest.update(entity.encode("utf-8"))
                digest.update(b"\x00")
                digest.update(fields.encode("utf-8"))
                digest.update(b"\n")
            connection.rollback()
        finally:
            connection.close()
        return digest.hexdigest()


    def _snapshot_rows(self, as_of: int | None) -> tuple[int, int, dict[str, dict[str, Any]]]:
        connection = self._connect()
        try:
            connection.execute("BEGIN")
            current, selected = self._as_of(connection, as_of)
            where, params = self._where(selected, None)
            rows = {entity: json.loads(fields) for entity, fields in connection.execute(
                f"SELECT e.entity, e.fields FROM live_events e WHERE {where} ORDER BY e.entity", params)}
            connection.rollback()
        finally:
            connection.close()
        return current, selected, rows

    @staticmethod
    def _bound(name: str, value: Any) -> str:
        if not isinstance(value, str) or not _SHA.fullmatch(value):
            raise ValueError(f"{name}须为 64 位小写 SHA-256")
        return value

    def diff(self, base: int, candidate: int | None = None, *, fields: Sequence[str] | None = None) -> dict[str, Any]:
        if type(base) is not int or base < 0:
            raise ValueError("差分基准水位必须是非负整数")
        if candidate is not None and (type(candidate) is not int or candidate < 0):
            raise ValueError("差分候选水位必须是非负整数")
        names: list[str] | None = None
        if fields is not None:
            if isinstance(fields, str) or not isinstance(fields, Sequence) or not fields or len(fields) > _LIVE_MAX_FIELDS:
                raise ValueError("差分字段数量超出范围")
            names = []
            for value in fields:
                name = _live_field(value)
                if name in names:
                    raise ValueError("差分字段重复")
                names.append(name)
        _, base_as, before = self._snapshot_rows(base)
        _, candidate_as, after = self._snapshot_rows(candidate)
        changed: list[dict[str, Any]] = []
        added: list[str] = []
        for entity, new in after.items():
            old = before.get(entity)
            if old is None:
                added.append(entity)
                continue
            keys = names if names is not None else sorted(set(old) | set(new))
            diffs = {key: {"before": old.get(key), "after": new.get(key)} for key in keys
                     if old.get(key) != new.get(key)}
            if diffs:
                changed.append({"entity": entity, "fields": diffs})
        removed = sorted(set(before) - set(after))
        affected = sorted([item["entity"] for item in changed] + added + removed)
        return {"base": base_as, "candidate": candidate_as, "changed": changed, "added": added,
                "removed": removed, "affected_ids": affected, "changed_count": len(changed),
                "added_count": len(added), "removed_count": len(removed)}

    def group_counts(self, field: str, *, filters: Mapping[str, Any] | None = None, as_of: int | None = None,
                    limit: int = 20) -> dict[str, Any]:
        name = _live_field(field)
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("实时表分组数量超出范围")
        if filters is not None and not isinstance(filters, Mapping):
            raise ValueError("实时表筛选须为字段到值的对象")
        connection = self._connect()
        try:
            connection.execute("BEGIN")
            current, selected = self._as_of(connection, as_of)
            where, params = self._where(selected, filters)
            rows = connection.execute(
                f"SELECT json_extract(e.fields, ?) AS value, COUNT(*) AS count FROM live_events e "
                f"WHERE {where} GROUP BY value ORDER BY count DESC, value LIMIT ?",
                ["$." + name, *params, limit],
            ).fetchall()
            connection.rollback()
        finally:
            connection.close()
        groups = [{"value": value, "count": int(count)} for value, count in rows]
        return {"watermark": current, "as_of": selected, "field": name, "filters": dict(filters or {}),
                "groups": groups, "total": sum(item["count"] for item in groups)}

    def preview(self, base_as_of: int, changes: Mapping[str, Mapping[str, Any]], *,
                rule_sha256: str, input_sha256: str, scope_sha256: str, lock_sha256: str) -> dict[str, Any]:
        if type(base_as_of) is not int or base_as_of < 0:
            raise ValueError("预览基准水位必须是非负整数")
        bindings = [self._bound("规则摘要", rule_sha256), self._bound("输入摘要", input_sha256),
                    self._bound("范围摘要", scope_sha256), self._bound("锁定摘要", lock_sha256)]
        if not isinstance(changes, Mapping):
            raise ValueError("预览变更须为实体到字段的对象")
        current, base, rows = self._snapshot_rows(base_as_of)
        if base != current:
            raise ValueError("影响预览必须基于当前水位")
        planned: list[dict[str, Any]] = []
        for entity, new in changes.items():
            key = _live_entity(entity)
            if key not in rows:
                raise ValueError("影响预览包含不存在的实体")
            after = _live_fields(new)
            before = rows[key]
            if before != after:
                planned.append({"entity": key, "before": before, "after": after})
        if not planned:
            raise ValueError("影响预览没有实际变更")
        marker = hashlib.sha256()
        for entity, fields in rows.items():
            marker.update(entity.encode("utf-8"))
            marker.update(b"\x00")
            marker.update(_live_json(fields).encode("utf-8"))
            marker.update(b"\n")
        production_digest = self.digest()
        if marker.hexdigest() != production_digest:
            raise ValueError("实时表在预览期间发生变化，请重新获取")
        payload = {"base_as_of": base, "current_watermark": current, "rule_sha256": bindings[0],
                   "input_sha256": bindings[1], "scope_sha256": bindings[2], "lock_sha256": bindings[3],
                   "production_digest": production_digest, "changes": planned}
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        token = _sha(raw.encode("utf-8"))
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("INSERT OR REPLACE INTO live_previews(token,payload) VALUES(?,?)", (token, raw))
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()
        return {**payload, "preview_token": token, "applied": False,
                "affected_ids": [item["entity"] for item in planned], "changed_count": len(planned)}

    def apply_preview(self, token: str, *, rule_sha256: str, input_sha256: str, scope_sha256: str,
                      lock_sha256: str, watermark: int | None = None, cancel: Callable[[], bool] | None = None) -> dict[str, Any]:
        if not isinstance(token, str) or not _LIVE_SELECTION.fullmatch(token):
            raise ValueError("预览令牌格式无效")
        bindings = [self._bound("规则摘要", rule_sha256), self._bound("输入摘要", input_sha256),
                    self._bound("范围摘要", scope_sha256), self._bound("锁定摘要", lock_sha256)]
        connection = self._connect()
        try:
            row = connection.execute("SELECT payload FROM live_previews WHERE token=?", (token,)).fetchone()
            if row is None:
                raise ValueError("预览令牌不存在")
            payload = json.loads(row[0])
            for name, expected in zip(("rule_sha256", "input_sha256", "scope_sha256", "lock_sha256"), bindings, strict=True):
                if payload.get(name) != expected:
                    raise ValueError("规则、输入、范围或锁定已变化，旧预览已失效")
            # Keep this read before the write lock: callers may schedule a manual
            # edit between validating the preview and acquiring the write lock.
            planned = payload.get("changes")
            connection.execute("BEGIN IMMEDIATE")
            current = self._current(connection)
            if current != payload.get("current_watermark"):
                raise ValueError("实时表在预览后发生变化，旧预览已失效")
            where, params = self._where(current, None)
            digest = hashlib.sha256()
            current_rows: dict[str, dict[str, Any]] = {}
            for entity, fields in connection.execute(
                    f"SELECT e.entity, e.fields FROM live_events e WHERE {where} ORDER BY e.entity", params):
                digest.update(entity.encode("utf-8"))
                digest.update(b"\x00")
                digest.update(fields.encode("utf-8"))
                digest.update(b"\n")
                current_rows[entity] = json.loads(fields)
            if digest.hexdigest() != payload.get("production_digest"):
                raise ValueError("实时表在预览后发生变化，旧预览已失效")
            if not isinstance(planned, list) or not planned:
                raise ValueError("预览没有可应用的变更")
            target = current + 1 if watermark is None else watermark
            if type(target) is not int or target < 1:
                raise ValueError("更新水位必须是正整数")
            if target <= current:
                connection.rollback()
                return {"watermark": current, "applied": 0, "late_watermark": True,
                        "stale": len(planned), "duplicates": 0, "digest": digest.hexdigest(),
                        "preview_token": token}
            events: list[tuple[str, dict[str, Any]]] = []
            for item in planned:
                if not isinstance(item, Mapping) or set(item) != {"entity", "before", "after"}:
                    raise ValueError("预览变更格式无效")
                entity = _live_entity(item.get("entity"))
                before = item.get("before")
                after = _live_fields(item.get("after"))
                if entity not in current_rows or current_rows[entity] != before:
                    raise ValueError("实时表在预览后发生变化，旧预览已失效")
                if any(existing == entity for existing, _fields in events):
                    raise ValueError("预览包含重复实体")
                events.append((entity, after))
            versions: dict[str, int] = {}
            for entity, _fields in events:
                row_version = connection.execute(
                    "SELECT MAX(version) FROM live_events WHERE entity=?", (entity,)).fetchone()
                versions[entity] = int(row_version[0]) if row_version is not None and row_version[0] is not None else 0
            applied = 0
            for index, (entity, after) in enumerate(events):
                if cancel is not None and index % 128 == 0 and cancel():
                    raise InterruptedError("已取消实时表更新")
                version = versions[entity] + 1
                connection.execute("INSERT INTO live_events(entity,version,watermark,fields) VALUES(?,?,?,?)",
                                   (entity, version, target, _live_json(after)))
                versions[entity] = version
                applied += 1
            connection.execute("UPDATE live_meta SET value=? WHERE key='watermark'", (str(target),))
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()
        return {"watermark": target, "applied": applied, "late_watermark": False,
                "stale": 0, "duplicates": 0, "digest": self.digest(), "preview_token": token}
