"""Optional AI provider routing with an OpenAI-compatible HTTP adapter.

The crawler never needs AI to fetch, deduplicate or detect byte/semantic changes.
Providers are opt-in enhancement services and secrets should be supplied through
the existing ``secret://`` resolver.
"""

from __future__ import annotations

import json
import math
import re
import socket
import ssl
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from threading import Event
from typing import Any
from urllib.parse import urlparse

from ..core.bounded_io import read_bounded
from ..core.config import DEFAULTS, AppConfig
from ..core.errors import AIPrivacyBlockedError, PolicyBlockedError, TaskStoppedError
from ..fetching.http_client import build_safe_opener
from ..fetching.retry import retry_after_seconds
from ..security.egress import EgressBroker
from .ai_accounting import AIRequestAccounting
from .ai_safety import AIBudget

# C5/C6/C7 配套常量：AI 请求对网络瞬断做指数退避重试（HTTP/解析错误不重试）
AI_RETRY_ATTEMPTS = 3
AI_RETRY_BASE_DELAY = 1.0

# HTTP 状态码 -> 中文处置建议（C6：透出响应体时附上可操作指引）
_STATUS_GUIDANCE: dict[int, str] = {
    400: "请求格式错误，请检查 messages / response_format 是否符合 OpenAI 规范。",
    401: "API 密钥无效或未授权，请检查 OMNICRAWL_AI_API_KEY。",
    403: "密钥无权限访问该模型或端点。",
    404: "端点不存在，请确认 base_url 指向 /chat/completions（或前缀正确）。",
    408: "服务端请求超时，可稍后重试。",
    429: "请求过于频繁（限流）。请降低并发或稍后重试；长期使用建议申请提额。",
    500: "服务端内部错误，可稍后重试。",
    502: "网关错误，可稍后重试。",
    503: "服务不可用，可稍后重试。",
    504: "网关超时，可稍后重试。",
}


# FINAL-S11：响应体是远端可控内容——base_url 配错指向回显端点时，Bearer/API key
# 可能被回显进错误消息并落入日志。嵌入前对常见凭据形态做脱敏。
_TOKEN_LIKE = (
    re.compile(r"sk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"Bearer\s+[A-Za-z0-9._\-]+", re.IGNORECASE),
    re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9._\-]+"),
)


def _scrub_token_like(text: str) -> str:
    for pattern in _TOKEN_LIKE:
        text = pattern.sub("[REDACTED]", text)
    return text


def _read_error_body(exc: urllib.error.HTTPError, api_key: str = "") -> str:
    """读取 HTTPError 响应体前 1KB，用于透出 429/余额/密钥 等详情（C6）。"""
    try:
        data = exc.read(1024)
    except Exception:
        return ""
    if not data:
        return ""
    text = data.decode("utf-8", errors="replace").strip()
    if len(api_key) >= 8:
        text = text.replace(api_key, "[REDACTED]")
    return _scrub_token_like(text)[:800]


def _format_http_error(name: str, exc: urllib.error.HTTPError, body: str) -> str:
    code = getattr(exc, "code", None)
    guidance = _STATUS_GUIDANCE.get(int(code) if isinstance(code, int) else 0, "请查看响应体定位原因。")
    snippet = f"\n响应体: {body}" if body else ""
    return f"AI provider {name} 返回 HTTP {code}。{guidance}{snippet}"


def _human_seconds(value: float) -> str:
    """把秒数渲染成用户能读的形态，**消掉浮点噪声与科学计数法**。

    为什么需要：`timeout` 来自 `min(self.timeout, self._remaining(deadline))`，
    而 `_remaining` 是 `deadline - time.monotonic()` —— 必然产出
    `0.30000000000000004` 这类值。实测（2026-11-24）它会原样进错误消息：

    ```
    请求超时（0.30000000000000004s）
    请求超时（1e-09s）
    ```

    用户看到十六位小数只会困惑。渲染规则：

    * < 1s → 保留两位小数（`0.30s`），极小值向下取到 `0.00s` 前先兜底为 `<0.01s`；
    * >= 1s → 整数秒（`60s`，不再是 `60.0s`）。
    """
    value = float(value)
    if value < 0.01:
        return "<0.01s"
    if value < 1:
        return f"{value:.2f}s"
    return f"{value:.0f}s"


