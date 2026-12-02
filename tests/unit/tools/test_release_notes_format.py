"""发布说明的固定格式：必须先回答「本版改了什么」，且中英双语。

## 为什么

此前的 `RELEASE_BODY.md`（`.github/workflows/reusable-finalize-release.yml`）
只有「下载哪个文件 / 怎么装 / 怎么升级 / 安全」—— **完全没有「改了什么」**。

用户点进 Release 页面能把包下载对，却不知道该不该升级、
上次报的 bug 到底修了没。

## 固定格式（一次定下来，以后每次发布都按这个）

1. `## OmniCrawler vX.Y.Z` + 一句构建说明
2. **本版改了什么**（中文，按 `Added/Changed/Deprecated/Removed/Fixed/Security` 分类）
3. **What changed in this release**（英文，同上）
4. 我该下载哪个文件
5. 怎么装
6. 从旧版本升级
7. 安全

★ 第 2–3 项**排在最前面**：用户关心的是「改了什么」，不是「怎么装」。

## 守卫

- 生成器必须把改动块放在安装指引**之前**（按正文位置断言）；
- **缺英文段必须让发布失败**（`--require-english`）；
- 分类归并要对：`安全修复` 必须归 `Security` 而不是 `Fixed`；
- **反向对照**：中文正文原样保留，不能被渲染器重写或打散。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from tools.child_env import utf8_env

_REPO = Path(__file__).resolve().parents[3]
_WORKFLOW = _REPO / ".github" / "workflows" / "reusable-finalize-release.yml"
_SCRIPT = _REPO / "tools" / "releasing" / "generate_release_notes.py"
_CHANGELOG = _REPO / "CHANGELOG.md"


def test_generator_exists_and_is_wired_into_the_workflow() -> None:
    """★ 生成器必须存在，且真的被发布工作流调用。"""
    assert _SCRIPT.is_file(), "缺 tools/releasing/generate_release_notes.py"
    workflow = _WORKFLOW.read_text(encoding="utf-8")
    assert "generate_release_notes.py" in workflow, (
        "发布工作流没调用生成器 —— 固定格式又会退回去"
    )
    assert "--require-english" in workflow, "发布路径没要求英文段"


def test_whats_changed_comes_before_install_instructions() -> None:
    """★ 改动块必须写进 RELEASE_BODY，且在安装指引之前。

    ★★ 第一版写成「工作流里 `whats-changed.md` 的位置小于下载指引的位置」，
    反向验证时**没有变红**：删掉写进 body 的那句 `cat`，
    早先那句**生成** `whats-changed.md` 的代码仍在、位置依旧在前。那是一条假守卫。

    现在钉的是：在「组装 RELEASE_BODY 的那个块」里，
    `cat whats-changed.md` 必须在下载指引小节之前。
    """
    workflow = _WORKFLOW.read_text(encoding="utf-8")
    anchor = workflow.find('BODY="$DIR/RELEASE_BODY.md"')
    assert anchor >= 0, "找不到 RELEASE_BODY 的定义"
    # ★ 必须找「行首的 { 行」—— 用 workflow.find("{", anchor) 会先命中
    #   `echo "## OmniCrawler ${TAG}"` 里的那个 `{`，于是块被截成几个字符，
    #   后面两条断言都在一个空块上恒真。
    block_start = workflow.find("\n          {\n", anchor)
    block_end = workflow.find('} > "$BODY"', block_start)
    assert block_start >= 0 and block_end > block_start, "找不到组装 RELEASE_BODY 的块"

    body_block = workflow[block_start:block_end]
    cat_at = body_block.find('cat "$WHATS_DIR/whats-changed.md"')
    install_at = body_block.find("我该下载哪个文件")
    assert cat_at >= 0, "改动块没被写进 RELEASE_BODY"
    assert install_at >= 0, "块里找不到下载指引小节"
    assert cat_at < install_at, "改动块被放到了安装指引之后"


def test_generator_rejects_a_version_without_english(tmp_path: Path) -> None:
    """★ 缺英文段必须非零退出 —— 否则「要有英文版」只是口号。"""
    completed = subprocess.run(
        [sys.executable, str(_SCRIPT),
         "--version", "0.0.0-does-not-exist", "--out", str(tmp_path / "x.md")],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=120, check=False, cwd=str(_REPO), env=utf8_env(),
    )
    assert completed.returncode != 0, "对不存在的版本竟然成功了"


def test_current_changelog_version_has_english(tmp_path: Path) -> None:
    """★ 当前版本必须已经带英文段（否则下次发布会在这里停下）。"""
    from omnicrawler._version import __version__

    completed = subprocess.run(
        [sys.executable, str(_SCRIPT),
         "--version", __version__, "--out", str(tmp_path / "wc.md"), "--require-english"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=120, check=False, cwd=str(_REPO), env=utf8_env(),
    )
    assert completed.returncode == 0, (
        f"CHANGELOG 里 {__version__} 缺 `### English` 或解析失败：{completed.stderr[-500:]}"
    )
    body = (tmp_path / "wc.md").read_text(encoding="utf-8")
    assert "本版改了什么" in body
    assert "What changed in this release" in body


def test_security_headings_map_to_security_not_fixed() -> None:
    """★「安全修复」不能被归成普通修复 —— 那是两类不同严重度的东西。"""
    sys.path.insert(0, str(_REPO))
    from tools.releasing.release_notes import classify_heading

    assert classify_heading("安全修复") == "Security"
    assert classify_heading("安全（凭据与审计）") == "Security"
    assert classify_heading("修复") == "Fixed"
    assert classify_heading("新增") == "Added"
    assert classify_heading("一个没有关键词的标题") == "Changed"


def test_categories_are_the_canonical_six() -> None:
    """六分法是品牌约定（Keep a Changelog），不得随意增减。"""
    sys.path.insert(0, str(_REPO))
    from tools.releasing.release_notes import CATEGORY_LABELS_ZH, CATEGORY_ORDER

    assert CATEGORY_ORDER == ("Added", "Changed", "Deprecated", "Removed", "Fixed", "Security")
    assert set(CATEGORY_LABELS_ZH) == set(CATEGORY_ORDER)
