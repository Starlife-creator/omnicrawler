"""应用级市场源：**不绑任务**、不因「没有项目配置」而拒开。

## 这些用例守的是什么（2026-12-01 用户实测反馈）

用户装 1.2.2 便携包后反馈：

> 点击管理员时，并没有弹出任何和这个市场源有关的界面，而是弹出来一条提示，
> 请配置什么什么东西。但是市场源理论上来说应该和草稿不一样，它不是绑定到
> 单个任务上的，应该和应用绑定。

判据分两层：

1. **数据层**：应用级源能存能读；与项目级源合并不丢源、同 URL 以应用级为准；
2. **装配层**：对话框在 ``config_path=None`` 时能打开、能加源 —— 这一条
   必须穿过真实对话框，只测 ``save_app_sources`` 是叶子测试（把入口的
   「先保存项目」判断装回去，它仍然全绿）。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from omnicrawler.services import app_market_sources as ams


@pytest.fixture()
def isolated_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """把应用数据根指到 tmp，避免写进真实用户目录。

    ★ 只设 ``OMNICRAWL_INSTALL_ROOT`` **不够**，有两个坑（都实测踩到）：
    *
    * ``portable_data_root()`` 带 ``@lru_cache(maxsize=1)`` —— 改环境变量不会让
      已缓存的解析结果失效；
    * 更关键：本仓根有 ``PORTABLE.flag``，于是真实运行态的数据根**就是仓库根**
      （`.omnicrawler/` 落在仓库里）。若只改 env 而不改解析结果，用例会写进
      **仓库内的真实数据根**，并且互相串味（实测：前一条写入的源被后一条
      「缺失文件」用例读到）。

    因此这里直接替换 ``portable_data_root`` 函数本身 —— 判据是「被测模块拿到的
    数据根是 tmp」，而不是「我设了某个环境变量」。
    """
    from omnicrawler.core import runtime_paths

    monkeypatch.setattr(runtime_paths, "portable_data_root", lambda: tmp_path)
    runtime_paths.portable_data_root.cache_clear = lambda: None  # type: ignore[attr-defined]
    yield tmp_path


def test_save_then_load_roundtrip(isolated_root: Path) -> None:
    ams.save_app_sources(
        [
            {
                "url": "https://a.example/index",
                "trust": "",
                "kind": "community",
                "priority": 10,
                "enabled": True,
            }
        ]
    )
    loaded = ams.load_app_sources()
    assert [s["url"] for s in loaded] == ["https://a.example/index"]
    assert loaded[0]["priority"] == 10
    assert loaded[0]["enabled"] is True


def test_missing_file_is_empty_not_an_error(isolated_root: Path) -> None:
    # 没配过源 ⇒ 空表。绝不能抛：源管理界面必须永远能打开。
    assert ams.load_app_sources() == []


def test_corrupt_file_is_empty_not_an_error(isolated_root: Path) -> None:
    path = ams.app_sources_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("- 这不是映射\n- 只是一串列表\n", encoding="utf-8")
    assert ams.load_app_sources() == []


def test_merge_keeps_project_only_sources(isolated_root: Path) -> None:
    """应用级 + 项目级合并 ⇒ 两边独有的都不能丢（老用户升级后不会突然少源）。"""
    app_sources = [
        {"url": "https://app.example/x", "trust": "", "kind": "community", "priority": 5, "enabled": True}
    ]
    project = [
        {"url": "https://proj.example/y", "trust": "", "kind": "curated", "priority": 0, "enabled": True}
    ]
    merged = ams.merge_sources(app_sources, project)
    assert [s["url"] for s in merged] == ["https://app.example/x", "https://proj.example/y"]


def test_merge_prefers_app_level_for_same_url(isolated_root: Path) -> None:
    """同 URL 以应用级为准 —— 用户在应用级界面上的显式选择优先。"""
    app_sources = [
        {"url": "https://same.example", "trust": "", "kind": "community", "priority": 5, "enabled": True}
    ]
    project = [
        {"url": "https://same.example", "trust": "", "kind": "curated", "priority": 0, "enabled": False}
    ]
    merged = ams.merge_sources(app_sources, project)
    assert len(merged) == 1
    assert merged[0]["kind"] == "community"
    assert merged[0]["enabled"] is True


def test_dialog_opens_without_any_project_config(isolated_root: Path) -> None:
    """**装配层判据**：没有已保存的项目配置时，源管理对话框必须仍然能打开并添加源。

    回归事故：原先 ``_open_sources_dialog`` 在 ``config_path`` 缺失时
    直接弹「项目配置尚未保存」并 return —— 用户点「管理源…」什么窗口都看不到。
    只测 ``save_app_sources`` 抓不到这个缺陷，必须穿过真实对话框。
    """
    pytest.importorskip("PySide6.QtWidgets")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from omnicrawler.gui.views.market_sources_dialog import MarketSourcesDialog

    app = QApplication.instance() or QApplication([])
    dialog = MarketSourcesDialog(None)  # 关键：没有任何项目配置
    try:
        assert dialog._config_path is None
        assert dialog._list.count() == 0
        dialog._url_edit.setText("https://no-project.example/index")
        dialog._on_add()
        app.processEvents()
        assert dialog._list.count() == 1, "没有项目配置时也必须能添加应用级源"
    finally:
        dialog.deleteLater()

    assert [s["url"] for s in ams.load_app_sources()] == [
        "https://no-project.example/index"
    ]