def _format_network_error(name: str, exc: Exception, timeout: float) -> str:
    if isinstance(exc, socket.timeout):
        return (
            f"AI provider {name} 请求超时（{_human_seconds(timeout)}）。"
            "请检查网络或调大 AI 超时设置。"
        )
    if isinstance(exc, ssl.SSLError):
        return f"AI provider {name} SSL 握手失败：{exc}。请检查 base_url 是否使用 https 且证书有效。"
    if isinstance(exc, ConnectionError):
        return f"AI provider {name} 连接失败：{exc}。请检查 base_url 可达性与网络/代理。"
    return f"AI provider {name} 网络请求失败：{exc}。"


@dataclass(frozen=True, slots=True)
class AIResult:
    text: str
    provider: str
    model: str
    usage: dict[str, Any]
    raw: dict[str, Any]
    accounting: dict[str, Any] = field(default_factory=dict)


class DisabledProvider:
    name = "disabled"

    def generate(self, *_args: Any, **_kwargs: Any) -> AIResult:
        raise RuntimeError("AI 已关闭；请在「AI 服务中心」选择本地、云端或自定义服务")


class OpenAICompatibleProvider:
    single_attempt_only = False

    def __init__(
        self,
        name: str,
        config: dict[str, Any],
        *,
        app_config: AppConfig | None = None,
        egress: EgressBroker | None = None,
        budget: AIBudget | None = None,
        max_tokens: int | None = None,
        cancel_event: Event | None = None,
    ) -> None:
        self.name = name
        self.base_url = str(config.get("base_url", "")).rstrip("/")
        self.api_key = str(config.get("api_key", ""))
        self.model = str(config.get("model", ""))
        self.supports_json_schema = config.get("supports_json_schema", False)
        if type(self.supports_json_schema) is not bool:
            raise ValueError("supports_json_schema必须是布尔值")
        self.timeout = float(config.get("timeout_seconds", 60))
        self.total_timeout = float(config.get("total_timeout_seconds", self.timeout * AI_RETRY_ATTEMPTS + 3))
        if not all(math.isfinite(value) and value > 0 for value in (self.timeout, self.total_timeout)):
            raise ValueError("AI 超时和总截止时间必须是有限正数")
        self.cancel_event = cancel_event
        # C10：单次最大 token（UI "最大响应长度" 落点）；<=0 视为不限制
        self.max_tokens = int(max_tokens) if max_tokens and int(max_tokens) > 0 else None
        self.app_config = app_config
        self.egress = egress
        # C33：费用/次数上限默认无上限但保持计数；配置了上限后 consume 生效
        self.budget = budget or AIBudget()
        self.accounting = AIRequestAccounting(self.budget, config.get("pricing", {}))
        # C8：base_url 必须是合法 http(s) URL，提前失败给出清晰错误而非请求时诡异异常
        parsed = urlparse(self.base_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(
                f"AI provider {name} 的 base_url 必须是合法的 http(s) URL，收到: {self.base_url!r}"
            )
        if not self.model:
            raise ValueError(f"AI provider {name} 需要 base_url 和 model")

    @property
    def budget(self) -> AIBudget:
        return self._budget

    @budget.setter
    def budget(self, value: AIBudget) -> None:
        if not isinstance(value, AIBudget):
            raise TypeError("AI预算必须使用AIBudget")
        accounting = getattr(self, "accounting", None)
        if accounting is not None:
            previous = accounting.budget
            with previous._lock:
                if value is previous:
                    return
                if previous.requests or previous.logical_requests or previous._reservations:
                    raise ValueError("AI调用已开始，不能替换预算；请为新操作创建独立provider")
                accounting.budget = value
                self._budget = value
        else:
            self._budget = value

    def check_content_allowed(self, content_kind: str, what: str) -> None:
        """AI 外发隐私闸门（B05-019 接线）：未显式开启对应开关则拒发。

        调用方在构造 messages 前调用，content_kind 取 privacy 键
        （allow_page_text / allow_pdf_content / allow_screenshots / allow_cookies）。

        Raises:
            AIPrivacyBlockedError: privacy 开关未显式开启，或缺少 app_config 无法判定。
        """
        from ..core.ai_env import require_ai_privacy
        from ..core.errors import AIPrivacyBlockedError

        if self.app_config is None:
            raise AIPrivacyBlockedError(
                "AI provider 缺少 app_config，无法判定隐私策略；拒绝外发敏感内容。"
            )
        require_ai_privacy(self.app_config.workspace, content_kind=content_kind, what=what)

    def generate(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float = 0.0,
        response_format: dict[str, Any] | None = None,
        response_schema: dict[str, Any] | None = None,
        schema_name: str = "omnicrawler_output",
        schema_strict: bool = False,
    ) -> AIResult:
        if response_schema is not None and self.supports_json_schema:
            if response_format is not None:
                raise ValueError("response_schema与response_format不能同时指定")
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", schema_name):
                raise ValueError("无效的结构化响应schema名称")
            response_format = {"type": "json_schema", "json_schema": {
                "name": schema_name, "schema": response_schema, "strict": schema_strict,
            }}
        self._check_cancelled()
        self.budget.begin_logical_request()
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
        }
        # C10：将单次最大 token 写入请求体，使 UI "最大响应长度" 设置生效
        if self.max_tokens:
            payload["max_tokens"] = self.max_tokens
        if response_format:
            payload["response_format"] = response_format
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        request = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        if self.app_config is None or self.egress is None:
            raise RuntimeError("AI网络请求必须通过应用Egress Broker创建provider")
        maximum = int(self.app_config.section("http").get("max_response_bytes", 50_000_000))
        value = self._open_json(request, maximum)
        choices = value.get("choices", [])
        if not choices:
            raise RuntimeError(f"AI provider {self.name} 未返回 choices")
        text = str(choices[0].get("message", {}).get("content", ""))
        return AIResult(text, self.name, self.model, dict(value.get("usage", {}) or {}), value, dict(value.get("_accounting", {})))


    def _check_cancelled(self) -> None:
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise TaskStoppedError("AI 请求已取消")

    def _remaining(self, deadline: float) -> float:
        self._check_cancelled()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError("AI 请求总截止时间已到")
        return remaining

    def _wait_retry(self, delay: float, deadline: float) -> None:
        duration = min(delay, self._remaining(deadline))
        if self.cancel_event is not None:
            self.cancel_event.wait(duration)
        else:
            time.sleep(duration)
        self._remaining(deadline)

    def _open_json(self, request: urllib.request.Request, maximum: int) -> dict[str, Any]:
        """Authorize and account for every bounded attempt; waits are cancellable.

        urllib's active socket call is bounded by its timeout. Cancellation is
        checked around it, and never starts another attempt after cancellation.
        """
        assert self.egress is not None, "generate() 已校验 egress 非空"
        payload = json.loads(request.data.decode("utf-8")) if isinstance(request.data, bytes) else {}
        deadline = time.monotonic() + self.total_timeout
        # 与 HTTPFetcher 同法：opener 只依赖配置与 egress 策略（重试之间不变），
        # 构造一次并复用——避免每次重试都重建 SSL context（加载系统 CA 证书集）。
        opener = build_safe_opener(
            self.app_config,  # type: ignore[arg-type]
            target_policy=self.egress.policy, include_cookies=False,
            egress=self.egress, purpose="ai",
        )
        attempts = 1 if self.single_attempt_only else AI_RETRY_ATTEMPTS
        for attempt in range(attempts):
            timeout = min(self.timeout, self._remaining(deadline))
            reservation = self.accounting.reserve(payload)
            settled = False
            delay: float | None = None
            try:
                with self.egress.request(request.full_url, purpose="ai", headers=request.headers):
                    with opener.open(request, timeout=timeout) as response:
                        self._remaining(deadline)
                        raw = read_bounded(response, maximum, egress=self.egress, label="AI响应")
                        self._remaining(deadline)
                        wire = raw.decode("utf-8")
                        if len(self.api_key) >= 8 and self.api_key in wire:
                            raise RuntimeError("AI 响应回显了认证凭据，已拒绝使用该响应")
                        value = json.loads(wire)
                        if not isinstance(value, dict):
                            raise RuntimeError("AI 响应必须是 JSON 对象")
                        settled = True
                        value["_accounting"] = self.accounting.settle(reservation, value)
                        return value
            except PolicyBlockedError:
                raise
            except urllib.error.HTTPError as exc:
                try:
                    body = _read_error_body(exc, self.api_key)
                    retryable = exc.code in {408, 429} or 500 <= exc.code <= 599
                    if not retryable or attempt + 1 >= attempts:
                        raise RuntimeError(_format_http_error(self.name, exc, body)) from exc
                    delay = min(8.0, AI_RETRY_BASE_DELAY * (2 ** attempt))
                    # ★ 2026-12-03：此前用 `.isdigit()` 自写判断，于是 **HTTP-date 形式**
                    #   和**小写头名** `retry-after` 都认不出 ⇒ 静默回退到指数退避，
                    #   忽略服务商明确要求的等待。共享 helper 两种都支持。
                    parsed = retry_after_seconds(dict(exc.headers)) if exc.headers is not None else None
                    if parsed is not None:
                        delay = min(60.0, parsed)
                finally:
                    exc.close()
            except (ssl.SSLError, TimeoutError, ConnectionError, OSError, urllib.error.URLError) as exc:
                if attempt + 1 >= attempts:
                    raise RuntimeError(_format_network_error(self.name, exc, self.timeout)) from exc
                delay = min(8.0, AI_RETRY_BASE_DELAY * (2 ** attempt))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise RuntimeError(
                    f"AI provider {self.name} 响应不是合法 JSON（可能返回了错误页/HTML）。"
                    "请确认 base_url 指向 /chat/completions 端点。"
                ) from exc
            finally:
                if not settled:
                    self.accounting.settle(reservation, None)
            if delay is not None:
                self._wait_retry(delay, deadline)
        raise RuntimeError(f"AI provider {self.name} 请求失败（重试耗尽）")


