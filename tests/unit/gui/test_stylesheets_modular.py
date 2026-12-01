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


def _market_source() -> str:
    """市场页源码（**静态判据**，不构造 QWidget）。

    为什么不实例化 MarketView：它在构造期会起后台 worker（catalog 拉取），
    p.stop 时线程未回收会污染整个 pytest 会话（实测卡住不退出）。
    宽度这类几何性质改用**源码结构**判：单行 QHBoxLayout 里加 N 个以上控件
    是宽度失控的成因，网格化之后自然被这条挡住。
    """
    from pathlib import Path

    root = Path(__file__).resolve().parents[3] / "src" / "omnicrawler" / "gui" / "views"
    return (root / "market.py").read_text(encoding="utf-8")


def test_market_action_buttons_are_not_in_one_row() -> None:
    """详情面板的操作按钮必须分行摆放（单行会把页面最小宽度顶穿）。

    2026-12-01 实测：7 个按钮（安装 / 卸载 / 从本地目录安装… / 切换市场源… /
    启用到当前项目 / 在当前项目禁用 / 校验）挤在一行，按钮最小宽度合计约 632px，
    把页面 minimumSizeHint 顶到 **1163px**；而主窗口 1180 - 导航 190 = **990px**，
    ⇒ 默认窗口一打开右侧就被裁掉 173px，且页面当时没有滚动容器兜底。

    判据：这些按钮的 addWidget 必须带**行列坐标**（网格），不能是无参的单行添加。
    """
    source = _market_source()
    import re

    # 7 个动作按钮都必须在 btn_grid 上按 (row, col) 添加
    for name in (
        "_install_btn", "_uninstall_btn", "_verify_btn",
        "_local_install_btn", "_switch_source_btn",
        "_enable_btn", "_disable_btn",
    ):
        pattern = re.escape(f"btn_grid.addWidget(self.{name},")
        assert re.search(pattern, source), (
            f"{name} 没有按网格坐标添加到 btn_grid —— 单行摆放会把页面最小宽度顶穿，"
            "默认窗口下右侧内容被静默裁掉。"
        )


def test_market_page_wraps_content_in_a_scroll_area() -> None:
    """页面必须自带滚动容器：字号放大到 150% 时靠滚动而不是裁切。

    只把最小宽度压下去不够 —— 150% 字号下内容本来就更宽（实测 1037px > 990px）。
    有 QScrollArea 才能保证「看不到的部分可以滚出来」，与 login_session 同处理。
    """
    source = _market_source()
    assert "QScrollArea()" in source, "市场页没有 QScrollArea —— 窄窗口 / 大字号下内容会被裁切"
    assert "scroll.setWidget(content)" in source, "QScrollArea 建了但没挂内容控件"
    assert "setWidgetResizable(True)" in source, "QScrollArea 未开启 setWidgetResizable"


def _code_only(path) -> str:
    """去掉 Python 注释后的源码。

    ★ 必须剥注释：本文件的守卫已经**三次**踩到同一个坑 ——
      「实测 QLabel#mutedLabel = 14px」「修法用 AdjustToMinimumContentsLengthWithIcon」
      这类说明文字本身就是被断言的字符串，于是把实现改坏、守卫仍然绿。
      判据要看**代码**，不看注释。
    """
    import re

    text = path.read_text(encoding="utf-8")
    # 去掉整行注释与行尾注释（不处理字符串内的 # —— 本用例断言的都是调用名，不含 #）
    return re.sub(r"#.*$", "", text, flags=re.MULTILINE)


def test_dialog_declared_size_fits_its_content() -> None:
    """对话框声明尺寸不得小于内容自身尺寸（否则打开即被 Qt 撑大）。

    2026-12-01 实测两处：

    .. code-block:: text

       IdentityDialog      声明 520x480   内容 minHint 415x626  => 打开即成 520x626
       MarketSourcesDialog 声明 720x420   内容 minHint 1000x328 => 打开即成 1000x420

    都不会报错，只是「一打开就比你设计的宽/深」：小屏上超出屏幕，
    用户看不到底部按钮。

    成因不同，修法也不同：
    - IdentityDialog：三块纵向堆叠无压缩余地 ⇒ 加 QScrollArea；
    - MarketSourcesDialog：QComboBox 按最长条目完整宽度撑开自身 minimumSizeHint
      ⇒ 改 AdjustToMinimumContentsLengthWithIcon + 完整文案进 tooltip。

    ★ 写成**源码静态判据**而不是真构造：这两个对话框构造期会做 IO（读配置 /
      拉源列表），在 pytest 里会挂住会话（实测跑一半不动）。
    """
    from pathlib import Path

    views = Path(__file__).resolve().parents[3] / "src" / "omnicrawler" / "gui" / "views"

    identity = _code_only(views / "identity_dialog.py")
    assert "resize(520, 480)" in identity, "IdentityDialog 声明尺寸变了，请同步本用例"
    assert "QScrollArea()" in identity, (
        "IdentityDialog 没有 QScrollArea —— 内容 minHint 高 626px 而声明只有 480px，"
        "打开时会被 Qt 撑到 626px（小屏超出屏幕）。"
    )

    sources = _code_only(views / "market_sources_dialog.py")
    assert "resize(720, 420)" in sources, "MarketSourcesDialog 声明尺寸变了，请同步本用例"
    assert "SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon" in sources, (
        "MarketSourcesDialog 的说明下拉没有限制最小内容长度 —— 它会按最长条目"
        "（约 978px）撑开对话框，实际打开宽度 1000px 而声明只有 720px。"
    )
    assert "setMinimumContentsLength(" in sources, (
        "只设 SizeAdjustPolicy 而不设 minimumContentsLength 不生效。"
    )
