"""现状文档里的**相对链接必须能打开** —— 死链是一种无人呼叫的错误。

## 为什么

`docs/AGENT_GUIDE.md` 曾写着 `[组件体系](../COMPONENTS.md)`。
而 `COMPONENTS.md` 就在 `docs/` 里 —— `../` 多了一层，指向了不存在的位置。

这类错误特别难发现：

- 文本上看不出异常（链接看起来就是个链接）；
- `check_docs_consistency` 只管「文档是否被索引、版本标记是否一致」，不管链接能不能打开；
- 读者点下去 404，而作者不会知道。

## 判据

对**现状文档**（排除 `archive/` 与 `releases/` —— 那里的链接描述的是
历史状态，指向当时的文件是对的）：

- 每个 `[text](relative/path)` 的目标必须存在；
- 跳过 `http(s)://` / `mailto:` / 纯 `#anchor`（外部与本页锚点不在本判据范围）；
- 带 `#fragment` 的链接只比对路径部分。

★ **空集不是通过**：如果一个相对链接都没扫到，说明正则或扫描范围已失效。
"""

from __future__ import annotations

import re
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]

#: 只扫「现状声明」：根目录与 docs/ 下的 markdown。
_SCAN_DIRS = ("docs",)
_SKIP_PARTS = {"archive", "releases"}

_LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")


def _current_docs() -> list[Path]:
    files = [path for path in _REPO.glob("*.md") if path.is_file()]
    for name in _SCAN_DIRS:
        base = _REPO / name
        if not base.is_dir():
            continue
        for path in base.rglob("*.md"):
            if _SKIP_PARTS & set(path.parts):
                continue
            files.append(path)
    return sorted(files)


def _is_external(link: str) -> bool:
    return link.startswith(("http://", "https://", "mailto:", "#"))


def test_no_dangling_relative_links_in_current_docs() -> None:
    """现状文档里的每个相对链接都必须指向存在的文件。"""
    docs = _current_docs()
    assert docs, "一份现状文档都没找到 —— 扫描范围失效"

    dangling: list[str] = []
    scanned = 0
    for path in docs:
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        for match in _LINK.finditer(text):
            link = match.group(1).strip()
            if not link or _is_external(link):
                continue
            target_part = link.split("#", 1)[0]
            if not target_part:
                continue
            scanned += 1
            if not (path.parent / target_part).resolve().exists():
                dangling.append(f"{path.relative_to(_REPO)} -> {link}")

    assert scanned > 0, "一个相对链接都没扫到 —— 正则或范围已失效"
    assert not dangling, "这些相对链接打不开：\n  " + "\n  ".join(dangling)


def test_link_regex_actually_matches() -> None:
    """★ 自身守卫：正则必须能匹配真实链接（否则上面那条因为扫不到而失效）。"""
    sample = "见 [文档](COMPONENTS.md) 与 [`x`](../README.md#top)。"
    found = _LINK.findall(sample)
    assert found == ["COMPONENTS.md", "../README.md#top"], found
