"""发布说明（Release Notes）的**固定格式** —— 解析与渲染。

## 为什么要有它

此前的发布说明（`.github/workflows/reusable-finalize-release.yml` 里的
`RELEASE_BODY.md`）只有「下载哪个文件 / 怎么装 / 怎么升级 / 安全」——
**完全没有「改了什么」**。用户点进 Release 页面只能看到怎么下载，
看不到这个版本到底修了什么、加了什么。

## 取舍

1. **真源是 `CHANGELOG.md`**，不另写一份。已有 `check_changelog_released` 保证
   发布时该版本段存在且 `## Unreleased` 已清空。
2. **英文部分必须人写**（`### English` 段）。本不做机器翻译：
   质量不可控，而且翻错的「修了什么」比没有更糟。缺了就在发布路径上判红。
3. **不重排人已写的内容**：按 CHANGELOG 的原顺序输出，
   只把 `###` 标题归并到固定分类（见 `_HEADING_KEYWORDS`）。

## 分类

Keep a Changelog 的六分法：Added / Changed / Deprecated / Removed / Fixed / Security。

CHANGELOG 里的中文标题形形色色（实测 71 种），所以这里用**关键词归并**而不是
要求作者重写历史。归不了的落 `Changed`（最宽的一类）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

#: 固定分类顺序 —— 代码展示顺序与语义都以此为准。
CATEGORY_ORDER = ("Added", "Changed", "Deprecated", "Removed", "Fixed", "Security")

CATEGORY_LABELS_ZH = {
    "Added": "新增",
    "Changed": "变更",
    "Deprecated": "即将废弃",
    "Removed": "移除",
    "Fixed": "修复",
    "Security": "安全",
}

#: 中文标题关键词 → 分类。**顺序有意义**：先匹配的先归。
#: 安全排最前 ——「安全修复」不能被归成普通修复。
_HEADING_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Security", ("安全", "security", "漏洞", "CVE")),
    ("Added", ("新增", "新功能", "added")),
    ("Removed", ("移除", "删除", "剔除", "removed")),
    ("Deprecated", ("废弃", "即将", "deprecat")),
    ("Fixed", ("修复", "fix", "修正", "修差")),
)

#: 英文段的标题标记（不参与中文段渲染）。
ENGLISH_HEADING = "English"


@dataclass(slots=True)
class VersionSection:
    """CHANGELOG 里一个版本段的解析结果。"""

    version: str
    date: str = ""
    #: 分类 → [段落/列表线的 markdown]
    groups: dict[str, list[str]] = field(default_factory=dict)
    #: `### English` 段的原文（不含标题行）。
    english: list[str] = field(default_factory=list)
    #: 版本标题之后、第一个 `###` 之前的正文（本仓的版本段常有这段总述）。
    #: ★ 2026-12-03：此前它被**静默丢弃** —— 实测「这一版集中修复了若干问题」那一整段不见了。
    preamble: list[str] = field(default_factory=list)

    def has_any_change(self) -> bool:
        return bool(self.preamble) or any(items for items in self.groups.values())


def classify_heading(heading: str) -> str:
    """把 CHANGELOG 里任意中英标题归到六类之一（默认 `Changed`）。"""
    text = heading.strip()
    for category, keywords in _HEADING_KEYWORDS:
        if any(keyword.casefold() in text.casefold() for keyword in keywords):
            return category
    return "Changed"


_VERSION_HEADING = re.compile(
    r"^##\s+(?P<version>\d+\.\d+\.\d+)(?:\s+-\s+(?P<date>\d{4}-\d{2}-\d{2}))?\s*$"
)


def parse_version_section(changelog_text: str, version: str) -> VersionSection | None:
    """从 CHANGELOG 文本里取出 `version` 的段。不存在返回 `None`。"""
    lines = changelog_text.replace("\r\n", "\n").split("\n")
    start = None
    date = ""
    for index, line in enumerate(lines):
        match = _VERSION_HEADING.match(line.strip())
        if match and match.group("version") == version:
            start = index
            date = match.group("date") or ""
            break
    if start is None:
        return None

    end = next(
        (i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")),
        len(lines),
    )

    section = VersionSection(version=version, date=date)
    current_category: str | None = None
    in_english = False
    seen_heading = False
    buffer: list[str] = []

    def flush() -> None:
        if current_category is None:
            return
        chunk = "\n".join(buffer).strip("\n")
        if chunk.strip():
            section.groups.setdefault(current_category, []).append(chunk)

    for raw in lines[start + 1:end]:
        if raw.startswith("### "):
            if not seen_heading:
                # 第一个 `###` 之前的那段总述归 preamble，不能打散到第一个分类里。
                section.preamble = [line for line in buffer if line.strip()]
                seen_heading = True
            flush()
            buffer = []
            heading = raw[4:].strip()
            in_english = heading.casefold() == ENGLISH_HEADING.casefold()
            current_category = None if in_english else classify_heading(heading)
            continue
        if in_english:
            section.english.append(raw)
        else:
            buffer.append(raw)
    if not seen_heading:
        # 版本段里**没有任何 `###`**：那些内容也是变更说明，不能丢。
        # ★ 实测：此前这种版本段返回空字符串 ⇒ 发布说明少了整段。
        section.preamble = [line for line in buffer if line.strip()]
        buffer = []
    flush()

    while section.english and not section.english[0].strip():
        section.english.pop(0)
    while section.english and not section.english[-1].strip():
        section.english.pop()
    return section


def missing_english(section: VersionSection) -> bool:
    """该版本段是否缺 `### English`（或它是空的）。"""
    return not any(line.strip() for line in section.english)


def render_whats_changed(section: VersionSection, *, heading_level: str = "###") -> str:
    """渲染「这个版本改了什么」的中英双语块。

    中文在前、英文在后 —— 中文用户不用往下翻，
    英文用户也能找到自己的那一段。
    """
    if not section.has_any_change():
        return ""
    out: list[str] = [f"{heading_level} 本版改了什么", ""]
    if section.preamble:
        out.extend(section.preamble)
        out.append("")
    for category in CATEGORY_ORDER:
        chunks = section.groups.get(category)
        if not chunks:
            continue
        out.append(f"**{CATEGORY_LABELS_ZH[category]}**")
        out.append("")
        for chunk in chunks:
            out.append(chunk)
            out.append("")
    if section.english:
        out.append(f"{heading_level} What changed in this release")
        out.append("")
        out.extend(section.english)
        out.append("")
    return "\n".join(out).rstrip() + "\n"