class FallbackProvider:
    """按 ``ai.fallback`` 顺序尝试多个 provider（主 provider 失败后依次重试）。

    ## 为什么需要（2026-11-29）

    ``ai.fallback`` 在 ``config_defaults`` 里声明为「回退链」，但**零读取点** ——
    ``build_provider`` 只解析一个 provider，失败就抛。用户配了回退链，
    主 provider 一挂就整个 AI 功能不可用。

    ## 边界（刻意保守）

    - 只在**可重试**的失败上回退：网络类错误 / 429 / 5xx。**隐私拦截
      （``AIPrivacyBlockedError``）与取消（``TaskStoppedError``）绝不回退** ——
      换一个 provider 不等于用户同意了外发。
    - 回退链里的每个 provider 仍然各自走 ``EgressBroker`` 与预算 ——
      这里不绕过任何边界。
    - 全部失败时抛**最后一个**异常（保留最贴近现状的根因）。
    """

    def __init__(self, providers: list[Any]) -> None:
        if not providers:
            raise ValueError("FallbackProvider 至少需要一个 provider")
        self._providers = list(providers)
        self.name = "+".join(str(getattr(p, "name", "?")) for p in providers)

    @staticmethod
    def _require_branch_consent(provider: Any, kind: str, what: str) -> None:
        check = getattr(provider, "check_content_allowed", None)
        if not callable(check):
            raise AIPrivacyBlockedError("AI 回退分支无法核验内容许可，已拒绝外发。")
        check(kind, what)

    def prepare_content_generation(self, kind: str, what: str) -> Callable[..., Any]:
        """Return a per-call generator that checks each actual branch independently."""
        self._require_branch_consent(self._providers[0], kind, what)

        def generate(messages: list[dict[str, str]], **kwargs: Any) -> Any:
            return self._generate(messages, kwargs, content=(kind, what))

        return generate

    def generate(self, messages: list[dict[str, str]], **kwargs: Any) -> Any:
        return self._generate(messages, kwargs)

    def _generate(
        self,
        messages: list[dict[str, str]],
        kwargs: dict[str, Any],
        *,
        content: tuple[str, str] | None = None,
    ) -> Any:
        last: BaseException | None = None
        for provider in self._providers:
            if content is not None:
                self._require_branch_consent(provider, *content)
            try:
                result = provider.generate(messages, **kwargs)
            except (AIPrivacyBlockedError, TaskStoppedError):
                # 这两类**不是**「provider 不可用」，换一个也不会变得合法。
                raise
            except Exception as exc:  # noqa: BLE001 - 记录后继续下一个
                last = exc
                continue
            if getattr(result, "name", None) != getattr(self._providers[0], "name", None):
                # 让调用方/审计能看出"这次不是主 provider 答的"
                try:
                    result = type(result)(
                        result.text,
                        result.name,
                        result.model,
                        getattr(result, "usage", {}) or {},
                        getattr(result, "raw", {}) or {},
                        getattr(result, "accounting", {}) or {},
                    )
                except Exception:  # noqa: BLE001 - 重建失败不影响结果本身
                    pass
            return result
        assert last is not None
        raise last


