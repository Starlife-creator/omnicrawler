"""CSV 写出用 `writer` + 显式列表，但输出必须与 `DictWriter` **逐字节相同**。

为什么要有这个文件（2026-11-25）：

原实现是 `csv.DictWriter` + 生成器 dict：

```python
writer = csv.DictWriter(handle, fieldnames=headers, extrasaction="ignore")
writer.writeheader()
writer.writerows({key: excel_safe(value) for key, value in row.items()} for row in records)
```

每行都要先造一个 8 键 dict（只为被 DictWriter 再拆开），再走 `_dict_to_list`。
改成按 headers 顺序直接取值：

```python
writer = csv.writer(handle)
writer.writerow(headers)
for row in records:
    writer.writerow([safe(row.get(key, "")) for key in headers])
```

实测 50k 行 × 8 列：123 ms -> 88 ms（1.4x）。

**本文件守的是等价性，不是速度** —— 这类「换个写法更快」的改动最容易悄悄改变
输出（列顺序、缺失值、None 处理）。所以逐字节比对。
"""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path

from omnicrawler.core.config import AppConfig
from omnicrawler.core.utils import excel_safe
from omnicrawler.pipeline.exporters import export_all
from omnicrawler.state.state_store import StateStore

# 刻意混入：缺字段、None、超长值、公式前缀、中文、引号、逗号。
_PAYLOADS: tuple[dict[str, str | int | None], ...] = (
    {"title": "正常", "url": "https://e.com/1", "price": 1},
    {"title": None, "url": "https://e.com/2"},
    {"title": "=SUM(A1)", "url": "@user", "price": 3},
    {"title": 'a,b"c', "url": "https://e.com/4", "price": 4},
    {"title": "x" * 40000, "url": "https://e.com/5", "price": 5},
)


def _seed(tmp_path: Path) -> tuple[AppConfig, StateStore, str]:
    work = tmp_path / "work"
    work.mkdir()
    raw = {
        "project": {"name": "t", "workspace": str(work)},
        "source": {"kind": "static_html", "seeds": ["https://example.com/l"]},
        "outputs": {"csv": True, "jsonl": False, "xlsx": False, "parquet": False, "duckdb": False},
    }
    config = AppConfig(tmp_path / "c.yaml", tmp_path, raw, work)
    state = StateStore(work / "state.sqlite3")
    run_id = state.start_run("t", "c.yaml")
    rows = [
        (f"r{i}", payload["url"], "html_item", "2026-01-01",
         json.dumps(payload, ensure_ascii=False), "{}", run_id, f"fp{i}")
        for i, payload in enumerate(_PAYLOADS)
    ]
    with state.conn:
        state.conn.executemany(
            "INSERT INTO records(record_id,source_url,record_type,created_at,"
            "data_json,evidence_json,run_id,request_fingerprint) VALUES(?,?,?,?,?,?,?,?)",
            rows,
        )
    return config, state, run_id


def _dictwriter_reference(headers: list[str], records: list[dict[str, str | int | None]]) -> bytes:
    """参考实现：原来的 DictWriter + 生成器。"""
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=headers, extrasaction="ignore")
    writer.writeheader()
    writer.writerows({key: excel_safe(value) for key, value in row.items()} for row in records)
    return buffer.getvalue().encode("utf-8-sig")


def test_csv_output_matches_dictwriter(tmp_path: Path) -> None:
    """实际导出的 records.csv 内容必须与 DictWriter 参考实现逐字节相同。"""
    config, state, run_id = _seed(tmp_path)
    with state:
        summary = export_all(config, state, run_id)
    actual = Path(summary["files"]["csv"]).read_bytes()

    # 使用固定字段与预期顺序，不依赖导出器内部的字段展开实现。
    headers = ["record_id", "source_url", "record_type", "created_at", "title", "url", "price"]
    records = [
        {"record_id": f"r{i}", "source_url": payload["url"], "record_type": "html_item",
         "created_at": "2026-01-01", **payload}
        for i, payload in enumerate(_PAYLOADS)
    ]
    expected = _dictwriter_reference(headers, records)

    assert actual == expected, (
        "CSV 输出与 DictWriter 参考实现不一致 —— 列顺序/缺失值/None 处理可能被改了"
    )


def test_missing_field_becomes_empty_string(tmp_path: Path) -> None:
    """记录缺少某列时写空串，不是 "None"。"""
    config, state, run_id = _seed(tmp_path)
    with state:
        summary = export_all(config, state, run_id)
    csv_path = Path(summary["files"]["csv"])
    text = csv_path.read_text(encoding="utf-8-sig")
    assert "None" not in text.replace("NoneType", ""), "缺失值被写成了字符串 None"
