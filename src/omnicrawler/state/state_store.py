from __future__ import annotations

import os
import re
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path
from types import TracebackType
from typing import Any, Literal, Self, cast

from ..core.database_lease import database_lease
from .migrations import SCHEMA_VERSION, initialize_schema
from .record_fts import disable_records_fts, ensure_records_fts, records_fts_ready
from .schema import SCHEMA
from .state_store_artifacts import ArtifactsMixin
from .state_store_discovery import DiscoveryMixin
from .state_store_plugin_state import PluginStateMixin
from .state_store_quality import QualityMixin
from .state_store_queue import QueueMixin
from .state_store_records import RecordsMixin
from .state_store_runs import RunsMixin

DELIVERY_RESPONSE_COLUMNS = (
    "final_url", "status_code", "content_type", "size_bytes", "content_sha256",
    "raw_path", "changed", "elapsed_seconds", "fetched_at",
)


@contextmanager
def _ordered_delivery_rows(
    conn: sqlite3.Connection, run_id: str | None,
) -> Iterator[Iterator[dict[str, Any]]]:
    """Stream the existing delivery order using the caller's connection and transaction."""
    query = "SELECT * FROM records ORDER BY created_at, record_id"
    params: tuple[str, ...] = ()
    if run_id is not None:
        query = "SELECT * FROM records WHERE run_id=? ORDER BY created_at, record_id"
        params = (run_id,)
    with closing(conn.execute(query, params)) as cursor:
        yield (dict(row) for row in cursor)


class _ClosedConnection:
    """S2.5.42：close() 后 conn 的受控占位——任何访问抛可读错误而非 AttributeError。"""

    def __getattr__(self, _name: str) -> Any:
        raise RuntimeError("StateStore 已关闭，禁止继续操作")


class _StateConnection(sqlite3.Connection):
    """Keep individual state writes within the enclosing record-stage transaction."""

    reprocessing = False

    @contextmanager
    def _write_savepoint(self) -> Iterator[None]:
        """Group nested state writes without taking ownership of the caller's transaction."""
        previous = self.reprocessing
        self.reprocessing = True
        try:
            with self:
                yield
        finally:
            self.reprocessing = previous

    def __enter__(self) -> Self:
        if self.reprocessing:
            self.execute("SAVEPOINT record_stage_write")
        else:
            super().__enter__()
        return self

    def __exit__(
        self, typ: type[BaseException] | None, value: BaseException | None, traceback: TracebackType | None
    ) -> Literal[False]:
        if not self.reprocessing:
            return super().__exit__(typ, value, traceback)
        if typ is not None:
            self.execute("ROLLBACK TO record_stage_write")
        self.execute("RELEASE record_stage_write")
        return False