def build_provider(
    ai_config: dict[str, Any],
    capability: str = "",
    *,
    app_config: AppConfig | None = None,
    egress: EgressBroker | None = None,
) -> Any:
    mode = str(ai_config.get("mode", "disabled")).casefold()
    if mode == "disabled":
        return DisabledProvider()
    routing = ai_config.get("routing", {})
    provider_name = str(
        routing.get(capability) if isinstance(routing, dict) and capability in routing
        else ai_config.get("default_provider", "")
    )
    providers = ai_config.get("providers", {})
    if not provider_name or not isinstance(providers, dict) or provider_name not in providers:
        raise ValueError(f"AI 能力 {capability or 'default'} 未配置可用 provider")
    provider_config = providers[provider_name]
    if not isinstance(provider_config, dict):
        raise ValueError(f"AI provider {provider_name} 配置必须是映射")
    provider_type = str(provider_config.get("type", "openai_compatible")).casefold()
    if provider_type == "custom":
        # 历史遗留别名：UI 曾提供 custom，实际等同 OpenAI 兼容端点
        provider_type = "openai_compatible"
    if provider_type not in {"openai_compatible", "openai", "local"}:
        raise ValueError(f"不支持的 AI provider 类型: {provider_type}")
    # C10：从 ai.budget.max_tokens_per_request 读取单次最大 token（缺省回退 DEFAULTS）
    raw_budget = ai_config.get("budget")
    budget_section = raw_budget if isinstance(raw_budget, dict) else {}
    raw_cost = budget_section.get("maximum_cost", budget_section.get("max_cost", 0.0))
    if not isinstance(raw_cost, (int, float)) or isinstance(raw_cost, bool) or not math.isfinite(raw_cost) or raw_cost < 0:
        raise ValueError("AI费用预算必须为有限非负数字")
    raw_max = int(budget_section.get("max_tokens_per_request", DEFAULTS["ai"]["budget"]["max_tokens_per_request"]))
    request_max_tokens = raw_max if raw_max > 0 else None
    def _build_one(name: str) -> Any:
        config = providers[name]
        if not isinstance(config, dict):
            raise ValueError(f"AI provider {name} 配置必须是映射")
        return OpenAICompatibleProvider(
            name,
            config,
            app_config=app_config,
            egress=egress,
            max_tokens=request_max_tokens,
            budget=AIBudget(
                maximum_requests=int(budget_section.get("maximum_requests", 0)),
                maximum_tokens=int(budget_section.get("maximum_tokens", 0)),
                maximum_cost=float(raw_cost),
            ),
        )

    primary = _build_one(provider_name)

    # ★ 2026-11-29：``ai.fallback`` 此前**零读取点**（声明为「回退链」，只解析一个
    #   provider，失败就抛）。这里把它接上：主 provider 之后依次追加回退链里
    #   **已配置**的项。未配置的名字跳过（不因为链里有个拼错的名字就整体失败）。
    chain: list[Any] = [primary]
    raw_fallback = ai_config.get("fallback")
    if isinstance(raw_fallback, list):
        for name in raw_fallback:
            candidate = str(name or "").strip()
            if not candidate or candidate == provider_name or candidate not in providers:
                continue
            chain.append(_build_one(candidate))
    return chain[0] if len(chain) == 1 else FallbackProvider(chain)


