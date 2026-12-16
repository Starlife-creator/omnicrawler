"""Bounded logical readback for the opt-in built-in Parquet delivery."""
from __future__ import annotations

import math
import os
import stat
from contextlib import ExitStack
from pathlib import Path

from .record_readback import ReadbackSurface

_BASE = ("record_id", "source_url", "record_type", "created_at")
_MAX_ROWS = 10_000
_MAX_COLUMNS = 128
_MAX_TEXT = 32 * 1024 * 1024
_MAX_FILE = 64 * 1024 * 1024
_MAX_FOOTER = 1024 * 1024


def _reject(cause: str) -> ValueError:
    return ReadbackSurface.PARQUET.rejection(f"records.parquet {cause}，交付复核失败，未发布本次结果")


def plan_records_parquet(labels, payloads, check=None):
    if len(labels) != len(payloads) or len(labels) > _MAX_ROWS:
        raise _reject("超出复核记录数限制")
    if not labels:
        return {"record_id": str}, []
    schema: dict[str, type] = dict.fromkeys(_BASE, str)
    projected = []
    text_bytes = 0
    for index, (label, payload) in enumerate(zip(labels, payloads, strict=True)):
        if check is not None and index % 128 == 0:
            check()
        if not isinstance(payload, dict) or any(
            key in _BASE or not isinstance(key, str) or not key or "." in key for key in payload
        ):
            raise _reject("仅支持无命名冲突的平面标量字段")
        values = dict(zip(_BASE, (label.record_id, label.source_url, label.record_type, label.created_at), strict=True))
        values.update(payload)
        for name, value in values.items():
            known = schema.setdefault(name, type(None))
            actual = type(value)
            if actual is type(None):
                continue
            if actual not in (str, bool, int, float) or known not in (type(None), actual):
                raise _reject("不支持嵌套或混合类型")
            if (actual is int and not -(2**63) <= value < 2**63) or (actual is float and not math.isfinite(value)):
                raise _reject("不支持超范围数值")
            if actual is str:
                text_bytes += len(value.encode("utf-8"))
                if text_bytes > _MAX_TEXT:
                    raise _reject("超出复核文本大小限制")
            schema[name] = actual
        if len(schema) > _MAX_COLUMNS:
            raise _reject("超出复核列数限制")
        projected.append(values)
    return schema, projected


def _same_stage(left: os.stat_result, right: os.stat_result) -> bool:
    # Some filesystems omit an inode identifier. The regular-file and
    # unchanged-size/time checks still apply on those systems.
    if (not stat.S_ISREG(left.st_mode) or not stat.S_ISREG(right.st_mode)
            or (left.st_size, left.st_mtime_ns)
            != (right.st_size, right.st_mtime_ns)):
        return False
    return not (left.st_ino and right.st_ino) or (left.st_dev, left.st_ino) == (right.st_dev, right.st_ino)


def verify_records_parquet(path: Path, plan, check=None) -> None:
    """Read closed staged bytes, never writer memory or an old visible product."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    types, rows = plan
    arrow = {str: pa.string(), bool: pa.bool_(), int: pa.int64(), float: pa.float64(), type(None): pa.null()}
    expected = pa.schema([pa.field(k, arrow[t]) for k, t in types.items()])
    position = 0
    if check is not None:
        check()
    try:
        metadata = path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or not 0 < metadata.st_size <= _MAX_FILE:
            raise _reject("超出暂存文件大小限制")
        with ExitStack() as stack:
            stream = stack.enter_context(path.open("rb"))
            opened = os.fstat(stream.fileno())
            if not _same_stage(metadata, opened):
                raise _reject("暂存文件已变化")
            if opened.st_size < 12 or stream.read(4) != b"PAR1":
                raise _reject("暂存文件签名无效")
            stream.seek(-8, 2)
            trailer = stream.read(8)
            footer_size = int.from_bytes(trailer[:4], "little")
            if trailer[4:] != b"PAR1" or not 0 < footer_size <= min(_MAX_FOOTER, opened.st_size - 12):
                raise _reject("超出文件尾大小限制")
            stream.seek(0)
            reader = stack.enter_context(pq.ParquetFile(
                stream, thrift_string_size_limit=_MAX_FOOTER, thrift_container_size_limit=200_000,
                memory_map=False,
            ))
            meta = reader.metadata
            if (not expected.equals(reader.schema_arrow) or meta.num_rows != len(rows)
                    or meta.num_row_groups > max(1, len(rows))):
                raise _reject("列、列类型或记录数不一致")
            compressed = uncompressed = column_uncompressed = group_rows = 0
            for index in range(meta.num_row_groups):
                if check is not None:
                    check()
                group = meta.row_group(index)
                if group.num_columns != len(types) or group.num_rows < 0 or group.total_byte_size < 0:
                    raise _reject("分组元数据不一致")
                group_rows += group.num_rows
                if group_rows > len(rows):
                    raise _reject("分组记录数不一致")
                uncompressed += group.total_byte_size
                for j in range(group.num_columns):
                    column = group.column(j)
                    if (column.file_path or column.num_values != group.num_rows
                            or column.total_compressed_size < 0 or column.total_uncompressed_size < 0):
                        raise _reject("列元数据不一致")
                    compressed += column.total_compressed_size
                    column_uncompressed += column.total_uncompressed_size
                if max(compressed, uncompressed, column_uncompressed) > _MAX_FILE:
                    raise _reject("超出解码大小限制")
            if group_rows != len(rows):
                raise _reject("分组记录数不一致")
            for batch in reader.iter_batches(batch_size=128, use_threads=False):
                if check is not None:
                    check()
                for actual in batch.to_pylist():
                    if position >= len(rows):
                        raise _reject("记录数不一致")
                    row = rows[position]
                    for column in types:
                        value, observed = row.get(column), actual[column]
                        if (type(value) is not type(observed) or value != observed
                                or (type(value) is float and value.hex() != observed.hex())):
                            raise _reject(f"第 {position + 1} 条记录的值或类型不一致")
                    position += 1
            if (not _same_stage(opened, os.fstat(stream.fileno()))
                    or not _same_stage(opened, path.lstat())):
                raise _reject("暂存文件已变化")
    except (OSError, TypeError, pa.ArrowException):
        raise _reject("无法读取暂存文件") from None
    if position != len(rows):
        raise _reject("记录数不一致")
