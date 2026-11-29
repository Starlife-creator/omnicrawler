"""用户在「浏览器内核」页选的内核必须写进**项目配置**（端到端接线守卫）。

## 接线前的两处断点（2026-11-29）

```
browser_kernels 页选 firefox
  → 写 QSettings "browser/kernel_family"     ← 本机偏好，不是项目配置
  → emit kernel_selected
  → component_manager 只把它再 emit 一次       ← 断点：没有最终消费者
而 resolve_browser_runtime() 读的是项目配置 browser.kernel_family
```

⇒ 用户在界面上「换了内核」，**对抓取从未生效**。

## 判据

| 场景 | 期望 |
|---|---|
| 已保存的项目配置 | 写进 ``browser.kernel_family`` 并**落盘** |
| 尚未保存的新项目 | 内存里生效 + 提示「保存后持久化」，**不**尝试落盘 |
| 没有项目配置 | 提示只在本次会话生效，不崩 |
| 空串（auto）| 写空串而不是删除键（两种表达等价，保留键更可读）|

★ 为什么不写 QSettings：项目配置要能在 CLI / 另一台机器复现同一次抓取。
渲染引擎影响产物，留在本机偏好会让同一条命令在两台机器上跑出不同结果。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("PySide6")

from omnicrawler.gui.views.market import MarketView  # noqa: E402


class _Config:
    """最小可用的 AppConfig 替身（只提供 handler 用到的三个字段）。"""

    def __init__(self, path: Path | None, passthrough: dict[str, Any] | None = None) -> None:
        self.path = path
        self.passthrough = passthrough if passthrough is not None else {}


def _panel(config: Any) -> MarketView:
    panel = MarketView.__new__(MarketView)  # 只测 handler，不构造整棵树
    panel._app_config = config
    return panel


def test_writes_kernel_family_into_project_config(tmp_path: Path, monkeypatch) -> None:
    """已保存的项目配置：写进 browser.kernel_family 并落盘。"""
    config_path = tmp_path / "c.yaml"
    config = _Config(config_path, {"browser": {"kernel_family": ""}})
    panel = _panel(config)

    saved: list[Any] = []
    monkeypatch.setattr(
        "omnicrawler.gui.core.config_serializer.save_yaml",
        lambda cfg, path: saved.append((cfg, path)),
    )
    # Toast 不影响判据，替换成 no-op
    from omnicrawler.gui.widgets import toast as toast_module

    monkeypatch.setattr(toast_module.ToastManager, "instance", classmethod(lambda cls: _NoToast()))

    panel._on_kernel_selected("firefox")

    assert config.passthrough["browser"]["kernel_family"] == "firefox"
    assert saved, "必须落盘（否则只是内存生效）"


def test_unsaved_project_keeps_it_in_memory_only(tmp_path: Path, monkeypatch) -> None:
    """尚未保存的新项目：内存生效，但不尝试落盘（没有路径）。"""
    config = _Config(None, {"browser": {}})
    panel = _panel(config)

    saved: list[Any] = []
    monkeypatch.setattr(
        "omnicrawler.gui.core.config_serializer.save_yaml",
        lambda cfg, path: saved.append((cfg, path)),
    )
    from omnicrawler.gui.widgets import toast as toast_module

    monkeypatch.setattr(toast_module.ToastManager, "instance", classmethod(lambda cls: _NoToast()))

    panel._on_kernel_selected("webkit")
    assert config.passthrough["browser"]["kernel_family"] == "webkit"
    assert not saved, "没有配置路径时不得尝试落盘"


def test_missing_config_does_not_crash(monkeypatch) -> None:
    panel = _panel(None)
    from omnicrawler.gui.widgets import toast as toast_module

    monkeypatch.setattr(toast_module.ToastManager, "instance", classmethod(lambda cls: _NoToast()))
    panel._on_kernel_selected("firefox")  # 不抛即通过


def test_empty_family_is_stored_as_auto(tmp_path: Path, monkeypatch) -> None:
    """空串 = auto；保留键比删键更可读，也便于用户看到「这里可配」。"""
    config = _Config(tmp_path / "c.yaml", {"browser": {"kernel_family": "firefox"}})
    panel = _panel(config)
    from omnicrawler.gui.widgets import toast as toast_module

    monkeypatch.setattr(toast_module.ToastManager, "instance", classmethod(lambda cls: _NoToast()))
    monkeypatch.setattr(
        "omnicrawler.gui.core.config_serializer.save_yaml", lambda cfg, path: None
    )
    panel._on_kernel_selected("")
    assert config.passthrough["browser"]["kernel_family"] == ""


class _NoToast:
    def info(self, *_a: Any, **_k: Any) -> None: ...
    def success(self, *_a: Any, **_k: Any) -> None: ...
    def warning(self, *_a: Any, **_k: Any) -> None: ...
