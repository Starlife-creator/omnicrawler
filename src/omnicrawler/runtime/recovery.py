from __future__ import annotations

import hashlib
import json
import re
import secrets
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from ..core.config import AppConfig, load_config
from ..core.models import CrawlRequest
from ..core.utils import utcnow
from ..fetching import session_crypto
from ..fetching.authentication import session_scope
from ..fetching.profile_registry import ProfileRegistry
from ..fetching.session import get_cookie_session, invalidate_cookie_sessions
from ..fetching.session_bridge import select_bridgeable_cookies
from ..fetching.session_lease import session_lease
from ..fetching.session_state import context_key_for_request, require_session_state_path
from ..pipeline_ops.browser_selection import (
    require_resume_selection,
    require_retry_selection,
    selection_binding,
)
from ..pipeline_ops.local_seed_admission import INCOMPLETE_ADMISSION, require_complete_local_admission
from ..pipeline_ops.record_batch_delivery import (
    BATCH_RECOVERY_GUIDANCE,
    batch_needs_fresh_run,
    require_partial_recovery_allowed,
)
from ..services.verified_delivery import pending_delivery_custody, require_no_pending_delivery_custody
from ..state import StateStore
from ..state.browser_selection import (
    BROWSER_SELECTION_KEY,
    NO_BROWSER_SELECTION,
    SELECTION_ISSUES,
    require_selection,
    selection_issue,
)


