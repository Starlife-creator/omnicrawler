"""Fetch mixin: per-thread fetcher access, checked fetch and artifact storage."""

from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from urllib.parse import urlsplit

from ..core.artifact_kinds import CATEGORY_PDF, artifact_directory_key, classify_artifact
from ..core.errors import PermanentFetchError
from ..core.models import CrawlRequest, FetchResult
from ..core.utils import safe_filename
from ..fetching.authentication import check_authentication
from ..fetching.routing import BrowserDecision, browser_decision
from ..plugins.plugin_advice import choose_fetch_advice
from ..plugins.plugin_runtime import prepare_request
from ..runtime.run_control import generation_stopped
from ._mixin_base import _PipelineBase

LOGGER = logging.getLogger("omnicrawler")


class _PipelineFetch(_PipelineBase):
    _drain_retired: bool

    def _thread_fetcher(self, name: str):
        built_in = name in {"http", "browser", "httpx_async"}
        if name == "browser":
            with self._shared_fetchers_lock:
                if name not in self._shared_fetchers:
                    self._shared_fetchers[name] = self.registry.fetchers[name](
                        self.config, self.limiter, self.egress
                    )
                    if self.config.trial:
                        from ..fetching.browser_trial import TrialResources

                        self._shared_fetchers[name].trial_resources = TrialResources(
                            self.config, self.scope, self.robots, self.limiter, self.egress
                        )
                return self._shared_fetchers[name]
        fetchers = getattr(self._local, "fetchers", None)
        if fetchers is None:
            fetchers = self._local.fetchers = {}
        if name not in fetchers:
            factory = self.registry.fetchers[name]
            instance = (
                factory(self.config, self.limiter, self.egress)
                if built_in
                else factory(self.config, self.limiter)
            )
            fetchers[name] = instance
            # S2.5.45：登记线程局部 fetcher，Pipeline.close 统一回收防连接泄漏
            with self._all_fetchers_lock:
                self._all_fetchers.append(instance)
        return fetchers[name]

    def _fetch_checked(self, run_id: str, request: CrawlRequest, *, source_deadline: float | None = None) -> FetchResult:
        trace: list[dict] = []
        request.meta["_browser_action_trace"] = trace
        with self.state.observed_step(run_id, "fetch", request.fingerprint) as summary:
            try:
                result = (self._fetch_checked_impl(run_id, request, summary, source_deadline=source_deadline)
                          if source_deadline is not None else self._fetch_checked_impl(run_id, request, summary))
                summary.update(response_bytes=len(result.body), http_status=result.status)
                return result
            finally:
                request.meta.pop("_browser_action_trace", None)
                attempts = request.meta.pop("_fetch_attempts", None)
                if isinstance(attempts, int) and attempts > 0:
                    summary["attempts"] = attempts
                if "result" in locals():
                    result.request.meta.pop("_browser_action_trace", None)
                for ordinal, row in enumerate(trace, 1):
                    step_id = f"{request.fingerprint}:{ordinal}"
                    payload = {key: value for key, value in row.items() if key in {
                        "index", "attempt", "engine", "action", "started_at", "finished_at", "duration_seconds",
                        "status", "error_type", "omitted",
                    }}
                    payload.update(step_id="browser_action:" + step_id, parent_id="fetch:" + request.fingerprint)
                    self.state.save_checkpoint(run_id, "browser_action", "step:" + step_id,
                                               payload, status=row["status"])
                if summary.get("browser_egress_budget_blocked") is True and not self._fetch_generation_active(run_id):
                    summary.pop("browser_egress_budget_blocked", None)

    def _fetch_generation_active(self, run_id: str) -> bool:
        """Fail closed for this optional signal, not for existing fetched data."""
        if self._drain_retired:
            return False
        try:
            setup = self.state.checkpoint(run_id, "setup", "setup")
            proof = setup.get("payload") if setup and setup.get("status") == "succeeded" else None
            generation = proof.get("control_generation") if isinstance(proof, dict) else None
            return isinstance(generation, str) and not generation_stopped(self.run_control.read(), generation)
        except (json.JSONDecodeError, UnicodeError, OSError, RecursionError, RuntimeError, sqlite3.Error):
            return False

    def _fetch_checked_impl(self, run_id: str, request: CrawlRequest, observation: dict,
                            *, source_deadline: float | None = None) -> FetchResult:
        # === Stage: Fetch ===
        if self.config.trial and (request.method not in {"GET", "HEAD"} or request.body):
            raise PermissionError("只读试跑禁止发送带正文或有写入效果的请求")
        if self._auth_provider is not None:
            request = prepare_request(self._auth_provider, request)
        hook_results = self._emit("before_fetch", run_id=run_id, request=request)
        fetch_advice = choose_fetch_advice(hook_results)
        if self.config.section("source").get("local_files") is not None and self.config.source_kind == "file":
            from ..sources.local_files import fetch
            result = fetch(self.config, request)
            self.metrics.record_fetch(result, engine="local_file", escalated=False)
            self._emit("after_fetch", run_id=run_id, request=request, result=result, engine="local_file", escalated=False)
            return result
        root = request.meta.get("root_url")
        allowed, reason = self.scope.allowed(request.url, str(root) if root else None)
        if not allowed:
            raise PermissionError(reason)
        if not self.robots.allowed(request.url):
            raise PermissionError("robots.txt不允许抓取此地址，或robots检查失败且配置为fail-closed")
        # ★ 2026-12-04：站点声明的 `Crawl-delay` 落到限速器上。
        #   本仓一直只读 Allow/Disallow（"能不能抓"），**从没读过节奏**（"抓多快"）——
        #   而后者才是站点最容易因此封禁我们的那一项。
        #   只在 robots 已加载后读（上一次 allowed() 已保证），**不额外发请求**。
        _crawl_delay = getattr(self.robots, "crawl_delay_for", None)
        if callable(_crawl_delay):
            declared = _crawl_delay(request.url)
            if declared is not None:
                self.limiter.set_host_delay(request.url, declared)
                # ★ 钳制过的站点要能被查到：写进请求 meta，
                #   否则用户只会看到"变慢了"，无从解释。
                clamp_reader = getattr(self.robots, "crawl_delay_clamp_for", None)
                clamped = clamp_reader(request.url) if callable(clamp_reader) else None
                if clamped is not None:
                    request.meta["crawl_delay_clamped"] = {
                        "declared": clamped[0], "effective": clamped[1],
                    }
                    # ★ 2026-12-05：钳制事实还要**进指标**，否则 GUI 读不到。
                    #   request.meta 只活在这一次请求里；而「站点声明 3600 秒、
                    #   我们按 60 秒跑」是用户跑完最想知道的节奏问题之一。
                    #   消费方：gui/runner/run_summary.py 的「节奏」一行
                    #   （读 output/metrics.json 的 counters）。
                    origin = urlsplit(request.url)
                    self.metrics.increment(
                        "omnicrawler_crawl_delay_clamped_total",
                        origin=f"{origin.scheme}://{origin.netloc}",
                        declared=str(clamped[0]),
                        effective=str(clamped[1]),
                    )
        # Verified route coverage: only pinned groups switch transport; a later
        # failure revokes the group at the decision point below.
        if not self.config.trial and request.method.upper() == "GET" and request.body is None:
            from ..fetching.route_evidence import route_decision_for_request
            route_choice = route_decision_for_request(self.config, request)
            fallback_allowed = bool(self.config.section("http").get("auto_browser_fallback", True))
            browser_actions = self.config.section("browser").get("actions", [])
            interaction_required = bool(browser_actions)
            if (route_choice == "browser_required" or interaction_required) and not request.render and fallback_allowed:
                request = CrawlRequest(
                    url=request.url, method=request.method, headers=request.headers, body=request.body,
                    kind=request.kind, render=True, priority=request.priority, depth=request.depth,
                    parent_url=request.parent_url,
                    meta={**request.meta,
                          "_route_evidence": ("browser_required" if route_choice == "browser_required"
                                              else "interaction_requires_browser")},
                )
                self.metrics.increment("omnicrawler_browser_decisions_total",
                                       reason=("route_evidence_browser_required" if route_choice == "browser_required"
                                               else "interaction_requires_browser"), action="upgrade")
            elif route_choice == "http_equivalent" and request.render and not browser_actions:
                request = CrawlRequest(
                    url=request.url, method=request.method, headers=request.headers, body=request.body,
                    kind=request.kind, render=False, priority=request.priority, depth=request.depth,
                    parent_url=request.parent_url,
                    meta={**request.meta, "_route_evidence": "http_equivalent"},
                )
                self.metrics.increment("omnicrawler_browser_decisions_total",
                                       reason="route_evidence_http_equivalent", action="keep_http")
        updates = self.config.section("updates")
        field_proof = (bool(self.config.section("http").get("render_missing_fields"))
                       and self.config.section("http").get("auto_browser_fallback") is True
                       and not self.config.trial and not request.headers and not request.render)
        discovery_body = getattr(getattr(self, "source", None), "requires_discovery_body", None)
        requires_body = (request.meta.get("rediscover") is True or request.meta.get("_require_extraction_body") is True
                         or callable(discovery_body) and discovery_body(request))
        should_use_conditional = (
            not requires_body
            and not request.meta.get("_route_evidence")
            and
            request.method.upper() == "GET"
            and (
                (
                    updates.get("enabled", False)
                    and updates.get("use_conditional_requests", True)
                )
                or (
                    fetch_advice is not None
                    and fetch_advice["action"] == "conditional_revalidate"
                )
            )
            and not (
                fetch_advice is not None and fetch_advice["action"] == "force_fetch"
            )
        )
        if should_use_conditional:
            conditional = self.state.conditional_headers(request.url)
            if conditional:
                # FINAL-D8：条件头参与 fingerprint 摘要，重建后的请求指纹会与
                # frontier 认领时分叉。经 _fingerprint_override 钉住原指纹
                # （models.CrawlRequest.fingerprint 原生支持），保证 frontier 与
                # responses 两侧指纹同源，未来跨表 join 不漏配。
                request = CrawlRequest(
                    url=request.url, method=request.method,
                    headers={**conditional, **request.headers}, body=request.body,
                    kind=request.kind, render=request.render, priority=request.priority,
                    depth=request.depth, parent_url=request.parent_url,
                    meta={
                        **request.meta,
                        "_fingerprint_override": request.fingerprint,
                        "_plugin_fetch_advice": (
                            fetch_advice["action"] if fetch_advice is not None else "core-policy"
                        ),
                    },
                )
        http_engine = str(self.config.section("http").get("engine", "urllib")).lower()
        name = "browser" if request.render else ("httpx_async" if http_engine == "httpx_async" else "http")
        fetcher = self._thread_fetcher(name)
        public_get = False
        static_list = (self.config.source_kind == "static_html"
                       and bool(self.config.section("extract").get("processor_options")))
        if (self.config.source_kind == "rest" or static_list or field_proof) and not self.config.trial:
            from ..fetching.http_client import HTTPFetcher

            public_get = (type(fetcher) is HTTPFetcher and name == "http" and not fetcher.cookie_jar
                          and request.method == "GET" and (not request.headers or field_proof) and request.body is None
                          and self._auth_provider is None)
        native_poll_deadline = None
        if (source_deadline is not None and name == "http" and http_engine == "urllib"
                and request.method.upper() == "GET" and request.body is None):
            from ..fetching.http_client import HTTPFetcher

            if type(fetcher) is HTTPFetcher:
                native_poll_deadline = source_deadline
        shared_key = None
        if (name == "http" and source_deadline is None
                and not getattr(fetcher, "cookie_jar", None)):
            from ..fetching.shared_fetch import shared_fetch_key
            shared_key = shared_fetch_key(request, self.config, engine=name)
        if shared_key is not None:
            from ..fetching.shared_fetch import fetch_shared
            result = fetch_shared(
                shared_key, request, self.config, fetcher=fetcher,
                cancelled=lambda: bool(self.run_control.read().get("stop_requested")),
            )
            outcome = (result.meta.get("shared_fetch") or {}).get("outcome")
            self.metrics.increment("omnicrawler_shared_fetch_total",
                                   outcome=str(outcome), engine=name)
            if outcome == "hit":
                self.egress.record_shared_hit(request.url, len(result.body))
        else:
            result = (fetcher.fetch(request, source_deadline=native_poll_deadline)
                      if native_poll_deadline is not None else fetcher.fetch(request))
        check_authentication(self.config, result)
        if result.status == 304:
            if field_proof and public_get and (
                not request.headers or result.final_url != request.url
                or result.headers.get("etag") and result.headers["etag"] != request.headers.get("If-None-Match")
            ):
                raise PermanentFetchError("304 缺少匹配的条件请求，不能复用字段证据")
            self.metrics.record_fetch(result, engine=name, escalated=False)
            self._emit("after_fetch", run_id=run_id, request=request, result=result, engine=name)
            return result
        escalated = False
        decision = browser_decision(result)
        if request.meta.get("_route_evidence") == "http_equivalent" and decision.escalate:
            from ..fetching.route_evidence import invalidate_route_for_request
            invalidate_route_for_request(self.config, request, "http_route_needed_browser")
        fallback_enabled = bool(self.config.section("http").get("auto_browser_fallback", True))
        if (public_get and static_list and fallback_enabled and decision.code == "javascript_shell"
                and not fetcher.cookie_jar):
            from ._inert_collection import confirmed_inert_empty

            if confirmed_inert_empty(self.config, result, self.source, self.registry):
                decision = BrowserDecision(False, "confirmed_inert_empty")
        gap = None
        if (field_proof and public_get and decision.code == "static_content" and not fetcher.cookie_jar
                and self.config.section("http").get("auto_browser_fallback") is True):
            from ._field_render import probe

            gap = probe(self, result)
            if gap:
                if request.meta.get("_route_evidence") == "http_equivalent":
                    from ..fetching.route_evidence import invalidate_route_for_request
                    invalidate_route_for_request(self.config, request, "field_gap_under_http_evidence")
                decision = BrowserDecision(True, "required_field_gap", "已声明动态必填字段缺失")
        if name != "browser":
            self.metrics.increment(
                "omnicrawler_browser_decisions_total", reason=decision.code,
                action="upgrade" if decision.escalate and fallback_enabled else "keep_http",
            )
        if (
            name != "browser"
            and decision.escalate
            and fallback_enabled
        ):
            LOGGER.info("自动切换浏览器模式: %s (%s)", request.url, decision.reason)
            self.metrics.record_stage("http_before_browser", result.elapsed_seconds)
            self.metrics.increment("omnicrawler_http_before_browser_bytes_total", len(result.body), reason=decision.code)
            escalation_meta = {
                "escalated_from": name, "escalation_reason_code": decision.code,
                "http_before_browser_seconds": result.elapsed_seconds,
                "http_before_browser_bytes": len(result.body),
            }
            browser_request = CrawlRequest(
                url=request.url, method=request.method, headers=request.headers, body=request.body,
                kind=request.kind, render=True, priority=request.priority, depth=request.depth,
                parent_url=request.parent_url, meta={**request.meta, **escalation_meta},
            )
            if gap:
                from ._field_render import render

                with self.state.observed_step(run_id, "field_render", request.fingerprint,
                                              parent_id="fetch:" + request.fingerprint) as proof:
                    result = render(self, browser_request, result, gap)
                    proof.update(response_bytes=len(result.body), http_status=result.status, records=len(gap))
            else:
                fetcher = self._thread_fetcher("browser")
                result = fetcher.fetch(browser_request)
            result = result.with_meta_update(escalation_meta)
            check_authentication(self.config, result)
            name = "browser"
            escalated = True
        allowed, reason = self.scope.allowed(result.final_url, str(root) if root else None)
        if not allowed:
            raise PermissionError(f"重定向目标被拦截: {reason}")
        self.metrics.record_fetch(result, engine=name, escalated=escalated)
        # Report only the known HTTP status of the main document, not an API or
        # subresource response. Explicit authentication and final URL checks ran
        # above. Unknown (0) and conditional (304) retain their own semantics.
        if name == "browser" and 400 <= result.status <= 599:
            observation.update(response_bytes=len(result.body), http_status=result.status)
            # Rendered responses do not expose an authoritative Retry-After.
            # Preserve their single navigation rather than immediately issuing
            # new requests against an origin that may be rate limiting us.
            error = PermanentFetchError(f"Browser main document: HTTP {result.status}")
            error.http_status = result.status  # type: ignore[attr-defined]
            raise error
        if name == "browser" and result.meta.get("browser_egress_budget_blocked") is True:
            from ..fetching.browser_fetcher import BrowserFetcher

            if type(fetcher) is BrowserFetcher:
                observation["browser_egress_budget_blocked"] = True
        if (public_get and self.config.source_kind == "rest" and not escalated
                and result.final_url == request.url and not fetcher.cookie_jar):
            observation["builtin_http_get"] = True
        if request.meta.get("_route_evidence"):
            result = result.with_meta_update({"route_evidence": request.meta["_route_evidence"]})
        self._emit("after_fetch", run_id=run_id, request=request, result=result, engine=name, escalated=escalated)
        return result

    def _save_artifact(self, result: FetchResult) -> Path:
        # 格式判定是「由内容推断」的通用职责，收在 core/artifact_kinds 里（原则 3：
        # 不把格式特例写进编排层）；这里只负责按判定结果落盘。
        kind = classify_artifact(
            content_type=result.content_type,
            final_url=result.final_url,
            body=result.body,
        )
        category = kind.category
        content_type = kind.content_type
        name = safe_filename(result.final_url, content_type, result.headers.get("content-disposition", ""))
        if category == CATEGORY_PDF and not name.lower().endswith(".pdf"):
            name += ".pdf"
        named = Path(name)
        name = f"{named.stem}_{result.content_hash[:12]}{named.suffix}"
        stored = self.object_store.put(
            f"{artifact_directory_key(category)}/{name}",
            result.body,
            content_type=content_type,
        )
        if stored.local_path is None:
            raise RuntimeError("Desktop pipeline requires a local recovery copy for artifacts")
        return stored.local_path
