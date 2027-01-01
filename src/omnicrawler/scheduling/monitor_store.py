"""Atomic monitor observations and recoverable delivery attempts."""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

from ..core.runtime_paths import portable_data_root
from ..state.notification_queue import DELIVERY_SCHEMA, enqueue_event

_UNSET = object()

# A listing is only a snapshot; the atomic claim must enforce the same predicate.
# Explicit retries bypass a delay or failure, never a live lease or a closed receipt.
_CLAIMABLE = (
    "status IN ('pending','retrying','sending','failed') AND lease_until<=? "
    "AND (? OR (status!='failed' AND next_attempt<=?))"
)

#: 变更监控默认数据目录名（在应用数据根之下）。
MONITOR_DIRNAME = ".omnicrawler_monitor"


def default_monitor_dir() -> Path:
    """变更监控数据目录的默认位置 —— **应用数据根之下，不是进程 cwd**。

    ## 为什么不能是 ``Path(".omnicrawler_monitor")``

    相对路径按**进程当前工作目录**解析，而 cwd 取决于用户从哪里启动应用：

    * 从桌面快捷方式启动 ⇒ 落在用户家目录或安装目录；
    * 从项目目录用 CLI 启动 ⇒ 落在**当前任务的项目里**；
    * 从我们的仓库里跑测试 ⇒ 落在**仓库根**（实测已累积 4 MB
      ``baselines.json`` + ``monitor.sqlite3``，被 ``.gitignore`` 遮着没人发现）。

    后果不只是「多一个目录」：同一个用户的监控规则/基线会随启动位置不同而
    **各存一份** ⇒ 换个目录启动就「规则全没了」。这与
    ``runtime_paths.portable_data_root()`` 的既有判断一致：**用户可写数据跟着
    安装根走，不跟着 cwd 走**。

    该目录仍可由 ``ChangeDetector(data_dir=...)`` 显式覆盖（测试一律显式传
    ``tmp_path``），所以这里只做**默认值**的修正，不改任何调用方语义。
    """
    return portable_data_root() / MONITOR_DIRNAME


class BaselineConflictError(RuntimeError):
    """Another owner changed or removed the expected monitor baseline."""


