"""StateStore 的「任务队列」域 —— 从 state_store.py 抽出的 Mixin（P1-3 第一批）。

覆盖 BFS/DFS 队列的周期准备、失败重试、入队、认领与终态标记：
``prepare_cycle`` / ``retry_failed`` / ``enqueue`` / ``claim`` / ``_row_to_request`` /
``mark_done`` / ``mark_failed`` / ``pending_count``，以及 ``_CLAIM_ORDER`` 排序表。

以 Mixin 形式保留 ``self`` 语义（宿主 ``conn`` / ``_lock`` 不变），调用点零改动。
"""
from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from ..core.errors import SessionExpiredError
from ..core.models import CrawlRequest
from ..core.utils import canonicalize_url, json_text, parse_iso_utc, redact_headers, utcnow
from .browser_selection import BROWSER_SELECTION_KEY, require_selection
from .claim_index import ROLE_SQL, claim_batch, prepare_heads, temporary_ties

LOGGER = logging.getLogger(__name__)


@dataclass
class PaginationTurns:
    """Per run, not per worker. Counts non-seed admissions, never available budget."""
    after: int
    since_next: int = 0
    # Explicit opt-in: prefer already-queued Next pages before ordinary work.
    # Default false keeps the historical after-N rotation unchanged.
    prefer_next: bool = False


_NEXT_SQL = "(json_extract(meta_json,'$._priority_next')=1 OR json_extract(meta_json,'$._api_pagination_generated')=1)"


