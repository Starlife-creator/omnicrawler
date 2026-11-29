"""出网审计必须按大小轮转（与审计链同一类问题）。

## 接线前的状态

``logs/egress-audit.jsonl`` 是**每条出网请求一条记录**，而 `_audit()` 直接
``open("a").write(...)`` —— **没有任何上限**。一次大采集就能写出几十 MB，
长期运行会持续增长。

## 判据

1. 写入前判大小；超限轮转成 `.1``（只保留一代）；
2. 轮转**不丢审计**：已写入的记录仍是合法 JSONL；
3. 轮转失败不阻断（宁可文件长大，也不要丢审计）—— 与既有 ``OSError`` 分支同一取舍。
"""

from __future__ import annotations

import json
from pathlib import Path

from omnicrawler.security.egress import EgressBroker


def _broker(tmp_path: Path, *, max_bytes: int) -> EgressBroker:
    broker = EgressBroker.__new__(EgressBroker)  # 只测审计路径，不构造完整策略
    broker.audit_enabled = True  # type: ignore[attr-defined]
    broker.audit_path = tmp_path / "logs" / "egress-audit.jsonl"  # type: ignore[attr-defined]
    broker._audit_failures = 0  # type: ignore[attr-defined]
    import threading

    broker._audit_lock = threading.Lock()  # type: ignore[attr-defined]
    broker.AUDIT_MAX_BYTES = max_bytes  # type: ignore[attr-defined]
    return broker


def test_rotates_when_limit_exceeded(tmp_path: Path) -> None:
    broker = _broker(tmp_path, max_bytes=800)
    path = broker.audit_path  # type: ignore[attr-defined]
    for index in range(200):
        broker._audit("request", url=f"https://example.com/{index}", pad="x" * 60)
        if path.with_suffix(path.suffix + ".1").exists():
            break
    assert path.with_suffix(path.suffix + ".1").is_file(), "超限后应轮转出 .1"


def test_records_remain_valid_jsonl(tmp_path: Path) -> None:
    broker = _broker(tmp_path, max_bytes=600)
    path = broker.audit_path  # type: ignore[attr-defined]
    for index in range(120):
        broker._audit("request", url=f"https://e.com/{index}", pad="y" * 40)
    seen = 0
    for candidate in (path, path.with_suffix(path.suffix + ".1")):
        if not candidate.is_file():
            continue
        for line in candidate.read_text(encoding="utf-8").splitlines():
            if line.strip():
                json.loads(line)
                seen += 1
    assert seen > 0, "轮转不能把记录弄丢"


def test_no_rotation_under_limit(tmp_path: Path) -> None:
    broker = _broker(tmp_path, max_bytes=10 * 1024 * 1024)
    path = broker.audit_path  # type: ignore[attr-defined]
    broker._audit("request", url="https://example.com/", pad="z" * 10)
    assert path.is_file()
    assert not path.with_suffix(path.suffix + ".1").exists()
