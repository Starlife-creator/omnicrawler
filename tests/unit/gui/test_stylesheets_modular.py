"""Tests for modular GUI stylesheets package & QSS compilation caching."""

from __future__ import annotations

import importlib.util

import pytest

pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("PySide6") is None,
    reason="Stylesheet tests require PySide6",
)


def test_modular_stylesheet_renders_all_sections_and_caches_by_tokens_and_scale() -> None:
    from omnicrawler.gui.design_system import _cached_stylesheet, stylesheet, theme_tokens

    _cached_stylesheet.cache_clear()
    light = theme_tokens("light")
    dark = theme_tokens("dark")

    qss_light_100 = stylesheet(light, scale=100)
    qss_light_100_again = stylesheet(light, scale=100)
    qss_dark_125 = stylesheet(dark, scale=125)

    assert qss_light_100 is qss_light_100_again
    assert qss_light_100 != qss_dark_125
    for selector in (
        "QMainWindow",
        "QPushButton",
        "QTableView",
        "QListWidget#mainNavigation",
        "QDialog#commandPaletteDialog",
        "QGroupBox",
    ):
        assert selector in qss_light_100
    info = _cached_stylesheet.cache_info()
    assert info.hits >= 1


def test_every_shared_label_objectname_is_styled_globally() -> None:
    """共享的 objectName 必须在**全局**样式表里定义，不能只写在某个页面的局部样式表里。

    这一类缺陷实测出现过两次（2026-12-01）：

    1. pageTitle / sectionTitle / sectionSubtitle —— 10+ 个页面在用，
       样式却只写在 task_canvas.py 的页面局部样式表里；
    2. mutedLabel / detailTitle —— 4~7 个页面在用，同样只在
       market.py / template_market.py / professional_review.py 里定义。

    后果是**静默的**：Qt 的局部样式表不外溢到兄弟页面，于是没有那份副本的页面
    退化成正文 14px / 正文色。实测差值（offscreen 渲染真实 QLabel）：

    .. code-block:: text

       mutedLabel    期望 12px #566b63   实际 14px #11241e
       detailTitle   期望 18px 600      实际 14px 400

    这条守卫只做**静态判据**（不需要启动 Qt）：扫描 gui 下所有
    setObjectName("…") 的使用点，凡在 2 个以上文件里出现的名字，
    就必须在 stylesheets/ 里出现。

    为什么门槛是「3 个以上文件」而不是「全部」：
    - 只在一个页面用的名字（如 advancedSummary）留在局部是对的，全局铺开是污染；
    - 恰好 2 个文件的，很可能是**同一个控件树的 mixin**（summaryText / badge 就
      同时出现在 task_canvas.py 与它的 DraftAreaMixin / IntentAreaMixin 里），
      它们共享父控件的局部样式表，不需要（也不该）提到全局。
    """
    import re
    from pathlib import Path

    from omnicrawler.gui.design_system import stylesheet, theme_tokens

    gui_root = Path(__file__).resolve().parents[3] / "src" / "omnicrawler" / "gui"
    assert gui_root.is_dir(), f"找不到 GUI 源码目录: {gui_root}"

    # (1) 收集每个 objectName 被哪些**非样式表**文件使用
    used_in: dict[str, set[str]] = {}
    stylesheet_files: list[Path] = []
    for path in gui_root.rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        if "stylesheets" in path.parts:
            stylesheet_files.append(path)
            continue
        text = path.read_text(encoding="utf-8")
        for match in re.finditer(r'setObjectName\(\s*"([A-Za-z][A-Za-z0-9_]*)"\s*\)', text):
            used_in.setdefault(match.group(1), set()).add(path.name)

    assert stylesheet_files, "没找到 stylesheets/ 目录 —— 路径推算可能失效"
    assert used_in, "没扫描到任何 setObjectName —— 正则或路径可能失效"

    # (2) 全局 QSS 里出现过的名字
    #
    # ★ 必须先剥掉 QSS 注释再扫。样式表是 f-string，块注释原样进了结果字符串，
    #   于是一句「实测 QLabel#mutedLabel = 14px」的说明文字会被当成"已定义"。
    #   本守卫第一版就这样假通过：把 mutedLabel 的规则整段删掉，它仍然绿。
    qss = stylesheet(theme_tokens("light"), scale=100)
    qss_no_comments = re.sub(r"/\*.*?\*/", " ", qss, flags=re.DOTALL)
    assert "/*" not in qss_no_comments, "QSS 注释剥离不完整 —— 判据会读到注释文字"
    global_names = set(re.findall(r"#([A-Za-z][A-Za-z0-9_]*)", qss_no_comments))

    # (3) 判据：跨 2+ 文件使用的名字必须有全局规则
    shared = {name: files for name, files in used_in.items() if len(files) >= 3}
    # 下限只用来抓「扫描器失效」（正则写坏、路径算错会得到 0~2 个）。
    # 不写死成当前值：清理掉一处重复定义会让共享名字**变少**，那是好事，
    # 不该因此判红。现状：muted / sectionTitle / sectionSubtitle /
    # detailTitle / pageTitle / mutedLabel 六个。
    assert len(shared) >= 5, (
        f"只找到 {len(shared)} 个跨 3+ 文件的 objectName —— 扫描范围可能失效"
    )
    missing = sorted(name for name in shared if name not in global_names)
    assert not missing, (
        f"这些 objectName 被多个页面使用，却没有全局样式（会退化成正文大小）：{missing}\n"
        "把它们加进 src/omnicrawler/gui/stylesheets/_base.py，"
        "并删掉各页面里的重复副本 —— 同一名字必须对应同一层级。"
    )