def provider_from_env(
    env_vars: dict[str, str] | None = None,
    *,
    project_root: str | None = None,
) -> Any:
    """从 .env 单一真源构造 AI provider（统一入口，含 Egress 审计与 secret 解析）。

    - 未启用/缺必填 → 返回 None（调用方按未启用处理）
    - custom 类型归一为 openai_compatible
    - secret:// 引用先解析；本机/内网端点（Ollama 等）自动放行内网
    - 返回的 provider 已携带 app_config/egress，generate() 可直接调用
    """
    import copy
    from pathlib import Path

    from ..core.ai_env import load_ai_env
    from ..core.config import DEFAULTS, AppConfig
    from ..core.credentials import resolve_secret_refs
    from ..core.runtime_paths import portable_data_root
    from ..security.egress import EgressBroker
    from ..security.policy import is_private_target

    if not env_vars:
        env_vars = load_ai_env(project_root)
    provider_type = str(env_vars.get("OMNICRAWL_AI_PROVIDER", "disabled")).casefold()
    if provider_type == "disabled":
        return None
    base_url = str(env_vars.get("OMNICRAWL_AI_BASE_URL", "")).strip()
    model = str(env_vars.get("OMNICRAWL_AI_MODEL", "")).strip()
    if not base_url or not model:
        return None
    api_key = resolve_secret_refs(str(env_vars.get("OMNICRAWL_AI_API_KEY", "")))
    timeout = 60
    try:
        timeout = int(env_vars.get("OMNICRAWL_AI_TIMEOUT", "60"))
    except (TypeError, ValueError):
        pass  # .env 脏数据回退默认，不让 AI 静默不可用

    ai_config = {
        "mode": "enabled",
        "default_provider": "default",
        "providers": {
            "default": {
                "type": provider_type,
                "base_url": base_url,
                "api_key": api_key,
                "model": model,
                "timeout_seconds": timeout,
            }
        },
    }
    raw = copy.deepcopy(DEFAULTS)
    raw["project"]["name"] = "home-quick-task"
    # 把 AI 端点登记进 ai.providers：EgressBroker 据此计算 credential_domains，
    # 否则带 Authorization 头的 AI 请求会被凭据作用域拦截（CredentialScopeError）。
    # 仅登记域名所需字段，api_key 由 provider 持有，不写入 raw。
    # 只覆盖 providers/mode，保留 DEFAULTS 中 routing/fallback/privacy/budget 等键。
    raw["ai"] = {
        **raw["ai"],
        "mode": "enabled",
        "default_provider": "default",
        "providers": {
            "default": {
                "type": provider_type,
                "base_url": base_url,
                "model": model,
            }
        },
    }
    # AI 目标由用户显式配置：本机/内网端点（Ollama 等）需放行内网
    if is_private_target(base_url):
        raw["http"]["allow_private_network"] = True
    workspace = portable_data_root() / ".omnicrawler" / "ai-logs"
    workspace.mkdir(parents=True, exist_ok=True)
    app_config = AppConfig(Path("<home-quick-task>"), Path.cwd(), raw, workspace, ())
    egress = EgressBroker(app_config)

    # WP-11（P1-1 收窄）：消费 sidecar 的 budget/routing/extraction 运行时接线。
    # 未声明或 schema<1 时不覆盖，保持 DEFAULTS 默认；budget 超限回退仍由 AIBudget 兜底。
    from ..core.ai_env import load_ai_config_sidecar

    sidecar = load_ai_config_sidecar(project_root) or {}
    try:
        _schema = int(sidecar.get("schema", 0))
    except (TypeError, ValueError):
        _schema = 0
    if _schema >= 1:
        for _key in ("budget", "routing", "extraction"):
            if isinstance(sidecar.get(_key), dict):
                ai_config[_key] = sidecar[_key]

    return build_provider(ai_config, app_config=app_config, egress=egress)
