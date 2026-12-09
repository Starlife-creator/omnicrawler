"""StateStore 的「产物与审计」域 —— 从 state_store.py 抽出的 Mixin（P1-3 第三批）。

覆盖条件头缓存读取、产物落盘与审计事件登记：
``conditional_headers`` / ``save_artifact`` / ``add_audit_event``。

宿主共享方法 ``_require_run_id`` 经 TYPE_CHECKING 声明。
"""
from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..core.models import FetchResult
from ..core.utils import json_text, utcnow

if TYPE_CHECKING:
    import sqlite3


class ArtifactsMixin:
    """条件头 / 产物 / 审计域。"""

    # ---- 宿主契约 ----
    conn: sqlite3.Connection
    _lock: Any
    #: 审计哈希链（``security.audit_chain.AuditChain``）；None = 只写 SQLite。
    #: 由 ``attach_audit_chain()`` 注入，见下方说明。
    _audit_chain: Any

    if TYPE_CHECKING:
        @staticmethod
        def _require_run_id(run_id: str | None) -> str | None: ...
    def conditional_headers(self, url: str) -> dict[str, str]:
        with self._lock:
            row = self.conn.execute(
                "SELECT etag, last_modified FROM responses "
                "WHERE (final_url=? OR url=?) ORDER BY id DESC LIMIT 1",
                (url, url),
            ).fetchone()
        if row is None:
            return {}
        headers: dict[str, str] = {}
        if row["etag"]:
            headers["If-None-Match"] = str(row["etag"])
        if row["last_modified"]:
            headers["If-Modified-Since"] = str(row["last_modified"])
        return headers

    def attach_audit_chain(self, chain: Any) -> None:
        """挂上审计哈希链（``audit.strict_chain`` 语义的落地点）。

        ★ 为什么是在这里而不是在 ``AuditChain.__init__` 里自己找 StateStore：
        链是**消费者注入**的，它不认识任务库；否则两个对象相互持有会把
        ``state`` 的初始化顺序绑死（实测：StateStore 在 Pipeline 构造期创建，
        而链要读配置，配置在更外层）。

        不挂链时行为与修前**逐字节一致**（只写 SQLite，三个链列留 NULL）——
        这样既有测试与旧工作区不需要迁移。
        """
        self._audit_chain = chain

    def add_audit_event(
        self,
        action: str,
        *,
        run_id: str | None = None,
        actor: str = "system",
        details: dict[str, Any] | None = None,
    ) -> None:
        self._require_run_id(run_id)
        if not action.strip():
            raise ValueError("Audit action cannot be empty")
        chain = getattr(self, "_audit_chain", None)
        if chain is None:
            with self._lock, self.conn:
                self.conn.execute(
                    "INSERT INTO audit_events(run_id, action, actor, details_json, created_at) "
                    "VALUES(?,?,?,?,?)",
                    (run_id, action, actor, json_text(details or {}), utcnow()),
                )
            return

        # 有链：JSONL 追加与 SQLite 插入同源（seq / prev_hash / record_hash 一并落库）。
        # ★ 用 next_link 而不是 append：append 自己也会 INSERT 一行，那会把每条
        #   审计写两遍（2026-11-29 拆出 next_link 的直接理由）。
        link = chain.next_link(
            run_id=run_id,
            action=action,
            actor=actor,
            event=details or {},
        )
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT INTO audit_events("
                "run_id, action, actor, details_json, created_at, chain_seq, prev_hash, record_hash"
                ") VALUES(?,?,?,?,?,?,?,?)",
                (
                    run_id, action, actor, json_text(details or {}),
                    link["timestamp"], link["seq"], link["prev_hash"], link["record_hash"],
                ),
            )

    def save_artifact(self, run_id: str, result: FetchResult, path: Path) -> None:
        self._require_run_id(run_id)
        values = (run_id, result.request.fingerprint, result.final_url, str(path), result.content_type,
                  len(result.body), result.content_hash, utcnow())
        with self._lock, self.conn:
            inserted = self.conn.execute(
                """
                INSERT OR IGNORE INTO artifacts(
                    run_id, request_fingerprint, source_url, local_path, content_type,
                    size_bytes, sha256, created_at
                ) VALUES(?,?,?,?,?,?,?,?)
                """,
                values,
            )
            if not inserted.rowcount:
                # The inventory is unique by (URL, bytes), not run. A repeat can
                # attest this fetch without moving or overwriting the first receipt.
                self.conn.execute(
                    """
                    INSERT INTO artifact_run_receipts(
                        run_id,request_fingerprint,source_url,local_path,content_type,size_bytes,sha256,created_at
                    )
                    SELECT ?,?,?,?,?,?,?,? WHERE NOT EXISTS (
                        SELECT 1 FROM artifacts WHERE run_id=? AND request_fingerprint=? AND source_url=? AND sha256=?
                    )
                    ON CONFLICT(run_id,request_fingerprint,source_url,sha256) DO NOTHING
                    """,
                    (*values, run_id, result.request.fingerprint, result.final_url, result.content_hash),
                )
