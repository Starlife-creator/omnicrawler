from __future__ import annotations

import copy
import hashlib
import json
import logging
import math
import mimetypes
import os
import re
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit, urlunsplit

# B11-003：${VAR} 展开的唯一真源——config 加载与安全工具共用此处，无重复实现。
# 纯字符串替换、无路径参与，注入面不在此处；工作区包含性统一由
# security/paths.require_workspace_path 收敛（见 P9-A3 收口）。
_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def utcnow() -> str:
    # S4.5 P3#128：微秒级精度——同秒多条记录不再无法区分
    return datetime.now(UTC).isoformat(timespec="microseconds")


def localnow() -> str:
    """本地时区的 ISO 时间戳，**带偏移**。

    ★ 为什么不用 `datetime.now().isoformat()`（2026-12-03 实测）：

    那个写法产出的是 **naive** 字符串，不带任何时区信息。而本仓的
    时间戳读取统一走 `parse_iso_utc()`（naive 按 UTC 解释），于是一个
    UTC+8 的用户会得到 **-28800 秒** 的“已经过去多久”。

    实测：

        stored  = datetime.now().isoformat()        -> '2026-12-02T15:40:21'
        elapsed = now(UTC) - parse_iso_utc(stored)  -> -28800.0 秒

    影响的不只是显示：历史清理的过期边界会整体偏 8 小时，
    而“偏多少”取决于用户在哪个时区 —— 那不是可以推测的东西。

    写成带偏移的形式后：

    * 存储是**无歧义**的（`+08:00` 就是 +08:00）；
    * `parse_iso_utc()` 转换正确；
    * 界面上的 `[:19]` 仍然显示**用户自己的墙上时间**（不变）。

    用于「给用户看的时间」（任务历史、导出时间、配置创建时间）。
    **存储层的可比较时间戳仍然用 `utcnow()`** —— 那一类要求跨机器可比。
    """
    return datetime.now().astimezone().isoformat()

