"""``check_source_wiring`` 门禁自证（含反向用例）。

这条门禁的价值全在「它真的会红」。所以除了「真实仓库全绿」，还必须证明：

| 场景 | 期望 |
|---|---|
| 真实仓库 | 通过（且零未接线模块）|
| 合成仓库含孤立模块 | **判红**，并点名那个模块 |
| 合成仓库为空 | **判红**（扫描失效不许装绿）|

后两条是反向断言。只测第一条的门禁在「扫描逻辑写错、永远找不到东西」
时也是绿的 —— 那正是这条门禁要防的那类缺陷本身。
"""

from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from tools.gates import check_source_wiring as gate  # noqa: E402


def _make_package(root: Path, *, with_orphan: bool) -> None:
    package = root / "omnicrawler"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "used.py").write_text("VALUE = 1\n", encoding="utf-8")
    (package / "user.py").write_text("from .used import VALUE\n", encoding="utf-8")
    # 合成的「干净」包必须自己在 __init__ 里引用 user，否则 user 本身就是孤立模块
    # （第一版漏了这一步，测试当场把 user.py 报成未接线 —— 判据是对的，样本写错了）
    (package / "__init__.py").write_text("from .user import VALUE\n", encoding="utf-8")
    if with_orphan:
        (package / "orphan.py").write_text("def never_called():\n    return 1\n", encoding="utf-8")


def test_real_repository_has_no_unwired_modules() -> None:
    unwired = gate.find_unwired(_ROOT / "src")
    assert unwired == [], f"出现零调用模块（应接线或登记理由）: {[name for name, _ in unwired]}"


def test_orphan_module_is_detected(tmp_path: Path) -> None:
    _make_package(tmp_path, with_orphan=True)
    unwired = gate.find_unwired(tmp_path)
    names = [name for name, _ in unwired]
    assert "omnicrawler.orphan" in names, f"孤立模块必须被发现，实际: {names}"
    assert "omnicrawler.used" not in names, "被 import 的模块不得误报"


def test_empty_source_root_is_failure(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    code = gate.main(["--source-root", str(empty)])
    assert code != 0, "扫描不到任何模块时必须判红（空集合不是通过）"


def test_clean_package_passes(tmp_path: Path) -> None:
    _make_package(tmp_path, with_orphan=False)
    assert gate.find_unwired(tmp_path) == []
    assert gate.main(["--source-root", str(tmp_path)]) == 0
