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

## ★★ 跳过「指向仓库外」的链接 —— 这一条是必须的

仓里确实有几个链接**刻意**指向仓库之外：

    AGENTS.md                     -> ../README.md、../memory/MEMORY.md
    docs/RELEASE_ACCEPTANCE_*.md  -> ../../user-test-runs/...

它们指的是**工作区根**（不在仓里），文档里已经写明这一点。

★ 第一版没跳过它们，于是：**本机绿、CI 红**。

原因很直接 —— 本机工作区根里恰好有 README.md、memory/、
user-test-runs/，链接真的能打开；而 CI 只检出 OmniCrawler/，
它们的父目录是任意的 runner 工作目录，于是全部判红。

> 判据不能依赖「本机恰好存在」的仓外文件。
> 一个只能在作者机器上绿的守卫，比没有更差。

所以：**目标解析到仓库根之外的，一律跳过**。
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


def _is_inside_repo(target: Path) -> bool:
    """目标是否在仓库根之内。仓外的不归本守卫管。"""
    try:
        target.relative_to(_REPO)
        return True
    except ValueError:
        return False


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
            target = (path.parent / target_part).resolve()
            # ★ 指向仓库外的链接不在本守卫判据范围（见文件开头）。
            #   必须跳过：否则判据会取决于本机工作区里恰好有没有那些文件。
            if not _is_inside_repo(target):
                continue
            scanned += 1
            if not target.exists():
                dangling.append(f"{path.relative_to(_REPO)} -> {link}")

    assert scanned > 0, "一个相对链接都没扫到 —— 正则或范围已失效"
    assert not dangling, "这些相对链接打不开：\n  " + "\n  ".join(dangling)


def test_link_regex_actually_matches() -> None:
    """★ 自身守卫：正则必须能匹配真实链接（否则上面那条因为扫不到而失效）。"""
    sample = "见 [文档](COMPONENTS.md) 与 [`x`](../README.md#top)。"
    found = _LINK.findall(sample)
    assert found == ["COMPONENTS.md", "../README.md#top"], found



def test_links_escaping_the_repo_are_skipped_not_flagged() -> None:
    """★ 放径守卫：仓外目标必须被跳过。

    这条是对「本机绿、CI 红」那次失败的回归保护：当时判据依赖了
    工作区根里恰好存在的文件。
    """
    assert _is_inside_repo(_REPO / "AGENTS.md") is True
    assert _is_inside_repo(_REPO.parent / "README.md") is False
    assert _is_inside_repo(_REPO.parent) is False
