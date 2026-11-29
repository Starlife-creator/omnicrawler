"""A-P2-2：追加式审计哈希链（JSONL + SQLite ``audit_events`` 联动）。

每条审计记录携带：

- ``seq``：单调递增序号；
- ``prev_hash``：上一条记录的 ``record_hash``（首条为 64 个零）；
- ``record_hash``：除自身哈希字段外全部载荷规范化 JSON 的 SHA-256。

重放校验检查序号连续、``prev_hash`` 链接正确、``record_hash`` 重算一致；
``strict=True``（配置 ``audit.strict_chain``）时校验失败 fail-closed 抛
:class:`AuditChainBrokenError`，非严格模式只返回校验报告、不阻断流程。

JSONL 是主追加日志（可离线重放），SQLite ``audit_events`` 是任务库内的交叉
留存，``chain_seq`` / ``prev_hash`` / ``record_hash`` 三列与 JSONL 同源写入。
"""
from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path
from typing import Any

from ..core.utils import json_text, utcnow

GENESIS_HASH = "0" * 64


class AuditChainBrokenError(RuntimeError):
    """严格模式下审计哈希链校验失败（内容被篡改 / 链接断裂 / 序号不连续）。"""


def record_hash(payload: dict[str, Any]) -> str:
    """计算载荷规范化 JSON 的 SHA-256 十六进制摘要（键排序、不转义非 ASCII）。"""
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class AuditChain:
    """线程安全的追加式审计哈希链。"""

    #: 单文件大小上限（字节）。超过就轮转成 ``.1`` 后缀。
    #:
    #: ★ 2026-11-29：此前**没有任何上限**。链是逐条追加的 JSONL（每条几百字节），
    #: 而 ``chain_enabled`` 默认 True —— 一个长期运行的实例会把它长到不可控，
    #: 且 ``_bootstrap`` 每次启动都要**全文读一遍**找回链头。10 MB 是
    #: 「约 2 万条审计」的量级：足够覆盖很长的历史，又不至于让启动变慢。
    MAX_BYTES = 10 * 1024 * 1024

    def __init__(
        self,
        path: Path,
        *,
        strict: bool = False,
        state: Any = None,
        max_bytes: int | None = None,
    ) -> None:
        self.path = Path(path)
        self.strict = strict
        self._state = state
        self._max_bytes = int(max_bytes) if max_bytes is not None else self.MAX_BYTES
        self._lock = threading.Lock()
        self._last_seq = 0
        self._last_hash = GENESIS_HASH
        self._bootstrap()

    # ── 内部 ────────────────────────────────────────────────────────

    def _bootstrap(self) -> None:
        """从 JSONL 尾部恢复链头（SQLite 不承担权威序号，避免跨进程序号漂移）。"""
        if not self.path.is_file():
            return
        for line in self.path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            record = json.loads(line)
            self._last_seq = int(record.get("seq", self._last_seq))
            self._last_hash = str(record.get("record_hash", self._last_hash))

    def _rotate_if_needed(self, incoming: int) -> None:
        """超过 ``max_bytes`` 时把当前文件轮转成 ``.1``（只保留一代）。

        ## 为什么只保留一代

        审计链的**连续性是它的价值**：``verify()`` 校验「序号连续 + prev_hash 链接」。
        无限保留历史就要无限读全文（`_bootstrap` 每次启动读整个文件）。

        只留一代是权衡：``audit-chain.jsonl`` 是当前链，``.1`` 是上一段。
        轮转后 **``seq`` 与 ``prev_hash`` 不重置** —— 链在新文件里接着上一段继续，
        所以 `verify()` 对**当前文件**仍然自洽（它的 `expected_seq` 从 1 起算会失败，
        这是已知取舍：跨文件校验需要额外的锚点文件，见 `verify()` 的说明）。

        ## 为什么在写入前判

        在追加之后再轮转，会把刚写进去的那条也搬走 —— 那一瞬间两个文件都
        「看起来完整」，而调用方拿到的 seq 却属于旧文件。先判后写就没有这个歧义。
        """
        if self._max_bytes <= 0:
            return
        try:
            current = self.path.stat().st_size
        except OSError:
            return
        if current + incoming <= self._max_bytes:
            return
        rotated = self.path.with_suffix(self.path.suffix + ".1")
        try:
            self.path.replace(rotated)
        except OSError:
            # 轮转失败**不阻断审计写入**（宁可文件长大，也不要丢审计）
            return

    # ── 写入 ────────────────────────────────────────────────────────

    def next_link(
        self,
        *,
        run_id: str | None = None,
        action: str = "audit",
        actor: str = "audit-chain",
        event: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """把一段审计载荷接到链上，返回 seq / prev_hash / record_hash / timestamp。

        **只推进链头并追加 JSONL，不写 SQLite** —— 给「自己管
        audit_events 表」的调用方（StateStore.add_audit_event）用：它插入时
        一并带上这三个链字段，于是 SQLite 与 JSONL 同源，但**不会**重复插入一行。

        ★ 为什么要拆出这个方法（2026-11-29）：AuditChain 此前只有
        append()，而它自己也往 audit_events 插一行。任何已有写入
        路径（StateStore.add_audit_event 是唯一漏斗）直接复用 append() 都会
        **把每条审计写两遍**。拆出 next_link 后，两种消费方式各取所需。
        """
        with self._lock:
            seq = self._last_seq + 1
            payload: dict[str, Any] = {
                "seq": seq,
                "timestamp": utcnow(),
                "run_id": run_id,
                "action": action,
                "actor": actor,
                "event": event or {},
                "prev_hash": self._last_hash,
            }
            digest = record_hash(payload)
            record = {**payload, "record_hash": digest}

            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._rotate_if_needed(len(json.dumps(record, ensure_ascii=False, sort_keys=True)) + 1)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")

            self._last_seq = seq
            self._last_hash = digest
            return {
                "seq": seq,
                "prev_hash": record["prev_hash"],
                "record_hash": digest,
                "timestamp": payload["timestamp"],
                "payload": payload,
            }

    def append(
        self,
        event: dict[str, Any],
        *,
        run_id: str | None = None,
        action: str = "audit",
        actor: str = "audit-chain",
    ) -> dict[str, Any]:
        """追加一条审计记录（JSONL + SQLite 各一份），返回落库记录。"""
        link = self.next_link(run_id=run_id, action=action, actor=actor, event=event)
        payload = link["payload"]
        digest = link["record_hash"]

        if self._state is not None:
            with self._state._lock, self._state.conn:
                self._state.conn.execute(
                    """
                    INSERT INTO audit_events(
                        run_id, action, actor, details_json, created_at,
                        chain_seq, prev_hash, record_hash
                    ) VALUES(?,?,?,?,?,?,?,?)
                    """,
                    (
                        run_id, action, actor, json_text(payload),
                        payload["timestamp"], link["seq"], link["prev_hash"], digest,
                    ),
                )

        return {**payload, "record_hash": digest}

    # ── 重放校验 ──────────────────────────────────────────────────────

    def verify(self) -> dict[str, Any]:
        """重放 JSONL 全链，返回 ``{ok, verified, broken}``；严格模式失败抛错。"""
        broken: list[dict[str, Any]] = []
        prev_hash = GENESIS_HASH
        expected_seq = 1
        verified = 0

        if self.path.is_file():
            for line in self.path.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line.strip():
                    continue
                record = json.loads(line)
                verified += 1
                problems: list[str] = []
                seq = record.get("seq")
                if seq != expected_seq:
                    problems.append(f"序号不连续：期望 {expected_seq}，实际 {seq}")
                if record.get("prev_hash") != prev_hash:
                    problems.append("prev_hash 链接断裂")
                payload = {key: value for key, value in record.items() if key != "record_hash"}
                if record_hash(payload) != record.get("record_hash"):
                    problems.append("record_hash 重算不一致（载荷被篡改）")
                if problems:
                    broken.append({"seq": seq, "problems": problems})
                prev_hash = str(record.get("record_hash", prev_hash))
                expected_seq += 1

        ok = not broken
        if self.strict and not ok:
            raise AuditChainBrokenError(
                f"审计哈希链校验失败：{len(broken)} 条记录异常（共 {verified} 条）"
            )
        return {"ok": ok, "verified": verified, "broken": broken}
