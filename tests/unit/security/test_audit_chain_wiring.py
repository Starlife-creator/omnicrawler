"""审计哈希链必须真的挂到 StateStore 上（A-P2-2 接线守卫）。

## 这个文件替代了什么

``test_audit_chain.py` 测的是 ``AuditChain`` 自己的算得对不对。它全绿的同时：

- ``audit.chain_enabled`` 默认 True、``strict_chain`` / ``chain_path`` 都在
  ``config_defaults`` 里、也都在 ``validate_config`` 里做类型校验；
- 但**代码从未实例化 ``AuditChain``** —— SQLite 的 ``chain_seq`` /
  ``prev_hash`` / ``record_hash`` 三列永远 NULL，``logs/audit-chain.jsonl``
  从未生成。

配置项存在但无效果，比缺这个功能更糟：它让「我们有防篡改审计」成为一个
写在文档和配置里、但运行时看不见的承诺。

## 这里测的三件事

1. 挂链后，**每一条** ``add_audit_event`` 都带上了三个链字段；
2. **只插一行**（不是 ``append()`` 的「JSONL 一份 + SQLite 一份」）；
3. 不挂链时行为与修前逐字节一致（链列保持 NULL）—— 旧工作区不需要迁移。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from omnicrawler.security.audit_chain import GENESIS_HASH, AuditChain, AuditChainBrokenError
from omnicrawler.state import StateStore


@pytest.fixture()
def store(tmp_path: Path) -> StateStore:
    return StateStore(tmp_path / "state.sqlite3")


def test_audit_events_carry_chain_columns(store: StateStore, tmp_path: Path) -> None:
    chain_path = tmp_path / "logs" / "audit-chain.jsonl"
    store.attach_audit_chain(AuditChain(chain_path))

    run_id = "run-chain-1"
    store.add_audit_event("first", run_id=run_id, actor="system", details={"n": 1})
    store.add_audit_event("second", run_id=run_id, actor="system", details={"n": 2})

    # ★ 注意：``StateStore.rows()`` 自己也会记一条 ``raw_rows_query`` 审计
    # （B04-002 调试接口鉴权留痕），所以必须按 run_id 过滤，否则数出 3 行。
    rows = store.rows(
        "SELECT chain_seq, prev_hash, record_hash, action FROM audit_events "
        "WHERE run_id=? ORDER BY id",
        (run_id,),
    )
    assert len(rows) == 2, "挂链后不得把每条审计写成两行"
    assert rows[0]["chain_seq"] == 1
    assert rows[0]["prev_hash"] == GENESIS_HASH
    assert rows[1]["chain_seq"] == 2
    assert rows[1]["prev_hash"] == rows[0]["record_hash"], "前后必须链接"
    assert all(row["record_hash"] for row in rows)


def test_jsonl_and_sqlite_stay_in_sync(store: StateStore, tmp_path: Path) -> None:
    """JSONL 与 SQLite 的 (seq, record_hash) 必须逐条一致，且 verify() 通过。"""
    chain_path = tmp_path / "logs" / "audit-chain.jsonl"
    chain = AuditChain(chain_path)
    store.attach_audit_chain(chain)

    store.add_audit_event("a", run_id="run-chain-2", details={"x": 1})
    store.add_audit_event("b", run_id="run-chain-2", details={"x": 2})

    jsonl = [json.loads(line) for line in chain_path.read_text(encoding="utf-8").splitlines() if line]
    db_rows = store.rows(
        "SELECT chain_seq, record_hash FROM audit_events WHERE run_id=? ORDER BY id",
        ("run-chain-2",),
    )
    assert [(r["seq"], r["record_hash"]) for r in jsonl] == [
        (r["chain_seq"], r["record_hash"]) for r in db_rows
    ]

    # ``store.rows()`` 自己会追加一条 ``raw_rows_query`` 到同一条链上，
    # 所以链里的条数**多于**本次显式写入的 2 条（这是对的：审计要记全）。
    report = chain.verify()
    assert report["ok"] is True
    assert report["verified"] >= 2


def test_strict_chain_raises_on_tampering(store: StateStore, tmp_path: Path) -> None:
    """strict=True 时篡改必须 fail-closed（不是只返回报告）。"""
    chain_path = tmp_path / "logs" / "audit-chain.jsonl"
    chain = AuditChain(chain_path)
    store.attach_audit_chain(chain)
    store.add_audit_event("a", run_id="run-chain-3", details={"x": 1})

    lines = chain_path.read_text(encoding="utf-8").splitlines()
    tampered = json.loads(lines[0])
    tampered["action"] = "tampered"
    chain_path.write_text(json.dumps(tampered, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")

    assert AuditChain(chain_path).verify()["ok"] is False
    with pytest.raises(AuditChainBrokenError):
        AuditChain(chain_path, strict=True).verify()


def test_without_chain_behaviour_is_unchanged(store: StateStore) -> None:
    """不挂链时链列保持 NULL —— 旧工作区与既有测试不需要迁移。"""
    store.add_audit_event("plain", run_id="run-chain-4", details={"x": 1})
    row = store.rows("SELECT chain_seq, prev_hash, record_hash FROM audit_events")[0]
    assert row["chain_seq"] is None
    assert row["prev_hash"] is None
    assert row["record_hash"] is None
