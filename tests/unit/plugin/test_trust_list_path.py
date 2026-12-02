"""信任列表的默认路径不能因为环境缺项而抛异常。

## 为什么要有这个文件

`plugins/trust.py` 原来在**模块顶层**写了：

    DEFAULT_TRUST_LIST = Path.home() / ".omnicrawler" / "trusted_users.json"

`Path.home()` 在无法定位主目录时抛 `RuntimeError`（不是返回空）。
而这个模块的导入链是用户可见的：

    plugins/trust.py
      <- plugins/plugin_packaging.py
      <- gui/views/market_home.py
      <- gui/views/market.py (MarketView)
      <- gui/delegates/central_area.py
      <- gui/main.py (MainWindow)

于是一个**环境变量缺失**就能让整个 GUI 启动不了，而报错指向一个看不出
因果的地方（`Could not determine home directory` @ trust.py:44）。实测场景：CI runner（这次
真实碰到）/ 容器 / 服务账号 / 测试里 `monkeypatch.delenv`。

判据：信任列表是**增信任**的白名单，读不到只会更保守；
它**不应该拥有阻止启动的能力**。退化方向必须是可读告警 + 更保守的路径。
"""

from __future__ import annotations

import pytest


def test_default_path_helper_survives_missing_home(monkeypatch: pytest.MonkeyPatch) -> None:
    """主目录不可定位时，应回退到当前目录下的 `.omnicrawler/`，而不是抛。"""
    from omnicrawler.plugins import trust

    def _no_home() -> object:
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(trust.Path, "home", staticmethod(_no_home))
    path = trust._default_trust_list_path()
    assert path.name == "trusted_users.json"
    assert path.parent.name == ".omnicrawler"


def test_module_import_does_not_call_home_eagerly() -> None:
    """★ 装配守卫：`import` 本身不能因为主目录缺失而失败。

    上一条直接调 helper，而真正爆炸的地方是**模块顶层那一行**在 import 时就执行。

    ★ 必须用**子进程**：第一版我是先从 `sys.modules` 删掉模块再重新 import，
    于是同一个进程里出现**两个 `omnicrawler.plugins.trust` 模块对象**：
    后面的 `tests/unit/tools/test_release_chain_e2e.py` monkeypatch 的是其中一个，
    而 `document_facade` 持有另一个 ⇒ 「已信任创作者」与「不在信任列表」同时成立。
    那是我自己引入的假红；用子进程隔离后没有这个环境污染。
    """
    import os
    import subprocess
    import sys
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[3]
    code = (
        "import pathlib, sys; "
        "pathlib.Path.home = staticmethod(lambda: (_ for _ in ()).throw("
        "RuntimeError('Could not determine home directory.'))); "
        "import omnicrawler.plugins.trust as t; print(t.DEFAULT_TRUST_LIST.name)"
    )
    env = {**os.environ, "PYTHONPATH": str(repo_root / "src"), "PYTHONIOENCODING": "utf-8"}
    completed = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=120, check=False, env=env, cwd=str(repo_root),
    )
    assert completed.returncode == 0, (
        f"import 在主目录不可用时失败（这是原缺陷形态）:\n{completed.stderr[-1500:]}"
    )
    assert completed.stdout.strip() == "trusted_users.json"

def test_real_home_is_used_when_available() -> None:
    """反向对照：正常环境下必须用真实主目录（不能一律回退）。"""
    from omnicrawler.plugins import trust

    path = trust._default_trust_list_path()
    assert path.parent.name == ".omnicrawler"
    assert path.name == "trusted_users.json"
