"""URL 凭据脱敏工具（P9-A1：B05-024/B08-007 共享）。

日志序列化与研究包导出前对 URL 做脱敏，防止 ``scheme://user:pass@host``
形态的凭据随日志/导出包外泄。本模块只依赖标准库，供 core/services 复用。
"""

from __future__ import annotations

import re

# scheme://user:pass@host —— 用户信息段整体视为凭据。
# 注意：IPv6 的 [::1] 与合法非凭据 URL（rare）可能被误判，但脱敏方向是安全的
# （宁可多脱敏不可泄露）。
#
# ★ 用户名**可以为空**（2026-11-24 实测漏掉）：`redis://:pw@cache:6379/0`、
# `postgres://:pw@db/x` 这类「只有口令、没有用户名」的连接串是标准写法，
# 原先 `[^/\s:@]+` 要求用户名非空 ⇒ **整个口令原样留在日志里**。
# 改为 `*` 之后，`:pw@` 也会被脱敏成 `:<redacted>@`。
_URL_CREDENTIAL_RE = re.compile(r"(//[^/\s:@]*):([^@/\s]+)@")


def redact_url(value: str) -> str:
    """脱敏 URL 内嵌凭据：``scheme://user:pass@host`` → ``scheme://user:<redacted>@host``。

    非字符串或无可脱敏内容时原样返回，可安全地用于任意序列化路径。
    """
    if not isinstance(value, str) or not _URL_CREDENTIAL_RE.search(value):
        return value
    return _URL_CREDENTIAL_RE.sub(r"\1:<redacted>@", value)


#: 查询参数里的凭据名。与 `security.egress._SENSITIVE_QUERY` 同一取舍
#:
#: ★ 2026-12-03（实测）：`PRIVACY.md` 承诺「写入日志与诊断包的 URL 会自动脱敏
#: 域名以外的查询参数」，但 `redact_url()` 只处理 `user:pass@`，
#: **查询参数一个都没脱**。实测一行日志：
#:
#:     已拦截 https://example.invalid/x?api_key=sk-QUERY-LEAK-9988: robots ...
#:
#: —— 点下去就是一个真密钥。
#: 参数名按 `_` / `-` / `.` 分段后，**某一段完整等于**下面任一个，就算凭据名。
#:
#: ★★ 2026-12-03（第二次，实测）：第一版是**子串匹配**，于是：
#:
#:       ?sort_key=name     -> 判成明文凭据（**误报**）
#:       ?filter_key=status -> 同上
#:       ?keyboard=us       -> 同上
#:
#:   这三个都是普通排序/过滤参数。误报的后果不是「多提一句」——
#:   它会把**正常配置挡在发布前检查之外**，`plan --output` / 工作区导出一律跑不通，
#:   用户只会去改一个并不存在的问题。
#:
#:   ★ 而另一份实现（发布前扫描器）当时用的是分段匹配，反向漏了
#:   `apikey` 与 `authorization` —— 那两个是**真凭据**。两份各错一半。
#:
#:   现在合一份：分段精确匹配 + 显式反向清单。**这是全仓唯一真源**，
#:   `security.security_audit` 也调它。
_QUERY_SECRET_SEGMENTS = frozenset({
    "token", "key", "secret", "password", "passwd", "signature", "sig", "hmac",
    "bearer", "jwt", "credential", "auth", "session", "cookie",
    # ★ 2026-12-03：**不带分隔符的合写形态**也得列。分段匹配对
    #   `apikey` / `authorization` 会得到单一段，那段不等于 `key` / `auth`。
    #   实测：只写上面那行会把这两个**真凭据**漏掉（双向都漏）。
    "apikey", "authorization", "accesstoken", "authtoken", "refreshtoken",
    "idtoken", "privatekey", "secretkey",
})

#: **显式列出的无害同名组合**。单靠分段匹配仍会把它们当成凭据
#: （`sort` + `key`、`keyboard`）。
#:
#: ★ 这不是「不断补充的黑名单」，而是一份**可审计的反向清单**：
#: 它只能包含「看上去像凭据、实际是排序/过滤/分页参数」的固定几个。
#: 每多一条都要有人审过 —— 否则它会成为「把真凭据放过去」的后门。
_BENIGN_QUERY_NAMES = frozenset({
    "sort_key", "sortkey", "order_key", "filter_key", "group_key",
    "primary_key", "foreign_key", "partition_key", "cursor_key",
    "keyboard", "keystroke", "monkey",
})


def is_sensitive_query_name(name: str) -> bool:
    """这个查询参数名是不是「看起来存了凭据」。

    分段精确匹配（`api_key` 的 `key` 段命中）+ 反向清单（`sort_key` 排除）。
    """
    folded = name.casefold()
    if folded in _BENIGN_QUERY_NAMES:
        return False
    for segment in re.split(r"[_.\-]+", folded):
        if segment in _QUERY_SECRET_SEGMENTS:
            return True
    return False


#: `?a=1&b=2` 形式的查询串（不含 `#`）。日志里它不一定跟着完整 URL，
#: 所以单独匹配。
_QUERY_STRING_RE = re.compile(r"\?([^\s\x22\x27<>#]+)")


def _redact_query_pairs(query: str) -> str:
    """把敏感名的查询参数值换成 `<redacted>`，其余原样保留。"""
    pairs = query.split("&")
    out = []
    for pair in pairs:
        name, _, value = pair.partition("=")
        if value and is_sensitive_query_name(name):
            out.append(f"{name}=<redacted>")
        else:
            out.append(pair)
    return "&".join(out)


def redact_log_text(value: str) -> str:
    """日志文本的脱敏：**URL 内嵌凭据 + 敏感查询参数**。

    与 :func:`redact_url` 的区别：后者只看 `user:pass@`，用于任意 URL。
    本函数多一层查询参数，专供**面向用户的日志与诊断文本**（`PRIVACY.md` 承诺的就是这一层）。

    不把它并进 `redact_url`：那会让所有调用方（含存储、交付物、签名）
    一并改变语义 —— 那是一次范围外的行为变更。
    """
    if not isinstance(value, str) or not value:
        return value
    return _QUERY_STRING_RE.sub(lambda m: "?" + _redact_query_pairs(m.group(1)), redact_url(value))


def redact_value(value: str) -> str:
    """值级脱敏：**仅** URL 内嵌凭据（``scheme://user:pass@host``）。

    研究包/日志在键名不含敏感词时（如 ``db_url``、``endpoint`` 的值）兜底覆盖。

    .. note::
       本函数此前在此处只留了一段关于高熵 token 的**注释**便直接返回，docstring 却
       声称脱敏「长度≥16 的 base64/hex 疑似密钥」——**文档承诺的能力从未实现**。
       现改为只声明它真正做到的事，把 PII 与密钥检测明确指向
       :mod:`omnicrawler.quality.pii_redaction`（那里才有 Luhn / 身份证加权校验
       与语料级画像）。

       刻意**不**在模块顶层 ``import`` 那个模块：本模块是 ``security`` 的最底层，
       引入对 ``quality`` 的依赖会形成 ``quality ↔ security`` 循环依赖并突破
       ``check_architecture`` 的环预算。需要时由调用方自行导入。
    """
    return redact_url(value)