class MonitorStore:
    def __init__(self, directory: Path, *, delivery_only: bool = False) -> None:
        self.path = directory if delivery_only else directory / "monitor.sqlite3"
        self.delivery_only = delivery_only
        self._claims: dict[tuple[str, str], str] = {}

    @contextmanager
    def connection(self):
        if self.delivery_only and not self.path.is_file():
            raise FileNotFoundError("记录通知状态库不存在")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=5)
        connection.row_factory = sqlite3.Row
        try:
            if self.delivery_only:
                from ..state.migrations import SCHEMA_VERSION
                if connection.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                    raise ValueError("请通过StateStore先升级记录通知状态库，未修改数据库")
            else:
                connection.execute("PRAGMA journal_mode=WAL")
                connection.executescript("""
                    CREATE TABLE IF NOT EXISTS baselines(rule_id TEXT PRIMARY KEY, body_json TEXT NOT NULL);
                    CREATE TABLE IF NOT EXISTS observations(
                        id INTEGER PRIMARY KEY,rule_id TEXT NOT NULL,body_json TEXT NOT NULL,observed_at REAL NOT NULL);
                    CREATE TABLE IF NOT EXISTS revisit(
                        rule_id TEXT PRIMARY KEY,state_json TEXT NOT NULL,
                        next_due REAL,retry_after REAL,latest_due REAL);
                    CREATE INDEX IF NOT EXISTS revisit_next_due ON revisit(next_due);
                    CREATE INDEX IF NOT EXISTS revisit_latest_due ON revisit(latest_due);
                """ + DELIVERY_SCHEMA)
            connection.execute("BEGIN IMMEDIATE")
            for table in ("deliveries", "target_deliveries"):
                columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
                if "lease_token" not in columns:
                    connection.execute(f"ALTER TABLE {table} ADD COLUMN lease_token TEXT NOT NULL DEFAULT ''")
            connection.commit()
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def baselines(self) -> dict[str, dict[str, Any]]:
        if not self.path.is_file():
            return {}
        with self.connection() as connection:
            return {row["rule_id"]: json.loads(row["body_json"]) for row in connection.execute("SELECT * FROM baselines")}

    def save(self, rule_id: str, baseline: dict[str, Any], event: dict[str, Any] | None = None,
             *, pending: bool = True, targets: list[str] | None = None, expected: Any = _UNSET) -> None:
        with self.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            previous = connection.execute("SELECT body_json FROM baselines WHERE rule_id=?", (rule_id,)).fetchone()
            current = json.loads(previous[0]) if previous is not None else None
            if expected is not _UNSET and current != expected:
                raise BaselineConflictError("监控基线已被其它执行更新，请重新检查")
            if "observed_content" in baseline:
                connection.execute("INSERT INTO observations(rule_id,body_json,observed_at) VALUES(?,?,?)",
                                   (rule_id, json.dumps({"content": baseline["observed_content"],
                                                        "hash": baseline.get("observed_hash")}, ensure_ascii=False), time.time()))
            connection.execute("INSERT INTO baselines VALUES(?,?) ON CONFLICT(rule_id) DO UPDATE SET body_json=excluded.body_json",
                               (rule_id, json.dumps(baseline, ensure_ascii=False)))
            if event is not None:
                enqueue_event(connection, rule_id, event, targets=targets or [], pending=pending)

    def pending(self, rule_ids: set[str], *, force: bool = False, target: bool = False, event_ids: set[str] | None = None) -> list[dict[str, Any]]:
        if not self.path.is_file() or not rule_ids:
            return []
        now = time.time()
        with self.connection() as connection:
            table = "target_deliveries" if target else "deliveries"
            rows = connection.execute(
                f"SELECT * FROM {table} WHERE rule_id IN (SELECT value FROM json_each(?)) "
                "AND (? OR event_id IN (SELECT value FROM json_each(?))) "
                f"AND {_CLAIMABLE} ORDER BY rowid LIMIT 1000",
                (json.dumps(sorted(rule_ids)), event_ids is None, json.dumps(sorted(event_ids or set())), now, force, now)).fetchall()
        return [dict(row) for row in rows]

    def claim(self, event_id: str, *, target_id: str = "", force: bool = False) -> str:
        with self.connection() as connection:
            now = time.time()
            table = "target_deliveries" if target_id else "deliveries"
            suffix, params = (" AND target_id=?", [target_id]) if target_id else ("", [])
            token = uuid4().hex
            cursor = connection.execute(f"UPDATE {table} SET status='sending',lease_until=?,lease_token=?,attempts=attempts+1 "
                                        f"WHERE event_id=? AND {_CLAIMABLE}" + suffix,
                                        [now + 120, token, event_id, now, force, now, *params])
            if cursor.rowcount == 1:
                self._claims[(event_id, target_id)] = token
                return token
            return ""

    def acknowledge(self, event_id: str, *, target_id: str = "", lease_token: str = "") -> None:
        with self.connection() as connection:
            table = "target_deliveries" if target_id else "deliveries"
            suffix, params = (" AND target_id=?", [target_id]) if target_id else ("", [])
            token = lease_token or self._claims.get((event_id, target_id), "")
            guard = " AND status='sending' AND lease_token=?" if token else " AND status IN ('pending','retrying','failed') AND lease_until<=?"
            connection.execute(f"UPDATE {table} SET status='submitted',lease_until=0,error='' WHERE event_id=?" + suffix + guard,
                               [event_id, *params, token or time.time()])
        if self._claims.get((event_id, target_id)) == token:
            self._claims.pop((event_id, target_id), None)

    def suppress_desktop(self, rule_id: str, event_id: str, reason: str) -> None:
        """Record a skipped desktop receipt; keep the event and independent targets intact."""
        with self.connection() as connection:
            connection.execute("UPDATE deliveries SET status='suppressed',error=?,lease_until=0,lease_token='' "
                               "WHERE rule_id=? AND event_id=? AND lease_until<=? "
                               "AND status IN ('pending','retrying','failed','sending')",
                               (reason, rule_id, event_id, time.time()))

    def fail(self, event_id: str, *, target_id: str = "", error: str = "notification_failed", delay: float | None = None, permanent: bool = False, lease_token: str = "") -> None:
        with self.connection() as connection:
            table = "target_deliveries" if target_id else "deliveries"
            suffix, params = (" AND target_id=?", [target_id]) if target_id else ("", [])
            token = lease_token or self._claims.get((event_id, target_id), "")
            guard = " AND status='sending' AND lease_token=?" if token else " AND status IN ('pending','retrying','failed') AND lease_until<=?"
            guarded = [event_id, *params, token or time.time()]
            row = connection.execute(f"SELECT attempts FROM {table} WHERE event_id=?" + suffix + guard, guarded).fetchone()
            if row is not None:
                attempts = int(row["attempts"])
                connection.execute(f"UPDATE {table} SET status=?,lease_until=0,next_attempt=?,error=? WHERE event_id=?" + suffix + guard,
                                   ["failed" if attempts >= 8 or permanent else "retrying",
                                    time.time() + min(300, max(0, delay if delay is not None else 2 ** attempts)),
                                    error, *guarded])
        if self._claims.get((event_id, target_id)) == token:
            self._claims.pop((event_id, target_id), None)

    def revoke_targets(self, active: dict[str, set[str]], *, rule_ids: set[str] | None = None,
                       event_ids: set[str] | None = None) -> None:
        with self.connection() as connection:
            rows = connection.execute("SELECT event_id,target_id,rule_id FROM target_deliveries WHERE status IN ('pending','retrying','sending','failed') "
                "AND (? OR rule_id IN (SELECT value FROM json_each(?))) "
                "AND (? OR event_id IN (SELECT value FROM json_each(?)))",
                (rule_ids is None, json.dumps(sorted(rule_ids or set())),
                 event_ids is None, json.dumps(sorted(event_ids or set())))).fetchall()
            for row in rows:
                if row["target_id"] not in active.get(row["rule_id"], set()):
                    connection.execute("UPDATE target_deliveries SET status='cancelled',lease_until=0 WHERE event_id=? AND target_id=?",
                                       (row["event_id"], row["target_id"]))

    def observation_report(self, rule_id: str) -> list[dict[str, Any]]:
        with self.connection() as connection:
            return [json.loads(row[0]) for row in connection.execute(
                "SELECT body_json FROM observations WHERE rule_id=? ORDER BY id DESC LIMIT 100", (rule_id,))]

    def revisit_all(self) -> list[dict[str, Any]]:
        """Return persisted revisit states in due-index order."""
        if not self.path.is_file():
            return []
        with self.connection() as connection:
            rows = connection.execute(
                "SELECT state_json FROM revisit WHERE next_due IS NOT NULL ORDER BY next_due")
            return [json.loads(row[0]) for row in rows]

    def revisit_get(self, rule_id: str) -> dict[str, Any] | None:
        if not self.path.is_file():
            return None
        with self.connection() as connection:
            row = connection.execute(
                "SELECT state_json FROM revisit WHERE rule_id=?", (rule_id,)).fetchone()
            return json.loads(row[0]) if row is not None else None

    def revisit_save(self, rule_id: str, state: dict[str, Any]) -> None:
        """Upsert one object; the next_due/latest_due indexes are maintained by SQLite."""
        with self.connection() as connection:
            connection.execute(
                "INSERT INTO revisit(rule_id,state_json,next_due,retry_after,latest_due) VALUES(?,?,?,?,?)"
                " ON CONFLICT(rule_id) DO UPDATE SET state_json=excluded.state_json,next_due=excluded.next_due,"
                "retry_after=excluded.retry_after,latest_due=excluded.latest_due",
                (rule_id, json.dumps(state, ensure_ascii=False),
                 state.get("next_due"), state.get("retry_after"), state.get("latest_due")))

    def revisit_due(self, now: float, limit: int | None = None) -> list[dict[str, Any]]:
        """Read due objects in next_due index order, optionally bounded by k."""
        if not self.path.is_file():
            return []
        with self.connection() as connection:
            sql = ("SELECT state_json FROM revisit WHERE next_due IS NOT NULL AND next_due<=? "
                   "AND (retry_after IS NULL OR retry_after<=?) ORDER BY next_due")
            params: list[Any] = [now, now]
            if limit is not None:
                sql += " LIMIT ?"
                params.append(max(0, int(limit)))
            return [json.loads(row[0]) for row in connection.execute(sql, params)]

    def revisit_overdue(self, now: float) -> list[dict[str, Any]]:
        """Read objects past their latest acceptable recheck deadline."""
        if not self.path.is_file():
            return []
        with self.connection() as connection:
            rows = connection.execute(
                "SELECT state_json FROM revisit WHERE latest_due IS NOT NULL AND latest_due<=? "
                "ORDER BY latest_due", (now,))
            return [json.loads(row[0]) for row in rows]

    def revisit_delete(self, rule_id: str) -> None:
        if not self.path.is_file():
            return
        with self.connection() as connection:
            connection.execute("DELETE FROM revisit WHERE rule_id=?", (rule_id,))

    def desktop_event_detail(self, rule_id: str, event_id: str) -> dict[str, Any] | None:
        """Read one explicitly selected historical change; never dispatch or claim it."""
        if self.delivery_only or not self.path.is_file():
            return None
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
            row = connection.execute("SELECT body_json FROM deliveries WHERE event_id=? AND rule_id=?",
                                     (event_id, rule_id)).fetchone()
        return json.loads(row[0]) if row else None

    def report(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        with self.connection() as connection:
            return [dict(row) for row in connection.execute(
                "SELECT event_id,rule_id,status,attempts,next_attempt,error,'desktop' AS target_id FROM deliveries "
                "UNION ALL SELECT event_id,rule_id,status,attempts,next_attempt,error,target_id FROM target_deliveries "
                "ORDER BY next_attempt DESC LIMIT 200")]