def parse_iso_utc(value: Any) -> datetime | None:
    """把 ISO 8601 时间戳解析成**带时区**的 datetime；不可解析返回 ``None``。

    ★ 为什么必须有这一步（2026-12-02 实测）：

    ``datetime.fromisoformat()`` 对**不带时区**的字符串返回 naive datetime，而本仓
    绝大多数时间戳是 ``utcnow()`` 写出的 ``...+00:00``。两种值混在一处做减法就会抛

        TypeError: can't subtract offset-naive and offset-aware datetimes

    而这**不是**理论问题：QSettings（注册表 / plist）里存的是字符串，用户手改、
    旧版本写入、或别的进程写进来的时间戳都不带时区。实测两处真实路径会崩：

    * ``gui/views/change_monitor/_view._refresh_list`` —— 列表刷新时 ``except`` 只接
      ``ValueError``，TypeError 会一路冒到 Qt 事件循环里，整个监控面板不再刷新；
    * ``templates/template_catalog`` 的复验年龄 —— ``except (ValueError, TypeError)``
      接住了，但结果是**永久**判定为「日期需要复核」（``fixture:date_needs_review``），
      一个正确的模板永远排不进来。

    判据：**naive 值一律按 UTC 解释**。本仓所有时间戳都由 ``utcnow()`` 产生（UTC），
    把缺时区当成 UTC 是与产生方一致的唯一解释；反过来猜本地时区会给出偏差几小时的年龄。
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    # ISO 8601 允许小写 't'/'z'；fromisoformat 从 3.11 起接受 'Z'，但小写 'z' 不行。
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def human_bytes(size: int | float) -> str:
    """字节数 → 人类可读（`B` / `KiB` / `MiB` / `GiB`），**向下取整**。

    存在的理由：限额类错误消息此前直接打印裸字节数，例如

    ```
    响应超过大小限制: 21000000 > 20971520
    ```

    用户要自己算才知道上限是 20 MiB。而 `fetching` 层不能 import
    `services.component_install`（会形成反向依赖），所以放在 `core` 这一层
    作为共享实现。

    **向下取整**而不是四舍五入：这是「上限」读数，四舍五入会给出乐观答案
    （`2 GiB - 1` 不许显示成 `2.0GiB`）。同一纪律见
    `commands/self_update._human_bytes` 与 `gui/update_check._human_bytes`。

    用二进制单位（KiB/MiB/GiB）而不是 KB/MB：这里的限额都以 1024 为基数，
    写 `MB` 会让人按 1000 换算，差 4.8%。
    """
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{math.floor(value * 10) / 10:.1f} {unit}"
        value /= 1024
    return f"{math.floor(value * 10) / 10:.1f} GiB"


def expand_env(value: Any) -> Any:
    """递归展开配置中的 ${VAR} / ${VAR:-default} 占位符（缺失变量替换为空串）。

    需要汇总缺失变量时请使用 :func:`expand_env_checked`。
    """
    expanded, _missing = expand_env_checked(value)
    return expanded


def expand_env_checked(value: Any) -> tuple[Any, list[str]]:
    """与 expand_env 相同，但额外返回缺失（无环境值且无默认）的变量名列表。

    S2.1.2 ③：${VAR} 缺失不再静默——调用方可据此给出 warning 汇总。
    """
    missing: list[str] = []

    def walk(item: Any) -> Any:
        if isinstance(item, str):
            def replace(match: re.Match[str]) -> str:
                name, default = match.group(1), match.group(2)
                if name not in os.environ and default is None and name not in missing:
                    missing.append(name)
                return os.environ.get(name, default or "")
            return _ENV_RE.sub(replace, item)
        if isinstance(item, list):
            return [walk(child) for child in item]
        if isinstance(item, dict):
            return {key: walk(child) for key, child in item.items()}
        return item

    return walk(value), missing


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def canonicalize_url(base_url: str, href: str, *, sort_query: bool = False) -> str | None:
    try:
        joined = urljoin(base_url, href.strip())
        parts = urlsplit(joined)
    except ValueError:
        return None
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        return None
    hostname = (parts.hostname or "").lower()
    if not hostname:
        return None
    # ★ 2026-12-02 修：``parts.port`` 会对畸形端口**抛 ValueError**，
    #   而它此前落在下面 ``try`` 之外 —— 于是一条
    #   ``<a href="http://evil.example:notaport/x">`` 就能让整个页面的链接发现
    #   （甚至整轮 run）中断。实测：``discover_links`` 拿到该 href 后
    #   ``canonicalize_url`` 直接抛 ``ValueError: Port could not be cast to integer``，
    #   而 ``_enqueue_discovered`` 把任何异常包成 ``ExtractionError`` ⇒ 这一页被判失败。
    #   链接来自**不可信页面**，畸形端口是常态而不是异常；判据是「这条链接不能用」，
    #   对应返回值 ``None``，不是让调用方崩掉。
    try:
        port = parts.port
    except ValueError:
        return None
    default_port = (parts.scheme.lower() == "http" and port == 80) or (
        parts.scheme.lower() == "https" and port == 443
    )
    display_host = f"[{hostname}]" if ":" in hostname else hostname
    # S4.5 P3#126：保留 userinfo（urlsplit 的 username/password 不再被丢弃）
    userinfo = ""
    if parts.username:
        userinfo = quote(parts.username, safe="")
        if parts.password:
            userinfo += ":" + quote(parts.password, safe="")
        userinfo += "@"
    host = userinfo + display_host if not port or default_port else userinfo + f"{display_host}:{port}"
    query = urlencode(sorted(parse_qsl(parts.query, keep_blank_values=True))) if sort_query else parts.query
    return urlunsplit((parts.scheme.lower(), host, parts.path or "/", query, ""))


def absolutize_resource_url(base_url: str, value: str) -> str | None:
    """把**相对**资源地址补成绝对 URL；不适用时返回 ``None``（调用方保持原值）。

    ★ 与 :func:`canonicalize_url` **刻意不同**，别互相替换：

    ``canonicalize_url`` 是给**链接发现 / 去重**用的 —— 它还会把 scheme 与 host 转小写、
      去掉默认端口、**丢掉 fragment**，并且对非 http(s) 一律返回 ``None``
      （在**字段取值**里那等于把值丢掉）。
    字段取值要的是「**只补全，不改写**」：站点自己怎么写就怎么留，用户拿到的应是他看到的那条链接。

    返回 ``None`` 的情形（都不是"改不了"，而是"**不该改**"）：

    - 空值 / 纯空白；
    - 纯 fragment（``#section``）—— 它指向本页，不是一个资源地址；
    - 显式带非 http(s) 的 scheme（``mailto:`` / ``tel:`` / ``data:`` / ``javascript:`` /
      ``ftp:`` / ``file:`` …）；
    - 拼出来仍不是 http(s)（例如 base 自身不是 http(s)）。

    协议相对地址（``//cdn.example.com/a.png``）**会**被补成 ``https://…``；
    绝对 http(s) 地址原样返回（调用方按"新旧是否相同"决定要不要记证据）。
    """
    text = str(value).strip()
    if not text or text.startswith("#"):
        return None
    scheme = urlsplit(text).scheme.casefold()
    if scheme and scheme not in {"http", "https"}:
        return None
    try:
        joined = urljoin(base_url, text)
        parts = urlsplit(joined)
    except ValueError:
        return None
    if parts.scheme.casefold() not in {"http", "https"} or not parts.netloc:
        return None
    return joined


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def safe_filename(url: str, content_type: str = "", disposition: str = "") -> str:
    name = ""
    encoded = re.search(r"filename\*\s*=\s*UTF-8''([^;]+)", disposition, flags=re.I)
    plain = re.search(r'filename\s*=\s*"?([^";]+)', disposition, flags=re.I)
    if encoded:
        from urllib.parse import unquote
        name = unquote(encoded.group(1))
    elif plain:
        name = plain.group(1).strip()
    if not name:
        name = Path(urlsplit(url).path).name or "index"
    name = re.sub(r"[\\/:*?\"<>|\x00-\x1f]+", "_", name).strip(" ._") or "file"
    if "." not in name and content_type:
        name += mimetypes.guess_extension(content_type.split(";", 1)[0]) or ""
    digest = hashlib.sha1(url.encode("utf-8"), usedforsecurity=False).hexdigest()[:10]
    path = Path(name)
    return f"{path.stem[:100]}_{digest}{path.suffix[:16].lower()}"


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        # On Windows another process can hold the destination briefly while it
        # reads the previous control/config file.  Retrying the atomic rename
        # preserves all-or-nothing semantics without falling back to an unsafe
        # in-place write.
        for attempt in range(6):
            try:
                os.replace(temp_name, path)
                break
            except PermissionError:
                if attempt == 5:
                    raise
                time.sleep(0.01 * (2**attempt))
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def atomic_write_text(path: Path, text: str, *, encoding: str = "utf-8") -> None:
    """文本版的 :func:`atomic_write`。

    统一配置/文档写入路径，避免散落的裸 ``Path.write_text`` 在崩溃/断电时留下
    截断的目标文件（尤其配置文件，下次 ``load_config`` 会解析失败）。
    """
    atomic_write(path, text.encode(encoding))


def parse_key_values(items: list[str], separator: str) -> dict[str, str]:
    """把 ``["NAME<sep>VALUE", ...]`` 解析成 dict（CLI 的 ``--header`` / ``--set`` 语法）。

    ★ 2026-11-29：``cli/_main.py`` 与 ``commands/template.py`` 各写过一份**逐字节
    相同**的实现（审查记录 audit-20260805 早已指出，但一直没合）。
    两份实现的危险不在重复本身，而在**将来只改一份**：``--header`` 的解析规则
    是用户可见的 CLI 契约，两边漂移会让「同一条命令在 template 子命令与其它
    子命令里行为不同」。

    语义保持与原实现完全一致（含错误文案）：
    - 缺分隔符 ⇒ ``ValueError``；
    - 参数名为空 ⇒ ``ValueError``；
    - 值里出现过个分隔符时，**只按第一个切分**（``B=two=parts`` ⇒ ``B: "two=parts"``）。
    """
    result: dict[str, str] = {}
    for item in items:
        if separator not in item:
            raise ValueError(f"参数必须使用 NAME{separator}VALUE 格式: {item}")
        key, value = item.split(separator, 1)
        key = key.strip()
        if not key:
            raise ValueError(f"参数名不能为空: {item}")
        result[key] = value.strip()
    return result


def json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str, allow_nan=False)


def excel_integer_needs_text(value: Any) -> bool:
    # Excel guarantees only 15 significant decimal digits for numeric cells.
    return isinstance(value, int) and not isinstance(value, bool) and abs(value) >= 10**15


def excel_safe(value: Any, max_length: int = 32700, *, preserve_integer_precision: bool = False) -> Any:
    """Excel/CSV 单元格安全化（S4.4 ③：pdfx.safe_cell 统一委托此处）。

    - 截断超长字符串（Excel 单格上限 32767）
    - 公式注入防护：以 = + - @ 开头且非纯数字的字符串前加单引号
    """
    if value is None:
        return ""
    if preserve_integer_precision and excel_integer_needs_text(value):
        return str(value)
    if not isinstance(value, str):
        return value
    value = value[:max_length]
    # S4.5 P3#127：数字含科学计数法（1e10）不被误伤
    # ★ 2026-11-27：试过"先在整串里找 = + - @ 再决定要不要检查"，实测**更慢**
    #   （0.155 → 0.171 µs/格）—— `in` 要扫全串，而 `lstrip` + `startswith` 只看开头。
    #   记录在这里是为了防止下一次再试一遍同样的事。
    if value.lstrip("\t\r\n ").startswith(("=", "+", "-", "@")):
        if not re.fullmatch(r"[-+]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?", value):
            return "'" + value
    return value


# ── B-1：合规 User-Agent 分层（自报身份，绝不伪造反指纹） ─────────
# 方法论借鉴：crawler-user-agents / user_agents 项目对「UA 分层」的分类思想，
# 严格合规铁则（任何 profile 必通过，否则 ValueError 拒绝）。作用域 = 本模块
# 生成的 **HTTP 默认 UA**（user_agent()/build_user_agent() 的产出与配置层守卫）：
#   1. 必须包含 "OmniCrawler/<version>" 主标识；
#   2. 绝不伪造为真实浏览器（Chrome/Edge/Safari/Firefox 精确版本号 UA 冒充）；
#   3. 绝不以指纹对抗为目的（canvas/webgl/audio/fonts 等指纹相关字样一律禁止出现在
#      profile 名、描述、suffix 中）—— doctor 预检会额外扫描反指纹关键词。
# ★ 边界说明：fetching/browser_pool.py 的浏览器路径在 browser.stealth_level 显式
# 开启时会注入 vendored stealth.min.js 与 navigator.webdriver 覆盖，让无头浏览器
# 呈现为正常有头浏览器（呈现层修正，见 browser_pool._presentation_fixes_enabled）。
# 它**不做**指纹伪造，也不改 UA —— 本铁则约束的正是"自称是谁"的 UA 身份，两处不冲突。

UA_PROFILES: dict[str, dict[str, str]] = {
    # 推荐默认：机器人标识 + 联系信息 留给 suffix（如 +contact: a@b.c），
    # 与 robots.txt +bot 生态兼容，大多数合规站点会识别并给予合理速率限制白名单。
    "polite_bot": {
        "description": "合规自报机器人标识；建议 suffix 补充 +contact: email/url",
        # 故意不附任何平台/渲染引擎，粒度最低；核心标识 OmniCrawler 不变
        # （suffix 会由 build_user_agent 追加）
    },
    # 最小化：仅 OmniCrawler/version，不暴露任何后缀/平台信息；适合 LLM 自主选
    # 「降低指纹可识别度」时用（合规降级方式 = 减小可识别维度，不是伪造）。
    "minimal": {
        "description": "最小指纹粒度，仅 OmniCrawler 主标识",
    },
    # 桌面端：附加「Desktop」与通用兼容 token，便于站点给桌面布局；
    # 绝不伪装 Chrome/XX 精确版本号（token 故意不写版本，只说 compatible desktop）。
    "desktop": {
        "description": "桌面端布局提示（非浏览器伪造）",
        # token：OmniCrawler/{ver} (Desktop; +compatible) suffix
        "prefix_tokens": "(Desktop; +compatible)",
    },
    # 移动端：附加「Mobile」token，便于站点给移动端布局；同样不伪造 Safari。
    "mobile": {
        "description": "移动端布局提示（非浏览器伪造）",
        "prefix_tokens": "(Mobile; +compatible)",
    },
}

UA_DEFAULT_PROFILE = "polite_bot"


def _validate_profile_honest(ua: str, *, profile_name: str) -> None:
    """铁则：生成 UA 后再验证一次，防止后续重构意外滑入浏览器伪造。"""
    from .._version import __version__

    must_contain = f"OmniCrawler/{__version__}"
    if must_contain not in ua:
        raise ValueError(
            f"User-Agent profile={profile_name!r} 违反合规铁则："
            f"必须包含诚实自报标识 {must_contain!r}"
        )
    # 绝对禁止：真实浏览器精确版本号冒充的强信号（反指纹伪装核心特征）
    forbidden_patterns = (
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/",
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/",
        "Gecko/20100101 Firefox/",
        "Edg/",
    )
    for sig in forbidden_patterns:
        if sig in ua:
            raise ValueError(
                f"User-Agent profile={profile_name!r} 违反合规铁则："
                f"包含疑似浏览器伪造签名 {sig!r}"
            )


def validate_user_agent_honesty(ua: str, *, profile_name: str = "user_agent") -> None:
    """公开入口：校验一个 UA 字符串是否符合诚实自报铁则（违规抛 ``ValueError``）。

    B2：供**配置/模板入口**的守卫复用（如 ``templates/template_health.py``），
    避免跨模块引用私有名 ``_validate_profile_honest``。语义与后者完全一致：
    ① 必须包含 ``OmniCrawler/{version}``；② 不得含浏览器伪造签名
    （Chrome / Safari / Firefox / Edge 的精确版本号强信号）。
    """
    _validate_profile_honest(ua, profile_name=profile_name)


def build_user_agent(profile: str, suffix: str = "") -> str:
    """按 profile 构建合规 User-Agent（所有 profile 必含 OmniCrawler/version）。

    Parameters
    ----------
    profile:
        合法值见 UA_PROFILES.keys()；大小写不敏感；未知键回退 UA_DEFAULT_PROFILE（polite_bot）
        并加一条 warning，不抛错（避免用户 typo 导致抓取直接失败）。
    suffix:
        原 user_agent(suffix=...) 语义不变；典型："+contact: a@b.c"、"+bot"、"PDF LLM extraction"。
    """
    from .._version import __version__

    key = (profile or UA_DEFAULT_PROFILE).strip().lower() or UA_DEFAULT_PROFILE
    if key not in UA_PROFILES:
        logging.getLogger(__name__).warning(
            "未知 User-Agent profile %r，回退默认 %r；可用 profile: %s",
            profile, UA_DEFAULT_PROFILE, ", ".join(sorted(UA_PROFILES)),
        )
        key = UA_DEFAULT_PROFILE
    info = UA_PROFILES[key]
    base = f"OmniCrawler/{__version__}"
    prefix_tokens = info.get("prefix_tokens", "")
    if prefix_tokens:
        head = f"{base} {prefix_tokens}"
    else:
        head = base
    if suffix:
        head = f"{head} {suffix}"
    # 铁则：生成后再断言一次，确保代码层面无法意外越界
    _validate_profile_honest(head, profile_name=key)
    return head


def user_agent(suffix: str = "", profile: str | None = None) -> str:
    """Generate a version-tracking User-Agent string with optional compliance profile.

    B-1 新增：按 profile 生成 4 档合规 UA；所有档诚实自报 OmniCrawler/version。

    profile 来源优先级（从高到低）：
        1. 函数显式 *profile* 参数（调用方覆盖，如 intelligent_scraper 强制 polite_bot）
        2. 环境变量 ``OMNICRAWL_UA_PROFILE``（便于 CI/容器统一设置）
        3. 默认 ``polite_bot``（等价于本模块 B-1 之前的「诚实 UA + suffix」行为，零破坏）

    典型 suffix 用法保持不变：``"+contact: change-me@example.com"``、``"+bot"``、
    ``"scoped operation"``、``"Probe"``。
    """
    import os

    if profile is None:
        profile = os.environ.get("OMNICRAWL_UA_PROFILE", UA_DEFAULT_PROFILE)
    return build_user_agent(profile or UA_DEFAULT_PROFILE, suffix=suffix)


def redact_headers(headers: dict[str, str]) -> dict[str, str]:
    """去掉凭据头。

    ★★ 2026-12-03（实测）：此前**只按头名删**，头名不敏感就原样保留。
    而 `Referer` / `X-Original-Url` 这类头名正常，**值里却常带完整 URL**：

        {"Referer": "https://alice:tok_SURF_1@h/x?api_key=tok&sig=tok"}
          旧 -> 原样保留（实测确认）

    而它用在**持久化**路径上（`state_store_queue` 写队列、
    `regression_library` 写回归库）—— 那些都是落盘的。
    """
    from ..security.redaction import redact_log_text

    sensitive = {"authorization", "proxy-authorization", "cookie", "set-cookie", "x-api-key", "api-key"}
    return {
        key: redact_log_text(str(value))
        for key, value in headers.items()
        if key.casefold() not in sensitive and not key.casefold().endswith("-api-key")
    }
