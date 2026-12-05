"""站点 AI / 索引声明的**只读**解析（Content-Signal / X-Robots-Tag / meta robots）。

## 为什么需要它

本产品是数据采集平台，而站点正在用三条通道表达「我的内容能不能被拿去训练 / 能不能进索引」：

* `Content-Signal: ai-train=no, ai-input=no, search=yes` —— HTTP 响应头（**草案**，字段会变）；
* `X-Robots-Tag: noindex, noai, noimageai` —— HTTP 响应头（RFC 9309 之外的扩展指令）；
* `<meta name="robots" content="noindex, noai">` —— HTML 文档内。

2026-12-05 实测：这三类字面量在本仓**零命中** —— 站点明确拒绝，我们既不读也不记，
于是交付物里的合规叙述（`quality/training_content_summary`）无法覆盖真实行为。

## ★★ 判据：只记录与提示，**不自动拒绝**

1. **不自动拒绝**：用户是显式授权方（他配置了 seeds、域名白名单、凭据）。
   采集端擅自按草案字段拒绝，会与用户授权直接冲突，且用户无从解释
   「为什么这个站一条都没抓」。
2. **不是标准**：`Content-Signal` 不是 IETF 标准，`aipref` 仍是草案 ——
   字段名与取值都可能变。所以解析刻意写成**宽松匹配 + 未知键原样保留**：
   认不出的字段也要留痕，**丢掉的声明等于没读**。
3. **必须留痕**：读到的声明要落审计事件与交付物摘要，让「我们看到了什么」
   可被第三方核对 —— 记录不等于遵守，但不记录等于隐瞒。

## 边界

本模块**只解析**，不发请求、不读文件、不做任何放行判定。
判定权始终在 `RobotsPolicy.allowed`（robots 的 Allow/Disallow）与用户授权手里。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

LOGGER = logging.getLogger(__name__)

#: `Content-Signal` 的键值对：`ai-train=no` / `search=yes`。
#:
#: ★ 宽松匹配：键名允许字母数字与 `-` / `_` / `.`（草案字段可能改名），
#:   值同样宽松。**未知键原样保留** —— 认不出的字段也要留痕，
#:   否则「字段一变我们就当站点没说过话」，那比不读更糟。
_CONTENT_SIGNAL_PAIR = re.compile(r"(?i)([a-z][a-z0-9_.-]*)\s*=\s*([a-z0-9_.+-]+)")

#: `<meta ...>` 标签（宽松：属性顺序、单双引号、无引号都认）。
_META_TAG = re.compile(r"(?is)<meta\b[^>]*>")
_META_ATTR = re.compile(r"""(?is)\b(name|content)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""")

#: 认作「机器人指令」的 `meta name`：`robots` / 任意 `*bot`。
#: 宽松但有界 —— 不认任意 `name`（那会把 `viewport` 之类全部当成声明）。
_META_ROBOTS_NAME = re.compile(r"(?i)^(robots|[a-z0-9_.-]*bot)$")

#: 单个头部值 / 指令串的扫描上限。声明来自**不可信响应**，不能让一个超长值把内存吃光。
_MAX_VALUE_LENGTH = 512
#: 单份文档最多认多少个 `<meta>` 标签（其余忽略）。同样是无界输入的护栏。
_MAX_META_TAGS = 64

#: 表示「否」的取值（大小写已归一）。
_NEGATIVE_VALUES = frozenset({"no", "false", "0", "none", "off"})

#: 语义已知的 `Content-Signal` 键（**只用于提示文案**；未知键照样保留）。
#: ★ 草案字段可能增删，所以这里只是「认识的名字」，不是白名单。
_KNOWN_CONTENT_SIGNAL_KEYS = frozenset({"ai-train", "ai-input", "search"})


def parse_content_signal(value: str) -> dict[str, str]:
    """`"ai-train=no, search=yes"` → `{"ai-train": "no", "search": "yes"}`。

    判据：

    * 键值都归一为小写；
    * 同名键**先出现者胜**（与 HTTP 头「首个声明生效」的直觉一致）；
    * **未知键原样保留**（草案字段可能变，认不出不等于不存在）；
    * 认不出形态的片段直接跳过 —— 一条坏声明不该让整条头失效。
    """
    if not value:
        return {}
    declared: dict[str, str] = {}
    for name, state in _CONTENT_SIGNAL_PAIR.findall(str(value)[:_MAX_VALUE_LENGTH]):
        key = name.strip().lower()
        parsed = state.strip().lower()
        if not key or not parsed:
            continue
        declared.setdefault(key, parsed)
    return declared


def parse_directives(value: str) -> tuple[str, ...]:
    """`"noindex, noai, Googlebot: noimageai"` → `("noindex", "noai", "googlebot:noimageai")`。

    * 小写、去重、**保序**（顺序是站点声明的先后，丢了就还原不了原文）；
    * `bot: directive` 这种前缀形态压成 `bot:directive` ——
      保留前缀才能区分「这条是给谁的」，不把别的爬虫的指令算到我们头上；
    * 认不出的片段跳过，不抛异常（值来自不可信响应）。
    """
    if not value:
        return ()
    directives: list[str] = []
    for chunk in re.split(r"[,\n]+", str(value)[:_MAX_VALUE_LENGTH]):
        token = " ".join(chunk.split()).strip().lower()
        if not token:
            continue
        token = re.sub(r"\s*:\s*", ":", token)
        if token and token not in directives:
            directives.append(token)
    return tuple(directives)


def parse_meta_robots(html: str) -> tuple[str, ...]:
    """从 HTML 里扫 `<meta name="robots" content="...">`（及 `*bot` 变体）。

    用正则而不是 HTML 解析器：声明可能在被截断 / 畸形文档里，
    解析器一失败就什么都读不到，而「读不到」在这里等于「站点没说过话」。
    """
    if not html:
        return ()
    directives: list[str] = []
    scanned = 0
    for match in _META_TAG.finditer(str(html)):
        scanned += 1
        if scanned > _MAX_META_TAGS:
            LOGGER.debug("meta 声明超过扫描上限（%d），其余忽略", _MAX_META_TAGS)
            break
        attributes: dict[str, str] = {}
        for name, double, single, bare in _META_ATTR.findall(match.group(0)):
            attributes[name.lower()] = (double or single or bare or "").strip()
        if not _META_ROBOTS_NAME.match(attributes.get("name", "")):
            continue
        for directive in parse_directives(attributes.get("content", "")):
            if directive not in directives:
                directives.append(directive)
    return tuple(directives)


@dataclass(frozen=True, slots=True)
class RobotsSignals:
    """一份站点声明。`content_signal` 是键值表，`directives` 是指令序列。

    ★ 这是一个**纯记录对象**：它没有任何「是否放行」的语义，
    调用方拿它只能记录、提示、写审计。
    """

    content_signal: dict[str, str] = field(default_factory=dict)
    directives: tuple[str, ...] = ()

    @property
    def is_empty(self) -> bool:
        return not self.content_signal and not self.directives

    def merge(self, other: RobotsSignals | None) -> RobotsSignals:
        """合并两份声明（响应头 + 文档内）。同名键/指令**先出现者胜**。"""
        if other is None:
            return self
        content_signal = dict(self.content_signal)
        for key, value in other.content_signal.items():
            content_signal.setdefault(key, value)
        directives = list(self.directives)
        for item in other.directives:
            if item not in directives:
                directives.append(item)
        return RobotsSignals(content_signal, tuple(directives))

    def _directive_bare(self) -> tuple[str, ...]:
        """去掉 `bot:` 前缀后的指令名（用于「有没有声明 noai/noindex」的判断）。"""
        return tuple(item.rsplit(":", 1)[-1] for item in self.directives)

    def ai_training_declined(self) -> bool:
        """站点是否**声明**了「不要用于 AI 训练」。

        ★ 只用于提示与留痕，**不参与任何放行判定**（见模块 docstring 的三条判据）。
        """
        for key, value in self.content_signal.items():
            normalized = key.replace("_", "-")
            if normalized in {"ai-train", "aitrain", "ai-training"} and value in _NEGATIVE_VALUES:
                return True
        return any(item in {"noai", "noimageai"} for item in self._directive_bare())

    def indexing_declined(self) -> bool:
        """站点是否**声明**了「不要进索引」。同样只用于提示。"""
        return any(item in {"noindex", "none"} for item in self._directive_bare())

    def to_dict(self) -> dict[str, Any]:
        """可 JSON 序列化的形态（落审计事件与交付物摘要用）。"""
        return {
            "content_signal": dict(self.content_signal),
            "directives": list(self.directives),
            "ai_training_declined": self.ai_training_declined(),
            "indexing_declined": self.indexing_declined(),
        }


def header_items(headers: Any) -> list[tuple[str, str]]:
    """把头容器摊平成 `[(名字, 值)]`；认不出返回空列表（不猜、不抛）。

    ★ 接受两种形态：带 `items()` 的容器（`dict` / `email.message.Message`）
    与**已经摊平的 `[(名字, 值)]` 序列**。后者必须支持 —— 同名响应头可以出现多次
    （`X-Robots-Tag` 就是典型），先转成 dict 会让后者**覆盖**前者，
    等于把站点的一条声明悄悄丢掉。
    """
    if headers is None or isinstance(headers, (str, bytes)):
        return []
    if isinstance(headers, (list, tuple)):
        pairs: list[Any] = list(headers)
    else:
        items = getattr(headers, "items", None)
        if not callable(items):
            return []
        try:
            pairs = list(items())
        except Exception:  # noqa: BLE001 - 头容器来自不可信响应，取不到就当没有声明
            LOGGER.debug("响应头无法枚举，按无声明处理", exc_info=True)
            return []
    flattened: list[tuple[str, str]] = []
    for pair in pairs:
        try:
            key, value = pair
        except (TypeError, ValueError):
            continue
        flattened.append((str(key), str(value or "")))
    return flattened


def signals_from_headers(headers: Any) -> RobotsSignals:
    """从响应头读 `Content-Signal` 与 `X-Robots-Tag`。

    头容器可能是 `dict`，也可能是 `email.message.Message`（`urllib` 的响应头）
    —— 两者都只要求能 `items()`，认不出就返回空声明（不猜）。
    """
    content_signal: dict[str, str] = {}
    directives: list[str] = []
    for name, value in header_items(headers):
        header = name.strip().lower()
        text = str(value or "")
        if header == "content-signal":
            for key, state in parse_content_signal(text).items():
                content_signal.setdefault(key, state)
        elif header == "x-robots-tag":
            for item in parse_directives(text):
                if item not in directives:
                    directives.append(item)
    return RobotsSignals(content_signal, tuple(directives))


def signals_from_html(html: str) -> RobotsSignals:
    """从 HTML 文档里读 `<meta name="robots">`。"""
    return RobotsSignals({}, parse_meta_robots(html))


def signals_from_robots_text(text: str) -> RobotsSignals:
    """从 robots.txt 正文里读 `Content-Signal:` 行。

    ★ 草案把 `Content-Signal` 定义成 **HTTP 响应头**；但已有站点把它镜像写进
    robots.txt。这里按「宽松匹配 + 未知键保留」一并读，**只记录不拒绝**。
    """
    content_signal: dict[str, str] = {}
    for raw in str(text or "").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        key, _, value = line.partition(":")
        if key.strip().lower() != "content-signal":
            continue
        for name, state in parse_content_signal(value).items():
            content_signal.setdefault(name, state)
    return RobotsSignals(content_signal, ())
