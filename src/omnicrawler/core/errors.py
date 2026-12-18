from __future__ import annotations

import ssl
import urllib.error
from dataclasses import dataclass


@dataclass(slots=True)
class ErrorInfo:
    code: str
    message: str
    retryable: bool
    suggestion: str


class OmniCrawlError(Exception):
    code = "omnicrawler_error"
    retryable = False
    suggestion = "请查看诊断信息并检查任务配置。"
    #: CLI 退出码。
    #:
    #: ★ 2026-12-03：退出码契约写着「2 = 用法或**校验**失败（参数 / 配置不合法）」
    #: （`docs/AGENT_GUIDE.md` / `_main.EXIT_CODE_HELP` / `check_agent_surface.py` 三处同文），
    #: 而**实测配置校验失败返回的是 1**。
    #:
    #:   omnicrawler validate -c <校验不通过的配置>  ->  1
    #:
    #: 于是脚本无法区分「改输入」与「重试」—— 而那正是三码契约存在的唯一理由。
    #: 定义在异常类上（而不是在 CLI 里按类名猜）：新异常只需声明一行。
    exit_code = 1

    def as_info(self) -> ErrorInfo:
        return ErrorInfo(self.code, str(self), self.retryable, self.suggestion)


class PolicyBlockedError(PermissionError, OmniCrawlError):
    code = "policy_blocked"
    suggestion = "请确认目标地址、采集范围和访问授权。"


class WorkspaceCreateDeniedError(PermissionError, OmniCrawlError):
    """An OS permission denial while creating the configured run workspace."""

    code = "workspace_create_denied"
    suggestion = "请确认当前用户有权创建并写入工作区，或选择已有权限的可写工作区；修正后再重试。"

    def __init__(self) -> None:
        super().__init__("创建工作区时访问被拒绝。")


class ResponseTooLargeError(ValueError, OmniCrawlError):
    code = "response_too_large"
    suggestion = "如确需下载该文件，请在高级设置中提高单响应大小上限。"


class NativeSseObservationRejectedError(OmniCrawlError):
    """A direct SSE observation cannot safely satisfy its opt-in response contract."""

    code = "native_sse_observation_refused"


class NativeSseResponseLimitExceededError(NativeSseObservationRejectedError):
    """The native plaintext parser needs to receive beyond its configured cap."""

    code = "native_sse_response_octet_limit_exceeded"


class PermanentFetchError(OmniCrawlError):
    code = "permanent_fetch_error"
    suggestion = "该错误自动重试通常无效，请检查 URL、权限或请求参数。"


class TransientFetchError(OmniCrawlError):
    code = "transient_fetch_error"
    retryable = True
    suggestion = "系统会自动重试；持续失败时可降低并发或延长超时。"


class EgressDisabledError(PolicyBlockedError):
    code = "egress_disabled"
    suggestion = "网络出口已被任务停止或紧急断网开关关闭；确认安全后再恢复任务。"


class TaskStoppedError(EgressDisabledError):
    """A request denied specifically by this task's user stop control."""

    code = "task_stopped"


class EgressBudgetExceededError(PolicyBlockedError):
    code = "egress_budget_exceeded"
    suggestion = "任务已达到网络请求、流量、并发、时长或费用预算；请检查任务范围后调整预算。"


class _RuntimeExpiredError(EgressBudgetExceededError):
    """A network time limit, not a socket error or a retry instruction."""

    def __init__(self) -> None:
        super().__init__("网络运行时间预算已用尽")


class TaskQuotaExhaustedError(EgressBudgetExceededError):
    """A resumable task-wide request or response budget stopped dispatch."""


class TaskRequestBudgetExhaustedError(TaskQuotaExhaustedError):
    """An explicit persistent task has no request admission left."""

    code = "task_request_budget_exhausted"
    suggestion = "既有任务级上限不可修改；确属新任务时使用新的显式身份和独立工作区。"


class BrowserNavigationIncompleteError(OmniCrawlError):
    """A bounded browser task missed its declared document load milestone."""

    code = "browser_navigation_incomplete"
    suggestion = "浏览器未在配置时限内完成 load。确认页面完整性后，再调整导航等待时限。"


class CredentialScopeError(PolicyBlockedError):
    code = "credential_scope_blocked"
    suggestion = "凭据只能发送到任务明确批准的域名和用途。"


class AIPrivacyBlockedError(PolicyBlockedError):
    code = "ai_privacy_blocked"
    suggestion = (
        "AI 外发受隐私策略限制：请在工作区 ai_config.json 的 privacy 中显式开启"
        "对应内容类型（allow_page_text/allow_pdf_content/allow_screenshots/allow_cookies），"
        "或关闭该 AI 功能。默认 fail-closed，未显式开启即拒发。"
    )


class ConfigParseError(ValueError, OmniCrawlError):
    code = "config_parse_error"
    suggestion = "配置文件存在语法错误；请检查 YAML 缩进、引号匹配和字段名拼写，或运行 omnicrawler validate。"
    #: 配置不合法 = **改输入才能解决** ⇒ 按契约是 2（用法/校验失败），不是 1。
    exit_code = 2


class MigrationTargetError(FileExistsError, OmniCrawlError):
    """The migration output names the input file, which must remain available for rollback."""

    code = "migration_target_is_source"
    exit_code = 2
    suggestion = "请为 --output 选择另一个文件；--force 只允许覆盖独立的输出文件。"