class StateStore(
    ArtifactsMixin,
    DiscoveryMixin,
    PluginStateMixin,
    QualityMixin,
    QueueMixin,
    RecordsMixin,
    RunsMixin,
):
    # B04-003：run_id 参与 SQL 查询与 artifact/response 落盘路径构造，集中校验
    # 防注入/穿越（与 capsule_store._RUN_ID_RE 同源约定：纯安全字符，最长 80）。
    _RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")

    def __init__(self, path: Path, *, records_fts_enabled: bool | None = None,
                 working_records_enabled: bool = False, write_batch_size: int | str | None = None,
                 _existing_snapshot: os.stat_result | None = None) -> None:
        """任务运行者显式应用 FTS 配置，普通调用沿用库的索引状态。"""
        self.path = path
        self.working_records_enabled = working_records_enabled
        normalized_batch: int | str | None
        if write_batch_size is None:
            normalized_batch = None
        elif isinstance(write_batch_size, bool):
            raise ValueError("write_batch_size 必须为 1..256 的整数或 adaptive")
        elif isinstance(write_batch_size, str) and write_batch_size.strip().lower() == "adaptive":
            normalized_batch = "adaptive"
        else:
            try:
                normalized_batch = int(write_batch_size)
            except (TypeError, ValueError):
                raise ValueError("write_batch_size 必须为 1..256 的整数或 adaptive") from None
            if not 1 <= normalized_batch <= 256:
                raise ValueError("write_batch_size 必须为 1..256 的整数或 adaptive")
        self.write_batch_size = normalized_batch
        self._lock = threading.RLock()
        if _existing_snapshot is None:
            path.parent.mkdir(parents=True, exist_ok=True)
        self._lease = database_lease(path)
        self._lease.__enter__()
        try:
            target: Path | str = path
            if _existing_snapshot is not None:
                current = path.lstat()
                if (not os.path.samestat(current, _existing_snapshot) or path.resolve(strict=True) != path
                        or (current.st_mtime_ns, current.st_size)
                        != (_existing_snapshot.st_mtime_ns, _existing_snapshot.st_size)):
                    raise RuntimeError("原状态库已变化，未按原运行确认")
                target = path.as_uri() + "?mode=rw"
            self.conn = sqlite3.connect(
                target, uri=_existing_snapshot is not None, timeout=60, check_same_thread=False, factory=_StateConnection,
            )
            if _existing_snapshot is not None:
                current = path.lstat()
                if (not os.path.samestat(current, _existing_snapshot)
                        or (current.st_mtime_ns, current.st_size)
                        != (_existing_snapshot.st_mtime_ns, _existing_snapshot.st_size)):
                    raise RuntimeError("原状态库已变化，未按原运行确认")
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA busy_timeout=60000")
            # ★ B4-1：`records` 的 FTS5 同步触发器要求 recursive_triggers=ON。
            #
            # `save_records` 走 `INSERT OR REPLACE`，而 REPLACE 在 SQLite 默认的
            # OFF 下**不触发 AFTER DELETE** ⇒ 旧行的倒排条目残留，rowid 被新行复用后
            # 检索会返回**假阳性**（命中一条不含该词的记录）。实测两种模式对照过。
            #
            # 必须在建表之前打开：它是连接级 PRAGMA，且 `initialize_schema` 里的
            # 触发器创建/重建都要在 ON 的语义下发生。
            self.conn.execute("PRAGMA recursive_triggers=ON")
            if _existing_snapshot is not None:
                self.conn.execute("PRAGMA foreign_keys=ON")
                if self.conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                    raise RuntimeError("原状态库版本不匹配，未执行升级")
                self.fts_enabled = records_fts_ready(self.conn)
            else:
                initialize_schema(self.conn, path, SCHEMA)
                if records_fts_enabled is True:
                    self.fts_enabled = ensure_records_fts(self.conn)
                elif records_fts_enabled is False:
                    disable_records_fts(self.conn)
                    self.fts_enabled = False
                else:
                    self.fts_enabled = records_fts_ready(self.conn)
        except BaseException:
            connection = getattr(self, "conn", None)
            if connection is not None:
                connection.close()
            self._lease.__exit__(None, None, None)
            raise

    @classmethod
    def open_existing_for_claim(cls, path: Path, snapshot: os.stat_result) -> Self:
        """Open a file checked by a read-only claimant, without creation or schema writes."""
        return cls(path, _existing_snapshot=snapshot)

    @contextmanager
    def page_transaction(self) -> Iterator[None]:
        """Atomically release discovery with its parent, including inside a caller's transaction."""
        with self._lock:
            conn = cast(_StateConnection, self.conn)
            with conn._write_savepoint() if conn.in_transaction else self.record_stage_transaction():
                yield

    @contextmanager
    def record_stage_transaction(self) -> Iterator[None]:
        """Commit a local batch atomically, or use a savepoint inside a full reprocess."""
        connection = cast(_StateConnection, self.conn)
        with self._lock, connection:
            if connection.reprocessing:
                # _StateConnection opens a savepoint on entry. Never commit
                # the outer all-or-nothing reprocessing transaction here.
                yield
                return
            connection.execute("BEGIN IMMEDIATE")
            connection.reprocessing = True
            try:
                yield
            finally:
                connection.reprocessing = False

    @staticmethod
    def _require_run_id(run_id: str | None) -> str | None:
        """集中校验 run_id（None 放行，用于可选过滤参数；非 None 必须匹配安全字符）。"""
        if run_id is not None and (
            not isinstance(run_id, str) or not StateStore._RUN_ID_RE.fullmatch(run_id)
        ):
            raise ValueError(f"run_id 含非法字符: {run_id!r}")
        return run_id

    def _ensure_response_columns(self) -> None:
        """Upgrade existing 1.0 workspaces without rebuilding their state database."""
        columns = {row[1] for row in self.conn.execute("PRAGMA table_info(responses)")}
        with self.conn:
            if "etag" not in columns:
                self.conn.execute("ALTER TABLE responses ADD COLUMN etag TEXT")
            if "last_modified" not in columns:
                self.conn.execute("ALTER TABLE responses ADD COLUMN last_modified TEXT")


    def _ensure_semantic_change_columns(self) -> None:
        """为旧工作区补 `semantic_changes.baseline`（不重建库）。

        与 `_ensure_response_columns` 同一套做法：先 `PRAGMA table_info` 查列，
        缺则 `ALTER TABLE ... ADD COLUMN`；默认 0 表示"非基线"，与旧数据语义一致。
        """
        columns = {row[1] for row in self.conn.execute("PRAGMA table_info(semantic_changes)")}
        if "baseline" not in columns:
            with self.conn:
                self.conn.execute(
                    "ALTER TABLE semantic_changes ADD COLUMN baseline INTEGER NOT NULL DEFAULT 0"
                )

    def close(self) -> None:
        with self._lock:
            if not self.conn or isinstance(self.conn, _ClosedConnection):
                return
            try:
                self.conn.close()
            finally:
                self._lease.__exit__(None, None, None)
            # S2.5.42：关闭后方法调用得到受控 RuntimeError，而非 AttributeError
            self.conn = _ClosedConnection()  # type: ignore[assignment]

    def __enter__(self) -> StateStore:
        return self

    def __exit__(self, *_args) -> None:
        self.close()


    @contextmanager
    def delivery_record_rows(self, run_id: str | None = None, *, include_resumed: bool = False) -> Iterator[Iterator[dict[str, Any]]]:
        """Read one ordered record snapshot, including any caller-owned transaction.

        Reuse this connection for uncommitted edits and in-memory stores. The
        consumer must finish inside the context and must not write through this
        connection while reading. In WAL mode other connections may still write.
        """
        self._require_run_id(run_id)
        with self._lock:
            started = not self.conn.in_transaction
            if started:
                self.conn.execute("BEGIN")
            try:
                prior_ids: list[str] = []
                if include_resumed and run_id is not None:
                    # Follow only consecutive explicit resumes. A fresh run,
                    # even for the same project, starts a new delivery scope.
                    current = run_id
                    while True:
                        previous = self.conn.execute(
                            "SELECT p.run_id,p.status FROM runs r JOIN run_identities ri ON ri.run_id=r.run_id "
                            "JOIN stage_checkpoints s ON s.run_id=r.run_id AND s.stage='setup' "
                            "AND s.idempotency_key='setup' AND s.status='succeeded' "
                            "JOIN run_identities pi ON pi.task_key=ri.task_key "
                            "JOIN runs p ON p.run_id=pi.run_id AND p.config_path=r.config_path AND p.rowid<r.rowid "
                            "WHERE r.run_id=? AND json_type(s.payload_json,'$.resume')='true' "
                            "ORDER BY p.rowid DESC LIMIT 1", (current,),
                        ).fetchone()
                        if previous is None or previous["status"] != "cancelled":
                            break
                        current = str(previous["run_id"])
                        prior_ids.append(current)
                    prior_ids.reverse()
                with _ordered_delivery_rows(self.conn, run_id) as rows:
                    if prior_ids:
                        def chained() -> Iterator[dict[str, Any]]:
                            for prior_id in prior_ids:
                                with _ordered_delivery_rows(self.conn, prior_id) as old_rows:
                                    yield from old_rows
                            yield from rows
                        yield chained()
                    else:
                        yield rows
            finally:
                if started:
                    self.conn.rollback()


    @contextmanager
    def delivery_response_rows(self, run_id: str) -> Iterator[Iterator[dict[str, Any]]]:
        """Read ordered response metadata inside one audited cursor and the caller's existing transaction."""
        self._require_run_id(run_id)
        select = ", ".join(DELIVERY_RESPONSE_COLUMNS)
        with self._lock:
            connection = cast(_StateConnection, self.conn)
            self._audit_raw_rows_query(connection, "SELECT")
            with closing(connection.execute(
                f"SELECT {select} FROM responses WHERE run_id=? ORDER BY id", (run_id,),
            )) as cursor:
                yield (dict(row) for row in cursor)

    def _audit_raw_rows_query(self, connection: _StateConnection, prefix: str) -> None:
        nested = connection.in_transaction
        try:
            # A standalone read keeps its durable audit. An outer rollback
            # covers SQLite only, not an already appended JSONL attempt.
            with connection._write_savepoint() if nested else nullcontext():
                self.add_audit_event(
                    "raw_rows_query", actor="state_store.rows", details={"prefix": prefix},
                )
        except Exception as exc:  # noqa: BLE001 — 审计失败本身不得阻断诊断查询
            if nested and not connection.in_transaction:
                # E.g. a SQLite RAISE(ROLLBACK) invalidated the entire snapshot.
                raise sqlite3.OperationalError("rows() 审计期间外层事务已终止") from exc

    # -- 安全白名单：ORDER BY 从句紧邻 SQL 执行点 --


    def rows(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        """⚠ 调试/诊断用：执行原始 SQL 查询。

        S2.5.42：只允许只读语句（SELECT/WITH/PRAGMA），拒绝写操作，
        防止注入面被滥用为数据篡改。调用方仍须保证参数化。
        优先使用 set_status / claim / mark_done 等类型安全方法。
        """
        prefix = sql.lstrip().upper()
        if not prefix.startswith(("SELECT", "WITH", "PRAGMA")):
            raise ValueError("rows() 仅允许只读查询（SELECT/WITH/PRAGMA）")
        # B04-002：调试接口鉴权审计——每次原始查询留痕（action=raw_rows_query），
        # 供事后追溯谁在什么阶段执行了什么只读查询。
        with self._lock:
            connection = cast(_StateConnection, self.conn)
            self._audit_raw_rows_query(connection, prefix.split()[0])
            return [dict(row) for row in connection.execute(sql, params).fetchall()]