class RecoveryCenter:
    """Safe, scriptable recovery operations shared by CLI and future desktop UI."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.database = config.workspace / "state.sqlite3"

    def overview(self) -> dict[str, Any]:
        if not self.database.is_file():
            return {
                "status": "not_started",
                "database": str(self.database),
                "actions": self.actions(),
                "action_previews": self._empty_previews(),
                "recommended_action": "start_new",
            }
        with StateStore(self.database) as state:
            totals = state.stats()
            previews = self._action_previews(state, totals)
            latest = state.latest_run()
            admission = state.latest_local_seed_admission()
            incomplete_admission = admission is not None and admission[0] != "succeeded"
            fresh_only = incomplete_admission or batch_needs_fresh_run(self.config, state)
            if fresh_only:
                guidance = INCOMPLETE_ADMISSION if incomplete_admission else BATCH_RECOVERY_GUIDANCE
                for action in ("continue", "retry-failed"):
                    previews[action].update(available=False, effect=guidance)
            elif previews["continue"]["available"] or previews["retry-failed"]["available"]:
                # This is advice, never a reusable grant. Mutating paths check
                # again under the workspace lease, including any narrower retry.
                expected = selection_binding(self.config)
                for action in ("continue", "retry-failed"):
                    if not previews[action]["available"]:
                        continue
                    try:
                        if action == "continue":
                            require_resume_selection(state, expected)
                        else:
                            require_retry_selection(state, expected, None, None)
                    except ValueError as exc:
                        if str(exc) not in SELECTION_ISSUES:
                            raise
                        previews[action].update(available=False, effect=str(exc))
            pending = pending_delivery_custody(self.config)
            if pending is not None:
                previews["continue"].update(available=False, effect=pending.guidance(), run_id=pending.run_id)
            result: dict[str, Any] = {
                "status": "ready",
                "database": str(self.database),
                "latest_run": latest,
                "totals": totals,
                "coverage": state.discovery_coverage(latest["run_id"], limit=20) if latest else None,
                "actions": self.actions(),
                "action_previews": previews,
                "recommended_action": (
                    "inspect_logs" if pending is not None
                    else "start_new" if fresh_only else self._recommended_action(previews)
                ),
            }
            # The separate observations can disagree. An absent fact is not clearance.
            if (pending is not None and latest is not None and latest.get("run_id") == pending.run_id
                    and latest.get("status") in ("running", "retrying")
                    and "finished_at" in latest and latest["finished_at"] is None):
                result["publication_custody"] = "observed_terminal_unconfirmed"
            return result

    @staticmethod
    def actions() -> list[str]:
        return ["continue", "retry-failed", "retry-discovery", "relogin", "reprocess", "rollback-config"]

    @staticmethod
    def _empty_previews() -> dict[str, dict[str, Any]]:
        return {
            "continue": {
                "available": False,
                "affected": {"runs": 0, "frontier_requests": 0},
                "effect": "没有断点数据库；此操作不会创建或删除结果。",
            },
            "retry-failed": {
                "available": False,
                "affected": {"failed_requests": 0},
                "effect": "没有断点数据库；此操作不会创建或删除结果。",
            },
            "retry-discovery": {
                "available": False, "affected": {"discovery_gaps": 0},
                "effect": "先读取发现清单并明确选择父页面，再按当前规则重新发现；不会放行被策略拒绝的地址。",
            },
            "relogin": {
                "available": False,
                "affected": {"session_files": 0},
                "effect": "没有持久化登录会话可隔离。",
            },
            "reprocess": {
                "available": False,
                "affected": {"records": 0, "artifacts": 0},
                "effect": "没有断点数据库；无法从已有原始档案重处理。",
            },
            "rollback-config": {
                "available": True,
                "affected": {"config_files": 1},
                "effect": "需要提供已验证的配置备份；当前配置会先被保留为时间戳副本。",
            },
        }

    def _action_previews(self, state: StateStore, totals: dict[str, Any]) -> dict[str, dict[str, Any]]:
        frontier = totals.get("frontier", {})
        in_progress = int(frontier.get("in_progress", 0))
        failed = int(frontier.get("failed", 0))
        pending = int(frontier.get("pending", 0))
        incomplete_runs = state.incomplete_runs()
        latest = state.latest_run()
        discovery_gaps = state.discovery_coverage(latest["run_id"], limit=1)["known_discovery_gaps"] if latest else 0
        sessions = self.config.workspace / "sessions"
        session_files = [path for path in sessions.iterdir() if path.is_file()] if sessions.is_dir() else []
        return {
            "continue": {
                # 2026-09-11：`pending` 也算「可继续」。取消/停止是**正常终态**，
                # 但往往留下大量待处理请求；此前只看「中断中的运行 + 处理中请求」，
                # 于是取消后的任务被判为「无可继续」，recommended_action 会去推荐
                # 别的动作（如 reprocess）——把用户引到错误的操作上。
                "available": bool(incomplete_runs or in_progress or pending),
                "affected": {
                    "runs": len(incomplete_runs),
                    "frontier_requests": in_progress,
                    "pending_requests": pending,
                    "run_ids": [str(row["run_id"]) for row in incomplete_runs[:20]],
                },
                "effect": (
                    "仅限工作区空闲时：将中断中的运行标记为可恢复、把处理中请求安全退回待处理；"
                    "若仍有待处理请求，可用 resume 继续。"
                    "已完成记录、原始档案和导出不会被删除。"
                ),
            },
            "retry-failed": {
                "available": bool(failed),
                "affected": {"failed_requests": failed},
                "effect": "只把失败请求放回待处理并清除其错误计数；不会重置已完成请求或删除输出。",
            },
            "retry-discovery": {
                "available": bool(discovery_gaps),
                "affected": {"discovery_gaps": discovery_gaps},
                "effect": "先读取发现清单并选择父请求；调整任务规则后重访，范围、robots 与预算仍生效。",
            },
            "relogin": {
                "available": bool(session_files),
                "affected": {"session_files": len(session_files)},
                "effect": "把现有会话移动到任务内隔离目录；下次运行要求重新登录，可手工恢复隔离文件。",
            },
            "reprocess": {
                "available": bool(totals.get("records") or totals.get("artifacts")),
                "affected": {"records": int(totals.get("records", 0)), "artifacts": int(totals.get("artifacts", 0))},
                "effect": "从本地原始档案重跑提取、质量检查和导出，不重新下载网页。",
            },
            "rollback-config": {
                "available": True,
                "affected": {"config_files": 1},
                "effect": "需要提供已验证的配置备份；当前配置会先被保留为时间戳副本。",
            },
        }

    @staticmethod
    def _recommended_action(previews: dict[str, dict[str, Any]]) -> str:
        for action in ("continue", "retry-failed", "relogin", "reprocess"):
            if previews[action]["available"]:
                return action
        return "inspect_logs"

    def _require_ordinary_queue(self) -> None:
        from ..core.native_sse_policy import native_sse_response_policy
        from ..pipeline.ordered_sse import check_existing_subscription

        policy = native_sse_response_policy(self.config)
        if policy is not None and policy.identity is not None:
            raise ValueError("ordered SSE does not use ordinary queue recovery")
        check_existing_subscription(self.config)  # Refuse even if its persisted workspace now uses another config.

    @contextmanager
    def _ordinary_state(self):
        self._require_ordinary_queue()
        with StateStore(self.database) as state:
            yield state

    def continue_incomplete(self, *, run_id: str | None = None) -> dict[str, Any]:
        if run_id is not None:
            from ..services.verified_delivery import recover_local_terminal

            root = self.config.workspace.resolve()
            with session_lease(root):
                # Explicit original-key terminal confirmation owns its locked,
                # immutable snapshot. Opening the ordinary SQLite read path here
                # would touch WAL/SHM sidecars before that proof is made.
                status = recover_local_terminal(self.config, run_id)
            return {"status": status, "run_id": run_id, "recovered_runs": []}
        if not self.database.is_file():
            return {"recovered_runs": [], "message": "没有可恢复的运行；可直接启动新任务。"}
        # A persisted running/paused row is not evidence of a crash. Take the
        # pipeline's own process lease before opening the DB or requeuing work.
        # Actual resume starts a new run and resets its controls; preparing a
        # queue must never clear a user's pause/stop request.
        with session_lease(self.config.workspace), self._ordinary_state() as state:
            require_complete_local_admission(state)
            require_partial_recovery_allowed(self.config, state)
            require_resume_selection(state, selection_binding(self.config))
            require_no_pending_delivery_custody(self.config)
            recovered = state.recover_incomplete_runs()
        return {"recovered_runs": recovered, "next_command": f"omnicrawler resume -c {self.config.path}"}

    def retry_failed(self, limit: int | None = None, *, fingerprints: list[str] | None = None) -> dict[str, Any]:
        if fingerprints is not None and limit is not None:
            raise ValueError("明确选择指纹时不能同时使用 limit")
        if not self.database.is_file():
            return {"retried": 0, "message": "没有断点数据库。"}
        # Decide eligibility while holding the same workspace lease as the
        # queue mutation, including bulk (not only explicitly selected) retries.
        with session_lease(self.config.workspace), self._ordinary_state() as state:
            require_complete_local_admission(state)
            require_partial_recovery_allowed(self.config, state)
            with state.record_stage_transaction():
                require_retry_selection(state, selection_binding(self.config), limit, fingerprints)
                if fingerprints is not None:
                    count = state.retry_failed_selected(fingerprints)
                    return {"retried": count, "selected": len(set(fingerprints)),
                            "next_command": f"omnicrawler resume -c {self.config.path}",
                            "authentication": "session_expired requires verified login recovery"}
                count = state.retry_failed(limit)
        return {"retried": count, "next_command": f"omnicrawler resume -c {self.config.path}"}

    def failed_requests(self, limit: int = 100, *, offset: int = 0) -> dict[str, Any]:
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("失败列表 limit 需要 1–1000")
        if type(offset) is not int or offset < 0:
            raise ValueError("失败列表 offset 必须是非负整数")
        rows = []
        fresh_only = False
        if self.database.is_file():
            with StateStore(self.database) as state:
                fresh_only = batch_needs_fresh_run(self.config, state)
                # One SQLite snapshot for the count and the ordered page. The LEFT JOIN
                # keeps the real total even when the requested page is past the end.
                # Offsets above SQLite's largest integer are necessarily past that end.
                rows = state.rows("""
                    SELECT counts.total, page.* FROM
                        (SELECT COUNT(*) AS total FROM frontier WHERE status='failed') AS counts
                    LEFT JOIN (
                        SELECT id, fingerprint, url, kind, attempts, last_error, meta_json, worker, updated_at, render FROM frontier
                        WHERE status='failed' ORDER BY id LIMIT ? OFFSET ?
                    ) AS page ON 1 ORDER BY page.id
                """, (limit, min(offset, 2**63 - 1)))
                if not fresh_only:
                    from .pagination_position import locate_failed_pages

                    locate_failed_pages(self.config, state, rows)
        total = int(rows[0]["total"]) if rows else 0
        failures = []
        expected = selection_binding(self.config) if any(row["render"] for row in rows) else None
        for row in rows:
            if row["id"] is None:
                continue
            parts = urlsplit(str(row["url"]))
            # Diagnostics carry no query credentials, userinfo or raw exception text.
            display_url = urlunsplit((parts.scheme, parts.hostname or "", parts.path, "", ""))
            try:
                meta = json.loads(row["meta_json"] or "{}")
            except (TypeError, ValueError, RecursionError):
                meta = None
            auth = meta.get("_auth_failure", {}) if isinstance(meta, dict) else {}
            expired = isinstance(auth, dict) and auth.get("code") == "session_expired"
            match = re.search(r"HTTP(?: Error)?[ :]+(\d{3})", str(row["last_error"] or ""))
            reason = "session_expired" if expired else "HTTP_" + match[1] if match else "request_failed"
            failures.append({"fingerprint": row["fingerprint"], "url": display_url, "kind": row["kind"],
                             "attempts": row["attempts"], "reason": reason,
                             "next_action": ("verified_login_recovery" if expired else
                                             "repair_inputs_then_run_all" if fresh_only else "review_then_select_retry")})
            if not expired and not fresh_only and row["render"] and expected is not None:
                issue = selection_issue(meta, expected)
                if issue:
                    failures[-1].update(next_action="review_browser_selection", selection_issue=issue)
            if "pagination_position" in row:
                failures[-1]["pagination_position"] = row["pagination_position"]
        end = offset + len(failures)
        return {"failures": failures, "total": total, "offset": offset, "limit": limit,
                "truncated": end < total, "next_offset": end if end < total else None}

    def coverage(
        self, limit: int = 100, *, offset: int = 0, run_id: str | None = None,
        independent_lists: tuple[int, int] | None = None,
        check_all: tuple[int, int] | None = None,
        fewer_listed: tuple[int, int] | None = None,
    ) -> dict[str, Any]:
        if fewer_listed is not None and (
            check_all is not None or independent_lists is not None or not run_id
            or any(type(pos) is not int for pos in fewer_listed)
            or sorted(fewer_listed) != [1, 2] or not self.database.is_file()
        ):
            raise ValueError("比较名册需要原运行和单独指定的名册与观察序号")
        if check_all is not None and (
            independent_lists is not None or not run_id or any(type(pos) is not int for pos in check_all)
            or sorted(check_all) != [1, 2] or not self.database.is_file()
        ):
            raise ValueError("核对全称命题需要原运行和单独指定的命题与检查记录序号")
        if independent_lists is not None and (
            not run_id or any(type(pos) is not int for pos in independent_lists)
            or sorted(independent_lists) != [1, 2] or not self.database.is_file()
        ):
            raise ValueError("清单对照需要原运行和明确的主、旁两份清单序号")
        if type(limit) is not int or not 1 <= limit <= 1000 or type(offset) is not int or offset < 0:
            raise ValueError("coverage limit must be 1..1000 and offset must be nonnegative")
        if not self.database.is_file():
            return {"status": "not_started", "site_coverage": "unknown", "gap_paths": []}
        with StateStore(self.database) as state:
            latest = state.latest_run()
            selected = run_id or (latest["run_id"] if latest else None)
            if selected is None:
                return {"status": "not_started", "site_coverage": "unknown", "gap_paths": []}
            if independent_lists is None and check_all is None and fewer_listed is None:
                return state.discovery_coverage(selected, limit=limit, offset=offset)

            with state.conn:
                state.conn.execute("BEGIN")
                report = state.discovery_coverage(selected, limit=limit, offset=offset)
                if fewer_listed is not None:
                    from ..services.listed_comparison import compare_listed

                    report["listed_comparison"] = compare_listed(self.config, state.conn, selected, fewer_listed)
                elif check_all is not None:
                    from ..services.proposition_evidence import check_all as review_claims

                    report["proposition_check"] = review_claims(self.config, state.conn, selected, check_all)
                elif independent_lists is not None:
                    from ..services.group_evidence import compare_lists

                    report["group_check"] = compare_lists(self.config, state.conn, selected, independent_lists)
                return report

    def retry_discovery(self, fingerprints: list[str], *, run_id: str | None = None) -> dict[str, Any]:
        """Revisit explicitly selected GET parents; current policy is enforced again on resume."""
        from ..security.policy import ScopePolicy

        if (not fingerprints or len(fingerprints) > 100
                or not all(isinstance(item, str) and item for item in fingerprints)
                or len(set(fingerprints)) != len(fingerprints)):
            raise ValueError("retry-discovery requires 1..100 distinct parent fingerprints")
        if not self.database.is_file():
            raise ValueError("No discovery database")
        with session_lease(self.config.workspace), self._ordinary_state() as state:
            state.conn.execute("BEGIN IMMEDIATE")
            latest = state.latest_run()
            selected = run_id or (latest["run_id"] if latest else None)
            if selected is None:
                raise ValueError("No discovery run")
            state._require_run_id(selected)
            policy = ScopePolicy(self.config)
            expected = selection_binding(self.config)
            requests = []
            for fingerprint in fingerprints:
                receipt = state._discovery_gap_receipt(selected, fingerprint)
                row = state.conn.execute("SELECT * FROM frontier WHERE fingerprint=?", (fingerprint,)).fetchone()
                if receipt is None or row is None:
                    raise ValueError("Selected parent has no recorded discovery gap")
                # The current row and the chosen run must agree. A matching
                # fingerprint alone proves neither rendering nor the old selection.
                selection = expected if row["render"] else NO_BROWSER_SELECTION
                require_selection((row,), selection)
                request = state._row_to_request(row)
                # Even an explicit "none" on a fresh seed must not vouch for lost
                # evidence from an older run. Only legacy rows inherit that exception.
                require_selection((receipt,), selection, allow_legacy=BROWSER_SELECTION_KEY not in request.meta)
                if request.fingerprint != fingerprint:
                    raise ValueError("Discovery parent identity cannot be restored from redacted headers; rebuild the entry from current configuration")
                if request.method != "GET" or request.body is not None or request.kind == "asset":
                    raise ValueError("Discovery retry requires a GET page without a request body")
                if row['status'] == 'in_progress':
                    raise ValueError("Discovery parent is currently in progress")
                allowed, reason = policy.allowed(request.url, request.meta.get('root_url'))
                if not allowed:
                    raise ValueError("Discovery parent is outside current scope: " + reason)
                if request.depth >= int(self.config.section('crawl').get('max_depth', 3)):
                    raise ValueError("Increase crawl.max_depth before retrying this discovery parent")
                request.meta['rediscover'] = True
                requests.append(request)
            with state._lock, state.conn:
                for request in requests:
                    state.conn.execute(
                        "UPDATE frontier SET status='pending', attempts=0, last_error=NULL, meta_json=?, updated_at=? WHERE fingerprint=?",
                        (json.dumps(request.meta, ensure_ascii=False), utcnow(), request.fingerprint),
                    )
                state.conn.execute(
                    "INSERT INTO audit_events(action, run_id, actor, details_json, created_at) VALUES(?,?,?,?,?)",
                    ('retry_discovery', selected, 'local-user', json.dumps({'parents': fingerprints}), utcnow()),
                )
        return {"status": "queued", "parents": fingerprints, "run_id": selected, "queued": len(requests),
                "next_action": "run --resume", "records_preserved": True,
                "effect": "Re-fetch selected parents and rediscover under current depth, scope, robots and budgets."}

    def reset_login(self) -> dict[str, Any]:
        with session_lease(self.config.workspace):
            self._require_ordinary_queue()
            invalidate_cookie_sessions(self.config.workspace)
            return self._reset_login_stopped()

    def retry_after_login(self, snapshot: Path, *, hosts: tuple[str, ...]) -> dict[str, Any]:
        """Restore only matching authentication failures after a persisted login.

        The snapshot is verified locally and bound to this workspace. Reusing the
        same snapshot cannot repeatedly retry a still-failing authentication check.
        The caller selects browser-only or HTTP bridging before invoking this step.
        """
        with session_lease(self.config.workspace):
            self._require_ordinary_queue()
            root = (self.config.workspace / "sessions").resolve()
            snapshot = snapshot.resolve()
            if snapshot.parent != root or not snapshot.name.endswith(".playwright.json"):
                raise ValueError("登录快照须来自当前工作区会话目录")
            expected = require_session_state_path(self.config, context_key_for_request(self.config, CrawlRequest("https://example.invalid/")))
            if snapshot != expected.resolve():
                raise ValueError("登录快照账号或代理身份与当前任务不一致")
            captured = session_crypto.load_storage_state(snapshot)
            if not isinstance(captured, dict) or not captured.get("cookies"):
                raise ValueError("登录快照缺少 Cookie，不能据此恢复认证失败")
            generation = hashlib.sha256(snapshot.read_bytes()).hexdigest()
            invalidate_cookie_sessions(self.config.workspace)
            if not self.database.is_file():
                return {"retried": 0, "generation": generation}
            count = 0
            expired_hosts: list[str] = []
            with StateStore(self.database) as state:
                for host in dict.fromkeys(hosts):
                    matched, _foreign = select_bridgeable_cookies(captured["cookies"], hosts=[host])
                    if matched and all(cookie.is_expired() for cookie in matched):
                        expired_hosts.append(host)
                        continue
                    if not matched:
                        continue
                    scope = session_scope(self.config, CrawlRequest(f"https://{host}/"))
                    count += state.retry_authentication(state.authentication_failures(scope), scope=scope, generation=generation)
            return {"retried": count, "generation": generation,
                    "expired_cookie_hosts": expired_hosts, "requires_login": bool(expired_hosts),
                    "verification": "local_cookie_metadata_only; server authentication is checked during resume",
                    "next_command": f"omnicrawler resume -c {self.config.path}"}

    def _reset_login_stopped(self) -> dict[str, Any]:
        sessions = (self.config.workspace / "sessions").resolve()
        workspace = self.config.workspace.resolve()
        if sessions.parent != workspace:
            raise ValueError("会话目录不在任务工作区内")
        files = [path for path in sessions.iterdir() if path.is_file()] if sessions.is_dir() else []
        if not files:
            return {"moved": 0, "quarantine": None, "message": "没有持久化登录会话。"}
        stamp = utcnow().replace(":", "-").replace("+", "_")
        # S2.5.20：同秒两次 reset 不再 FileExistsError——随机后缀 + exist_ok
        stamp += f"-{secrets.token_hex(3)}"
        quarantine = self.config.workspace / "recovery" / f"sessions-{stamp}"
        quarantine.mkdir(parents=True, exist_ok=True)
        for path in files:
            shutil.move(str(path), str(quarantine / path.name))
        return {
            "moved": len(files),
            "quarantine": str(quarantine),
            "message": "旧会话已隔离；下次运行会重新登录，可从隔离目录恢复。",
        }

    def logout_current_session(self) -> dict[str, Any]:
        """Clear this task's active local login state, retaining reversible quarantine."""
        with session_lease(self.config.workspace):
            self._require_ordinary_queue()
            workspace = self.config.workspace.resolve()
            request = CrawlRequest("https://example.invalid/")
            snapshot = require_session_state_path(self.config, context_key_for_request(self.config, request))
            http_path = get_cookie_session(self.config).path
            account = str(self.config.section("session").get("name", "default"))
            profiles_root = workspace / "browser_profiles"
            profiles = ProfileRegistry(profiles_root).list_all() if profiles_root.is_dir() else []
            paths = [snapshot, *([http_path] if http_path else [])]
            paths.extend(profile.root for profile in profiles if profile.scope.split("|")[1:2] == [account])
            paths = [path for path in paths if path.exists()]
            for path in paths:
                if workspace not in path.resolve().parents or path.is_symlink():
                    raise ValueError("登录资源超出当前工作区，拒绝清除")
            quarantine = workspace / "recovery" / f"logout-{secrets.token_hex(8)}"
            if workspace not in quarantine.resolve().parents:
                raise ValueError("登录隔离目录超出工作区")
            invalidate_cookie_sessions(workspace)
            moved: list[tuple[Path, Path]] = []
            try:
                for path in paths:
                    destination = quarantine / path.relative_to(workspace)
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    path.replace(destination)
                    moved.append((path, destination))
            except OSError:
                for original, destination in reversed(moved):
                    destination.replace(original)
                raise
            return {"moved": len(moved), "quarantine": str(quarantine) if moved else None,
                    "message": "本任务本地登录态已清除；隔离文件可恢复，目标站点在线会话未执行注销。"}

    def rollback_config(self, backup: Path) -> dict[str, Any]:
        backup = backup.expanduser().resolve()
        if not backup.is_file():
            raise FileNotFoundError(f"配置备份不存在: {backup}")
        current = self.config.path
        if backup.samefile(current):
            raise ValueError("配置备份不能是当前配置文件")
        # Relative dependencies belong to the destination project. Stage the
        # backup once so the exact file we validate is also the one published.
        with tempfile.TemporaryDirectory(prefix=".pending-rollback-", dir=current.parent) as pending:
            staged = Path(pending) / current.name
            shutil.copy2(backup, staged)
            load_config(current, yaml_text=staged.read_text(encoding="utf-8"))
            stamp = utcnow().replace(":", "-").replace("+", "_")
            preserved = current.with_name(f"{current.name}.before-rollback-{stamp}")
            shutil.copy2(current, preserved)
            staged.replace(current)
        return {
            "restored_from": str(backup),
            "config": str(current),
            "previous_config": str(preserved),
        }