class SearchQueryError(ValueError, OmniCrawlError):
    """记录全文检索的输入不合法（检索词过短 / 分页参数越界）。

    属「改输入才能解决」⇒ 按退出码契约是 **2**（用法/校验失败），不是 1。
    与 ``ConfigParseError`` 同理：声明在异常类上，CLI 两处错误边界从
    ``getattr(exc, "exit_code", 1)`` 取值，不按类名猜。
    """

    code = "search_query_error"
    suggestion = (
        "检索词至少 3 个字符（trigram 分词器按 3 字符滑窗建索引，更短的查询"
        "命中不到任何记录）；--limit 需在 1-1000，--offset 需非负。"
    )
    exit_code = 2


class SelectorSyntaxError(OmniCrawlError):
    code = "selector_syntax_error"
    suggestion = "CSS/XPath/JSONPath 选择器语法错误；请使用浏览器开发者工具验证选择器，或在模板中使用系统推荐的选择器。"


class BrowserEngineError(OmniCrawlError):
    code = "browser_engine_error"
    suggestion = "浏览器启动失败；请确认已安装 Playwright 浏览器（python -m playwright install chromium），或检查 Chromium 路径。"


class ExportError(OmniCrawlError):
    code = "export_error"
    suggestion = "导出阶段失败；请检查磁盘空间、输出目录权限和所选格式依赖（如 Excel 需要 openpyxl）。"


class TemplateValidationError(OmniCrawlError):
    code = "template_validation_error"
    suggestion = "模板校验失败；请检查模板占位符是否正确填充，或使用 omnicrawler templates validate 批量检查。"


class LoginFailedError(OmniCrawlError):
    code = "login_failed"
    suggestion = (
        "登录请求被目标拒绝（HTTP 4xx/5xx）。请检查 source.login 的 url、method、"
        "fields、headers 是否正确，以及登录凭据是否仍然有效。"
    )

    @classmethod
    def for_status(cls, status: int) -> LoginFailedError:
        message = f"登录失败: HTTP {status}"
        if status in {404, 405}:
            message += "；请核对 source.login.url 是否为表单提交端点（可能不同于登录展示页），以及 source.login.method"
        return cls(message)


class SessionExpiredError(OmniCrawlError):
    """Only explicit site checks may mark a response as a session failure."""

    code = "session_expired"
    default_message = "目标响应命中任务声明的认证失败条件，需要重新登录"
    suggestion = "请停止任务并等待资源关闭，重新登录后仅恢复本会话的认证失败请求。"

    def __init__(self, scope: str) -> None:
        if len(scope) != 64 or any(char not in "0123456789abcdef" for char in scope):
            raise ValueError("认证失败须绑定明确的会话作用域摘要")
        self.scope = scope
        super().__init__(self.default_message)


class ExtractionError(OmniCrawlError):
    """S2.5.33：提取阶段异常——与 fetch 阶段区分，排障方向正确。"""

    code = "extraction_error"
    suggestion = (
        "提取阶段失败（处理器/规则/质量评估）。请检查 extract.fields 选择器与正则，"
        "或运行 omnicrawler sample 试跑验证模板。"
    )


class ParameterValidationError(ValueError):
    """A rejected user input; the key lets a form return focus to that field."""

    def __init__(self, key: str, message: str) -> None:
        super().__init__(message)
        self.key = key


class CollectionContractMismatchError(ValueError, ExtractionError):
    """An explicitly declared local collection failed its admission contract."""

    code = "collection_contract_mismatch"
    suggestion = "请核对已声明的 JSON 顶层标记和对象数组；上一份交付未被本次失败结果替换。"


def _safe_message(exc: BaseException) -> str:
    """空 message 兜底（源B P2#65）：异常无消息时退化为类型名，避免输出空串。"""
    message = str(exc).strip()
    return message or exc.__class__.__name__


def describe_error(exc: BaseException) -> ErrorInfo:
    if isinstance(exc, OmniCrawlError):
        return exc.as_info()
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        detail = _safe_message(reason) if isinstance(reason, BaseException) else str(reason or exc)
        if isinstance(reason, ssl.SSLCertVerificationError):
            return ErrorInfo(
                "tls_verification",
                detail,
                False,
                "HTTPS 证书校验失败；请确认目标证书链有效、服务器时间正确，"
                "或在明确信任的环境中使用 verify_tls=false。",
            )
        return ErrorInfo("network_transient", detail, True, TransientFetchError.suggestion)
    if isinstance(exc, ssl.SSLError):
        return ErrorInfo(
            "tls_error",
            _safe_message(exc),
            True,
            "TLS 握手失败；请检查目标 HTTPS 配置、本地时钟或证书信任设置。",
        )
    # B05-016：PermissionError（含 PolicyBlockedError 多继承）统一归并到
    # policy_blocked——策略拒绝与系统权限拒绝对用户呈现一致，不暴露内部细节。
    if isinstance(exc, PermissionError):
        return ErrorInfo("policy_blocked", _safe_message(exc), False, PolicyBlockedError.suggestion)
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return ErrorInfo("network_transient", _safe_message(exc), True, TransientFetchError.suggestion)
    if isinstance(exc, KeyError):
        # 源B P2#78：KeyError 消息带键名 + 修复建议，不再只有孤零零的 repr
        key = exc.args[0] if exc.args else ""
        return ErrorInfo(
            "key_error",
            f"缺少必需的键: {key!r}",
            False,
            "请检查配置文件或数据结构是否缺少该字段，或检查键名拼写。",
        )
    return ErrorInfo(type(exc).__name__.lower(), _safe_message(exc), False, "请查看详细日志和失败诊断包。")
