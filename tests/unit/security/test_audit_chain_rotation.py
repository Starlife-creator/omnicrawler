"""审计链必须按大小轮转（防无界增长）。

## 接线前的状态

``audit.chain_enabled`` 默认 True 之后（第 35 轮接线），链会**逐条追加**。
但 ``AuditChain`` 此前**没有任何大小上限**：

- 一个长期运行的实例会把它长到不可控；
- ``_bootstrap`` 每次启动都要**全文读一遍**找回链头，文件越大启动越慢。

## 判据

1. 写满 ``max_bytes`` 后，当前文件被轮转成 ``.1``，新写入落到新文件；
2. **``seq`` 与 ``prev_hash`` 不重置** —— 链接着上一段继续（不重置才是「链」）；
3. 轮转失败不阻断审计写入（宁可文件长大，也不要丢审计）。
"""

from __future__ import annotations

import json
from pathlib import Path

from omnicrawler.security.audit_chain import AuditChain


def test_rotates_when_max_bytes_exceeded(tmp_path: Path) -> None:
    path = tmp_path / "logs" / "audit-chain.jsonl"
    chain = AuditChain(path, max_bytes=2000)

    written = 0
    while not (tmp_path / "logs" / "audit-chain.jsonl.1").exists() and written < 500:
        chain.next_link(action="tick", event={"n": written, "pad": "x" * 50})
        written += 1

    rotated = path.with_suffix(path.suffix + ".1")
    assert rotated.is_file(), f"写满 2000 字节后应轮转出 .1（已写 {written} 条）"
    assert written > 1, "轮转不应该发生在第一条"

    # 轮转后的文件仍在增长（新写入落到新文件）
    before = path.stat().st_size
    chain.next_link(action="after-rotate", event={"n": -1})
    assert path.stat().st_size > before


def test_rotation_does_not_reset_the_chain(tmp_path: Path) -> None:
    """轮转后 seq 必须**接着**上一段，而不是从 1 重来。"""
    path = tmp_path / "logs" / "audit-chain.jsonl"
    chain = AuditChain(path, max_bytes=1500)
    last_seq = 0
    for index in range(400):
        record = chain.next_link(action="tick", event={"n": index, "pad": "y" * 50})
        last_seq = record["seq"]
        if path.with_suffix(path.suffix + ".1").exists() and index > 5:
            break

    assert path.with_suffix(path.suffix + ".1").is_file()
    follow = chain.next_link(action="after", event={})
    assert follow["seq"] == last_seq + 1, "轮转不得重置序号"
    assert follow["prev_hash"], "轮转后 prev_hash 必须仍然链接"


def test_no_rotation_when_disabled(tmp_path: Path) -> None:
    """max_bytes<=0 表示不轮转（显式关闭时的行为）。"""
    path = tmp_path / "logs" / "audit-chain.jsonl"
    chain = AuditChain(path, max_bytes=0)
    for index in range(50):
        chain.next_link(action="tick", event={"n": index, "pad": "z" * 200})
    assert not path.with_suffix(path.suffix + ".1").exists()
    assert path.stat().st_size > 0


def test_all_records_stay_readable_after_rotation(tmp_path: Path) -> None:
    """轮转不能损坏已写入的记录（每一行仍是合法 JSON）。"""
    path = tmp_path / "logs" / "audit-chain.jsonl"
    chain = AuditChain(path, max_bytes=1200)
    for index in range(200):
        chain.next_link(action="tick", event={"n": index, "pad": "w" * 40})
    for candidate in (path, path.with_suffix(path.suffix + ".1")):
        if not candidate.is_file():
            continue
        for line in candidate.read_text(encoding="utf-8").splitlines():
            if line.strip():
                json.loads(line)  # 不抛即通过