class QueueMixin:
    """任务队列域：入队 / 认领 / 终态标记。"""

    # ---- 宿主契约：实例属性（由 StateStore.__init__ 建立）----
    conn: sqlite3.Connection
    _lock: Any
    _browser_selection: str | None = None

    if TYPE_CHECKING:
        def page_transaction(self) -> AbstractContextManager[None]: ...

    _CLAIM_ORDER: dict[str, str] = {
        "bfs": "priority DESC, depth ASC, id ASC",
        "dfs": "depth DESC, priority DESC, id DESC",
        "priority": "priority DESC, depth ASC, id ASC",
        "random": "RANDOM()",
    }
    def prepare_cycle(
        self,
        *,
        reset_all: bool = False,
        reset_api_pagination: bool = False,
        browser_selection: str | None = None,
    ) -> None:
        with self._lock, self.conn:
            self._browser_selection = browser_selection
            self.conn.execute("UPDATE frontier SET status='pending', updated_at=? WHERE status='in_progress'", (utcnow(),))
            if reset_api_pagination:
                # 游标子页属于上一轮响应派生出的临时链。新运行必须从种子返回的
                # 当前游标重新建立，否则 done 子页不会复访，后续变化会永久漏掉。
                # resume=False 时才启用；恢复运行仍沿用尚未完成的原链。
                self.conn.execute(
                    "DELETE FROM frontier "
                    "WHERE json_extract(meta_json, '$._api_pagination_generated') = 1"
                )
            if reset_all:
                # 重定向别名只表示“原请求在本周期已取得该最终 URL”。新周期应由
                # 原始请求重新验证重定向，不应把原请求和旧别名一起拉回 pending。
                self.conn.execute(
                    "DELETE FROM frontier "
                    "WHERE json_extract(meta_json, '$._redirect_alias_of') IS NOT NULL"
                )
                self.conn.execute(
                    "UPDATE frontier SET status='pending', attempts=0, last_error=NULL, updated_at=? WHERE status IN ('done','failed','blocked')",
                    (utcnow(),),
                )

    def retry_failed_selected(self, fingerprints: Sequence[str]) -> int:
        """Reset only explicitly selected failures; login recovery remains generation-bound."""
        if not 1 <= len(fingerprints) <= 1000 or any(
                len(value) != 64 or any(char not in "0123456789abcdef" for char in value)
                for value in fingerprints):
            raise ValueError("选择重试需要 1–1000 个有效请求指纹")
        total = 0
        with self._lock, self.conn:
            for fingerprint in dict.fromkeys(fingerprints):
                cursor = self.conn.execute(
                    "UPDATE frontier SET status='pending', attempts=0, last_error=NULL, updated_at=? "
                    "WHERE fingerprint=? AND status='failed' "
                    "AND COALESCE(json_extract(meta_json, '$._auth_failure.code'), '') != 'session_expired'",
                    (utcnow(), fingerprint),
                )
                total += cursor.rowcount
        return total

    def retry_failed(self, limit: int | None = None) -> int:
        """Move dead-letter frontier entries back to pending without resetting completed work.

        S2.5.38：分批拉取（每批 1000），大规模失败场景内存可控。
        """
        total = 0
        batch = 1000
        while True:
            with self._lock, self.conn:
                remaining = None if limit is None else max(0, limit - total)
                if remaining == 0:
                    break
                want = batch if remaining is None else min(batch, remaining)
                rows = self.conn.execute(
                    "SELECT fingerprint FROM frontier WHERE status='failed' ORDER BY updated_at,id LIMIT ?",
                    (want,),
                ).fetchall()
                if not rows:
                    break
                self.conn.executemany(
                    "UPDATE frontier SET status='pending', attempts=0, last_error=NULL, updated_at=? WHERE fingerprint=?",
                    [(utcnow(), row["fingerprint"]) for row in rows],
                )
            total += len(rows)
            if len(rows) < want:
                break
        return total

    def _queue_meta(self, request: CrawlRequest) -> str:
        if request.render and self._browser_selection is not None:
            return json_text({**request.meta, BROWSER_SELECTION_KEY: self._browser_selection})
        if BROWSER_SELECTION_KEY in request.meta:
            return json_text({k: v for k, v in request.meta.items() if k != BROWSER_SELECTION_KEY})
        return json_text(request.meta)

    def enqueue(self, request: CrawlRequest, *, force: bool = False) -> bool:
        now = utcnow()
        values = (
            request.fingerprint, request.url, request.method.upper(), json_text(redact_headers(request.headers)),
            request.body, request.kind, int(request.render), request.priority, request.depth,
            request.parent_url, self._queue_meta(request), now, now,
        )
        with self._lock, self.conn:
            cursor = self.conn.execute(
                """
                INSERT OR IGNORE INTO frontier(
                    fingerprint, url, method, headers_json, body, kind, render, priority,
                    depth, parent_url, meta_json, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                values,
            )
            inserted = cursor.rowcount > 0
            if force and not inserted:
                # S2.5.42：force 重入队不再重置 attempts（保留重试计数），
                # 仅把状态拉回 pending 并清错误
                self.conn.execute(
                    "UPDATE frontier SET status='pending', last_error=NULL, priority=?, updated_at=? WHERE fingerprint=?",
                    (request.priority, now, request.fingerprint),
                )
                # Only an explicitly reissued render seed owns a replacement binding.
                # A duplicate discovery, stale child or non-render fingerprint collision does not.
                if request.render and self._browser_selection is not None:
                    self.conn.execute(
                        "UPDATE frontier SET meta_json=json_set(meta_json, ?, ?) "
                        "WHERE fingerprint=? AND render=1 AND url=? AND depth=? AND parent_url IS ?",
                        ("$." + BROWSER_SELECTION_KEY, self._browser_selection, request.fingerprint,
                         request.url, request.depth, request.parent_url),
                    )
            # The same fingerprint may be linked normally before another page
            # explicitly identifies it as Next. Keep one row, never revive done work.
            if not inserted and request.meta.get("_priority_next") is True:
                self.conn.execute(
                    "UPDATE frontier SET meta_json=json_set(meta_json,'$._priority_next',1) "
                    "WHERE fingerprint=? AND status='pending'", (request.fingerprint,),
                )
            return inserted

    def mark_redirect_target_done(self, request: CrawlRequest, final_url: str) -> bool:
        """把已成功处理的安全重定向目标登记为同一请求的已完成别名。

        只处理无请求体的 GET/HEAD。目标请求保留原请求的方法、头、类型和渲染语义；
        URL 仅做既有的语法规范化，不合并 ``www``、其它子域、查询参数或路径。
        这样页面随后发现精确的最终 URL 时，frontier 不会再次抓取并重复交付。

        已在执行中的目标不改状态，避免并发请求仍运行时伪报完成。
        """
        if request.method.upper() not in {"GET", "HEAD"} or request.body:
            return False
        target_url = canonicalize_url(request.url, final_url)
        source_url = canonicalize_url(request.url, request.url)
        if target_url is None or target_url == source_url:
            return False

        alias_meta = {
            key: value
            for key, value in request.meta.items()
            if key != "_fingerprint_override"
        }
        alias_meta["_redirect_alias_of"] = request.fingerprint
        alias = CrawlRequest(
            url=target_url,
            method=request.method,
            headers=dict(request.headers),
            body=request.body,
            kind=request.kind,
            render=request.render,
            priority=request.priority,
            depth=request.depth,
            parent_url=request.parent_url,
            meta=alias_meta,
        )
        now = utcnow()
        values = (
            alias.fingerprint, alias.url, alias.method.upper(),
            json_text(redact_headers(alias.headers)), alias.body, alias.kind,
            int(alias.render), alias.priority, alias.depth, alias.parent_url,
            self._queue_meta(alias), "done", now, now,
        )
        with self._lock, self.conn:
            cursor = self.conn.execute(
                """
                INSERT INTO frontier(
                    fingerprint, url, method, headers_json, body, kind, render, priority,
                    depth, parent_url, meta_json, status, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(fingerprint) DO UPDATE SET
                    status='done', last_error=NULL, updated_at=excluded.updated_at
                WHERE frontier.status IN ('pending', 'failed', 'blocked')
                """,
                values,
            )
            return cursor.rowcount > 0

    @contextmanager
    def _claim_transaction(
        self, pagination: PaginationTurns | None,
    ) -> Iterator[tuple[dict[str, int], PaginationTurns | None]]:
        """Publish local fairness counters only after the entire claim succeeds."""
        with self._lock:
            recent: dict[str, int] = dict(getattr(self, "_claim_domain_recent", {}))
            turns = replace(pagination) if pagination is not None else None
            # A plain Connection context would also commit or roll back an
            # existing BEGIN. Let the host isolate this claim with a savepoint.
            with self.page_transaction() if self.conn.in_transaction else self.conn:
                yield recent, turns
            self._claim_domain_recent = recent
            if pagination is not None and turns is not None:
                pagination.since_next = turns.since_next

    def update_pending_priorities(self, changes: Sequence[tuple[int, float]]) -> int:
        """Re-score still-pending rows in place; claimed/done rows keep their rank."""
        if not changes:
            return 0
        now = utcnow()
        with self._lock, self.conn:
            cursor = self.conn.executemany(
                "UPDATE frontier SET priority=?, updated_at=? WHERE id=? AND status='pending'",
                [(priority, now, row_id) for row_id, priority in changes],
            )
            return max(0, cursor.rowcount)

    def claim(self, limit: int, strategy: str = "bfs", *,
              domain_capacity: Callable[[str], int] | None = None,
              domain_scope: Callable[[str], str] | None = None,
              worker: str | None = None, pagination: PaginationTurns | None = None,
              host_stable: bool = False,
              feedback: Callable[[], Sequence[tuple[str, str]]] | None = None,
              roles: frozenset[str] | set[str] | None = None) -> list[CrawlRequest]:
        """原子认领 pending 请求为 in_progress。

        仅在一次认领中同一 hostname 总是解析到同一域、同一域的可用容量一致时，
        调用方才可指定 ``host_stable=True`` 以复用桶头。默认按 URL 逐行评估回调。

        A-P3-10：认领只记录 ``claimed_at`` / ``worker`` 在途元数据，**不再递增
        ``attempts``**——attempts 是真实失败计数，仅在 :meth:`mark_failed` 时 +1；
        进程崩溃后 ``prepare_cycle`` 把在途项回 pending，重试额度不被重放扣减。
        """
        if pagination is not None and (strategy != "priority" or type(pagination.after) is not int
                                       or not 1 <= pagination.after <= 1000):
            raise ValueError("分页轮换需要 priority 策略和 1–1000 的整数间隔")
        allowed = None if roles is None else frozenset(str(item) for item in roles)
        if allowed is not None and not allowed:
            return []
        role_sql = ""
        if allowed is not None:
            names = sorted(allowed & {"seed", "pagination", "asset", "page", "other"})
            if not names:
                return []
            role_sql = " AND (" + ROLE_SQL + ") IN (" + ",".join("'" + item + "'" for item in names) + ")"
        order = self._CLAIM_ORDER.get(strategy)
        if order is None:
            order = self._CLAIM_ORDER["bfs"]
        claimed: list[sqlite3.Row] = []
        claimed_at = utcnow()
        with self._claim_transaction(pagination) as (recent, turns):
            claimed_by_domain: dict[str, int] = {}
            indexed = (host_stable is True and strategy != "random"
                       and domain_capacity is not None and domain_scope is not None)
            # A binding must not change between SELECT and UPDATE, including random order.
            if (indexed or self._browser_selection is not None) and not self.conn.in_transaction:
                self.conn.execute("BEGIN IMMEDIATE")
            if indexed:
                prepare_heads(self.conn, dfs=strategy == "dfs")
            elif domain_capacity is not None and domain_scope is not None:
                self.conn.create_function("claim_scope", 1, domain_scope)
                self.conn.create_function("claim_recent", 1, lambda url: recent.get(domain_scope(url), 0))
                self.conn.create_function("claim_available", 1, lambda url: max(0, domain_capacity(url) - claimed_by_domain.get(domain_scope(url), 0)))
            # S2.5.3：候选先 SELECT 排序，再用条件 UPDATE（WHERE status='pending'）原子认领；
            # 被并发进程抢走的行 UPDATE 影响 0 行，跳过重取，杜绝 SELECT→UPDATE 双重认领。
            next_unavailable = False
            while len(claimed) < limit:
                wanted = limit - len(claimed)
                due = (turns is not None and (turns.since_next >= turns.after or turns.prefer_next)
                       and not next_unavailable
                       and (allowed is None or "pagination" in allowed))
                if due:
                    wanted = 1
                elif turns is not None and not next_unavailable:
                    wanted = min(wanted, turns.after - turns.since_next)
                predicate = "status='pending'" + role_sql + (f" AND {_NEXT_SQL}" if due else "")
                pick_order = "id ASC" if due else order
                if indexed and domain_capacity is not None and domain_scope is not None:
                    ties = feedback() if strategy == "priority" and feedback is not None and not due else ()
                    with temporary_ties(self.conn, ties) if ties else nullcontext():
                        rows = claim_batch(
                            self.conn, dfs=strategy == "dfs", due=due, wanted=wanted,
                            domain_scope=domain_scope, domain_capacity=domain_capacity,
                            recent=recent, claimed_by_domain=claimed_by_domain, live=bool(ties),
                            roles=allowed,
                        )
                elif domain_capacity is not None and domain_scope is not None:
                    query = (f"WITH eligible AS (SELECT *,ROW_NUMBER() OVER(PARTITION BY claim_scope(url) ORDER BY {pick_order}) AS domain_rank "
                             f"FROM frontier WHERE {predicate}) SELECT * FROM eligible WHERE domain_rank<=claim_available(url) "
                             f"ORDER BY domain_rank,claim_recent(url),{pick_order} LIMIT ?")
                    rows = self.conn.execute(query, (wanted,)).fetchall()
                else:
                    query = f"SELECT * FROM frontier WHERE {predicate} ORDER BY {pick_order} LIMIT ?"
                    rows = self.conn.execute(query, (wanted,)).fetchall()
                if not rows and due:
                    # Capacities can only decrease within this atomic claim. Do
                    # not reserve/idle a slot for an undiscovered or blocked Next.
                    next_unavailable = True
                    continue
                if not rows:
                    break
                for row in rows:
                    cursor = self.conn.execute(
                        "UPDATE frontier SET status='in_progress', claimed_at=?, worker=?, updated_at=? "
                        "WHERE fingerprint=? AND status='pending'",
                        (claimed_at, worker, claimed_at, row["fingerprint"]),
                    )
                    if cursor.rowcount == 1:
                        if domain_scope is not None:
                            scope = domain_scope(row["url"])
                            claimed_by_domain[scope] = claimed_by_domain.get(scope, 0) + 1
                            recent[scope] = max(recent.values(), default=0) + 1
                            if len(recent) > 1000:
                                oldest = min(recent, key=lambda key: recent[key])
                                del recent[oldest]
                        if turns is not None:
                            meta = json.loads(row["meta_json"])
                            if meta.get("_priority_next") or meta.get("_api_pagination_generated"):
                                turns.since_next = turns.after if turns.prefer_next else 0
                            elif row["depth"] > 0:
                                turns.since_next = min(turns.after, turns.since_next + 1)
                        claimed.append(row)
                        if len(claimed) >= limit:
                            break
            # Fresh seeds may legitimately replace a binding. Validate only actual
            # winners, including late pagination windows, before committing any of them.
            if self._browser_selection is not None:
                require_selection((row for row in claimed if row["render"]), self._browser_selection)
            return [self._claimed_request(row) for row in claimed]

    @classmethod
    def _claimed_request(cls, row: sqlite3.Row) -> CrawlRequest:
        """认领出去的请求：**身份取自 frontier 行**，不重算。

        入队落盘的头是脱敏过的（`redact_headers` 会删掉 authorization / cookie /
        ``*-api-key`` 并改写值里的 userinfo 与敏感 query），用它们重算指纹必然与
        行里的 fingerprint 分叉。分叉的后果全部静默：`mark_done` 影响 0 行 ⇒ 行永远
        停在 in_progress ⇒ `prepare_cycle` 每轮把它拉回 pending（每次 resume 重抓
        整站，而运行仍报 succeeded）；`mark_failed` 查不到行 ⇒ 重试预算恒不扣减。

        因此认领时把行身份钉在请求对象上（`CrawlRequest._fingerprint_pin`，
        **不在 meta 里** —— meta 会被发现出的子请求整体继承，钉在 meta 上会让子请求
        全部塌成父请求的指纹）。指纹算法本身不变：既有库里的 fingerprint 全部仍然有效，
        无需任何数据迁移。
        """
        request = cls._row_to_request(row)
        # retry_discovery also uses _row_to_request to rewrite persisted metadata.
        # Strip only when handing the request to callbacks and the fetcher.
        request.meta.pop(BROWSER_SELECTION_KEY, None)
        return request.pin_fingerprint(str(row["fingerprint"]))

    @staticmethod
    def _row_to_request(row: sqlite3.Row) -> CrawlRequest:
        return CrawlRequest(
            url=row["url"], method=row["method"], headers=json.loads(row["headers_json"]),
            body=row["body"], kind=row["kind"], render=bool(row["render"]),
            priority=float(row["priority"]), depth=int(row["depth"]),
            parent_url=row["parent_url"], meta=json.loads(row["meta_json"]),
        )

    def mark_done(self, fingerprint: str, *, status: str = "done", error: str | None = None) -> int:
        """把一个 frontier 行置为终态；返回**实际影响行数**（0 = 没有这一行）。

        返回值是给调用方与守卫用的判据：0 意味着「终态没落库」，此前它完全静默。
        """
        with self._lock, self.conn:
            cursor = self.conn.execute(
                "UPDATE frontier SET status=?, last_error=?, updated_at=? WHERE fingerprint=?",
                (status, error, utcnow(), fingerprint),
            )
            affected = cursor.rowcount
        if affected != 1:
            # 行不存在（或指纹对不上）时终态会静默丢失：请求会停在 in_progress，
            # 下一轮 prepare_cycle 把它拉回 pending —— 表现为「每次 resume 重抓整站」。
            LOGGER.warning(
                "终态未落库：frontier 没有指纹为 %s 的行（status=%s）", fingerprint, status
            )
        return affected

    def mark_failed(self, request: CrawlRequest, exc: Exception, max_attempts: int, retryable: bool = True) -> int:
        """记录一次真实失败并递增 ``attempts``（A-P3-10：仅失败时扣重试额度）。

        重试预算保持历史口径：``max_attempts`` = 最多尝试次数，允许 ``max_attempts - 1``
        次重试。认领不扣额度，崩溃重放（``prepare_cycle``）不经过本方法，因此不消耗
        重试额度。超过预算置终态 ``failed``，否则回 ``pending`` 等待下一轮认领。

        返回**实际影响行数**（0 = frontier 里没有这个指纹的行）。
        此前这一路完全静默：查不到行 ⇒ ``retry`` 恒 False ⇒ per-URL 重试预算悄悄失效，
        失败记录也无处可查。
        """
        with self._lock, self.conn:
            row = self.conn.execute("SELECT attempts, meta_json FROM frontier WHERE fingerprint=?", (request.fingerprint,)).fetchone()
            previous = int(row["attempts"]) if row else 0
            retry = bool(row and previous < max_attempts - 1 and retryable)
            meta = json.loads(row["meta_json"]) if row else {}
            meta.pop("_auth_failure", None)
            if isinstance(exc, SessionExpiredError):
                retry = False
                meta["_auth_failure"] = {"code": exc.code, "scope": exc.scope}
            cursor = self.conn.execute(
                "UPDATE frontier SET status=?, attempts=attempts+1, last_error=?, meta_json=?, updated_at=? WHERE fingerprint=?",
                ("pending" if retry else "failed", str(exc)[:4000], json_text(meta), utcnow(), request.fingerprint),
            )
            affected = cursor.rowcount
        if affected != 1:
            LOGGER.warning(
                "失败未落库：frontier 没有指纹为 %s 的行（%s）", request.fingerprint, exc
            )
        return affected

    def authentication_failures(self, scope: str) -> list[str]:
        with self._lock:
            return [str(row["fingerprint"]) for row in self.conn.execute(
                "SELECT fingerprint FROM frontier WHERE status='failed' "
                "AND json_extract(meta_json, '$._auth_failure.code')='session_expired' "
                "AND json_extract(meta_json, '$._auth_failure.scope')=? ORDER BY id", (scope,),
            )]

    def retry_authentication(self, fingerprints: Sequence[str], *, scope: str, generation: str) -> int:
        """Requeue exact authentication failures at most once per login generation."""
        for digest in (scope, generation, *fingerprints):
            if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
                raise ValueError("认证重试须提供明确的指纹、会话及登录代次摘要")
        total = 0
        with self._lock, self.conn:
            for fingerprint in dict.fromkeys(fingerprints):
                cursor = self.conn.execute(
                    "UPDATE frontier SET status='pending', attempts=0, last_error=NULL, updated_at=?, "
                    "meta_json=json_set(meta_json, '$._auth_retry_generation', ?) "
                    "WHERE fingerprint=? AND status='failed' "
                    "AND json_extract(meta_json, '$._auth_failure.code')='session_expired' "
                    "AND json_extract(meta_json, '$._auth_failure.scope')=? "
                    "AND COALESCE(json_extract(meta_json, '$._auth_retry_generation'), '') != ?",
                    (utcnow(), generation, fingerprint, scope, generation),
                )
                total += cursor.rowcount
        return total

    def pending_count(self) -> int:
        """S2.5.37：轻量单表 COUNT（走 idx_frontier_status 索引），
        替代 stats() 的五表全量聚合——高频循环内不再全表扫描。"""
        with self._lock:
            row = self.conn.execute(
                "SELECT COUNT(*) AS n FROM frontier WHERE status='pending'"
            ).fetchone()
            return int(row["n"])

    def queue_metrics(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Bounded snapshot of pending request storage and oldest wait.

        Bytes are the stored request columns (URL, redacted headers, body and
        metadata) for pending rows. They are a storage estimate, not process RSS,
        and never include record bodies or user content outside the frontier.
        """
        with self._lock:
            row = self.conn.execute(
                "SELECT COUNT(*) AS n, "
                "COALESCE(SUM(COALESCE(length(CAST(url AS BLOB)), 0) "
                "+ COALESCE(length(CAST(headers_json AS BLOB)), 0) "
                "+ COALESCE(length(CAST(meta_json AS BLOB)), 0)), 0) AS metadata_bytes, "
                "COALESCE(SUM(COALESCE(length(CAST(body AS BLOB)), 0)), 0) AS body_bytes, "
                "MIN(created_at) AS oldest_created_at "
                "FROM frontier WHERE status='pending'"
            ).fetchone()
            in_progress = self.conn.execute(
                "SELECT COUNT(*) AS n FROM frontier WHERE status='in_progress'"
            ).fetchone()
        current = now or datetime.now(UTC)
        if current.tzinfo is None:
            current = current.replace(tzinfo=UTC)
        oldest_created_at = row["oldest_created_at"]
        oldest_at = parse_iso_utc(oldest_created_at) if oldest_created_at else None
        if oldest_at is not None and oldest_at.tzinfo is None:
            oldest_at = oldest_at.replace(tzinfo=UTC)
        oldest_seconds = max(0.0, (current - oldest_at).total_seconds()) if oldest_at is not None else None
        metadata_bytes = int(row["metadata_bytes"] or 0)
        body_bytes = int(row["body_bytes"] or 0)
        return {
            "pending_tasks": int(row["n"] or 0),
            "in_progress_tasks": int(in_progress["n"] or 0),
            "pending_metadata_bytes": metadata_bytes,
            "pending_body_bytes": body_bytes,
            "pending_bytes": metadata_bytes + body_bytes,
            "oldest_pending_seconds": round(oldest_seconds, 6) if oldest_seconds is not None else None,
        }

    def pending_role_counts(self) -> dict[str, int]:
        """Pending frontier rows grouped by the submission role vocabulary."""
        with self._lock:
            rows = self.conn.execute(
                f"SELECT ({ROLE_SQL}) AS role, COUNT(*) AS n FROM frontier "
                "WHERE status='pending' GROUP BY 1"
            ).fetchall()
            return {str(row["role"]): int(row["n"]) for row in rows}
