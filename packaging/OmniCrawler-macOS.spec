# -*- mode: python ; coding: utf-8 -*-
#
# macOS 便携包 PyInstaller 规格（GUI + CLI + worker + Chromium）。
# 构建逻辑见 build_macos.sh。与 Linux 规格的差异：
#   - GUI 以 .app bundle 交付（BUNDLE），CLI/worker 两个 console 入口放进
#     Contents/MacOS，保持"双击 GUI / 终端用 CLI"两种启动方式。
#   - 不打包 OCR 运行时：Tesseract 由 Homebrew 提供，PaddleOCR 模型按需下载。

from pathlib import Path
import sys
import tomllib

from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_submodules, copy_metadata


project_root = Path(SPECPATH).parent
src_root = project_root / "src"
packaging_root = project_root / "packaging"
sys.path.insert(0, str(src_root))

from omnicrawler.runtime.stdlib_bundle import stdlib_hiddenimports

# B12-004：bundle 版本从 pyproject.toml 读取，不再硬编码（防发布时 info.plist
# 与包版本漂移）。bump_version.py 更新版本时 spec 无需手工同步。
_bundle_version = str(
    tomllib.loads((project_root / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
)

datas = [
    (str(src_root / "omnicrawler" / "templates"), "omnicrawler/templates"),
    (str(src_root / "omnicrawler" / "gui" / "templates"), "omnicrawler/gui/templates"),
    (str(src_root / "omnicrawler" / "gui" / "help"), "omnicrawler/gui/help"),
    (str(src_root / "omnicrawler" / "gui" / "branding"), "omnicrawler/gui/branding"),
    (str(src_root / "omnicrawler" / "fetching" / "stealth.min.js"), "omnicrawler/fetching"),
    # 只带公开说明，勿递归收集用户本地插件工作目录。
    (str(project_root / "plugins" / "README.md"), "plugins"),
    (str(project_root / "locale"), "omnicrawler/locale"),
]
hiddenimports = sorted(set(collect_submodules("omnicrawler") + collect_submodules("keyring.backends")))
excludes = [
    "paddle", "paddleocr", "paddlex", "cv2", "torch", "torchvision",
    "pyarrow", "duckdb", "scrapy", "redis", "selenium", "psycopg", "opensearchpy",
    # ★ W4.1（2026-09-16，CI 实测）：**排除 nltk**。它是 `crawl4ai` 的依赖、产品源码零引用，
    #   但 PyInstaller 会为它装一个**启动运行时钩子**（pyi_rth_nltk）—— 该钩子在冻结包里
    #   一启动就抛 `AttributeError: http.client has no attribute HTTPSConnection`，
    #   导致 **打出来的 app 任何调用都起不来**（macOS 构建的冒烟就这样崩的）。
    #   排除它即可移除钩子；冻结包是否仍能 HTTPS，由构建脚本里既有的
    #   `capabilities --verify-imports` 冒烟回答（ssl 不可用会当场失败）。
    "nltk",
    # ★ Q1 试点（2026-09-23 维护者拍板）：QML 橱窗页保留**代码**、发布包**不打包**——
    #   排除三个 QML 模块后，PyInstaller 不再收集 Qt6Qml/Qt6Quick/Qt6QuickWidgets/
    #   Qt6ShaderTools DLL 与 PySide6/qml 目录（合计 ≈45 MB）。冻结包里橱窗页
    #   显式降级（qml_showcase.qml_available 判 ImportError 或页面文件缺失）。
    "PySide6.QtQml", "PySide6.QtQuick", "PySide6.QtQuickWidgets",
    # 条目 1：产品源码零 import WebEngine——login_session.py 明确否决内嵌
    # （百 MB 级依赖 + 与爬取引擎不同核 ⇒ 指纹不一致），改用外部浏览器。
    # PyInstaller 的三个 WebEngine hook 会连带收集 Qt6WebEngineCore.dll
    # （本地实测 194.0 MiB）与 resources/ 下 WebEngine 数据（约 97.9 MiB）。
    # 守卫：tests/unit/tools/test_portable_spec_qtwebengine.py
    "PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets",
    "PySide6.QtWebEngineQuick",
]

_lxml_datas, _lxml_binaries, _lxml_hidden = collect_all("lxml")
datas += _lxml_datas
datas += copy_metadata("lxml")
_pw_datas, _pw_binaries, _pw_hidden = collect_all("playwright")
datas += _pw_datas
hiddenimports = sorted(set(hiddenimports + _pw_hidden + _lxml_hidden))

# ★ W4.1（2026-09-16，CI 实测 macOS 便携包启动即崩）：
#   `nltk/pathsec.py` 在**模块顶层**用 `http.client.HTTPSConnection`，而该名字
#   **只在 `ssl` 能导入时才由 CPython 定义** ⇒ 冻结包里缺 `ssl`/`_ssl` 时，
#   PyInstaller 的 nltk 运行时钩子（pyi_rth_nltk）一启动就抛 AttributeError、整个 app 起不来。
#   显式声明：三平台一起修（Win/Linux 的构建 job 只构建、不启动产物，所以此前只有 macOS 暴露）。
for _light_pkg in ("docx", "pptx"):
    datas += collect_data_files(_light_pkg)
    hiddenimports += collect_submodules(_light_pkg)

hiddenimports = sorted(set(hiddenimports + ["ssl", "_ssl"]))
hiddenimports = sorted(set(hiddenimports + stdlib_hiddenimports()))

common = dict(
    pathex=[str(src_root)], binaries=_lxml_binaries + _pw_binaries, datas=datas,
    hiddenimports=hiddenimports, hookspath=[], hooksconfig={}, runtime_hooks=[],
    excludes=excludes, noarchive=False,
)

gui_analysis = Analysis([str(packaging_root / "gui_entry.py")], **common)
gui_pyz = PYZ(gui_analysis.pure)
gui_exe = EXE(
    gui_pyz, gui_analysis.scripts, [], exclude_binaries=True, name="OmniCrawler",
    debug=False, bootloader_ignore_signals=False, strip=False, upx=False, console=False,
    disable_windowed_traceback=False,
)

cli_analysis = Analysis([str(packaging_root / "cli_entry.py")], **common)
cli_pyz = PYZ(cli_analysis.pure)
# CLI exe 名不能用 omnicrawler（与 GUI OmniCrawler 在 APFS 大小写不敏感下冲突，
# 同 Windows；见 OmniCrawler.spec 注释）。用 omnicrawler-cli 区分。
cli_exe = EXE(
    cli_pyz, cli_analysis.scripts, [], exclude_binaries=True, name="omnicrawler-cli",
    debug=False, bootloader_ignore_signals=False, strip=False, upx=False, console=True,
    disable_windowed_traceback=False,
)

worker_analysis = Analysis([str(packaging_root / "worker_entry.py")], **common)
worker_pyz = PYZ(worker_analysis.pure)
worker_exe = EXE(
    worker_pyz, worker_analysis.scripts, [], exclude_binaries=True,
    name="omnicrawler-worker", debug=False, bootloader_ignore_signals=False,
    strip=False, upx=False, console=True, disable_windowed_traceback=False,
)

# macOS 标准结构：COLLECT 收集全部 EXE + binaries + datas，再由 BUNDLE 包装成 .app。
# 直接 BUNDLE(3×EXE) 会缺 Contents/Frameworks（Python.framework 属 binaries 不会被
# 放置）→ PYI-5670/PYI-43699（2026-08-16 v0.9.0/v0.9.1 CI 确认）。
coll = COLLECT(
    gui_exe, cli_exe, worker_exe,
    gui_analysis.binaries, cli_analysis.binaries, worker_analysis.binaries,
    gui_analysis.datas, cli_analysis.datas, worker_analysis.datas,
    strip=False, upx=False, name="OmniCrawler",
)

app = BUNDLE(
    coll,
    name="OmniCrawler.app",
    icon=str(src_root / "omnicrawler" / "gui" / "branding" / "omnicrawler.icns"),
    bundle_identifier="com.omnicrawler.desktop",
    info_plist={
        "CFBundleName": "OmniCrawler",
        "CFBundleDisplayName": "OmniCrawler",
        "CFBundleShortVersionString": _bundle_version,
        "CFBundleVersion": _bundle_version,
        "LSMinimumSystemVersion": "11.0",
        "NSHighResolutionCapable": True,
        "NSHumanReadableCopyright": "Apache-2.0",
    },
)
