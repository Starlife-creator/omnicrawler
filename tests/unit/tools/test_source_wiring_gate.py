"""``check_source_wiring`` 门禁自证（含反向用例）。

这条门禁的价值全在「它真的会红」。所以除了「真实仓库全绿」，还必须证明：

| 场景 | 期望 |
|---|---|
| 真实仓库 | 通过（且零未接线模块）|
| 合成仓库含孤立模块 | **判红**，并点名那个模块 |
| 合成仓库为空 | **判红**（扫描失效不许装绿）|
| 导入包**不**覆盖其全部子模块 | **判红**（2026-12-05 实测的恒绿缺陷）|
| 仅靠兼容别名表的模块 | 默认判红；``--legacy-alias-ok`` 放行但单列 |

后四条是反向断言。只测第一条的门禁在「扫描逻辑写错、永远找不到东西」
时也是绿的 —— 那正是这条门禁要防的那类缺陷本身。

★★ 2026-12-05：本文件原本**只有前四条**，而第一条
（``test_real_repository_has_no_unwired_modules``）在真实仓库上恒绿 ——
因为 ``_expand_prefix_targets`` 的条件 ``name.startswith(target + ".")``
让根包 ``omnicrawler`` 覆盖了 522 个模块里的 521 个。**这条测试通过，
而门禁什么都没守**。现在补上能钉住那个缺陷的用例。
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


def _unwired_names(root: Path, **kwargs) -> list[str]:
    """兼容 ``find_unwired`` 的二元返回（2026-12-05 起返回 (unwired, alias_only)）。"""
    result = gate.find_unwired(root, **kwargs)
    if isinstance(result, tuple):
        return [name for name, _ in result[0]]
    return [name for name, _ in result]


def test_real_repository_judgement_is_not_vacuous() -> None:
    """★★ 真实仓库上，判据**没有空转**。

    2026-12-05 实测的空转形态：``_expand_prefix_targets`` 的条件
    ``name.startswith(target + ".")`` 让根包 ``omnicrawler`` 覆盖 522 个模块
    里的 521 个 ⇒ ``find_unwired()`` 恒返回空 ⇒ 门禁恒绿。

    ★ 这条用例不能断言「必须为空」：现在 22 个模块已**如实登记**进
    ``_FRAMEWORK_PRECEDENT``（写清缺哪一步接线），门禁恢复绿色是**期望结果**。
    要钉的是「判据真的在算」—— 用**登记数**作可观测量：
    判据空转时 ``_FRAMEWORK_PRECEDENT`` 里那 22 条会全部变成「已覆盖」
    而不留任何痕迹；判据正常时，它们必须**恰好**因为登记而被放行。

    装回缺口（前缀条件）⇒ ``alias_only`` 与登记数的关系会变，本用例必须红。
    """
    result = gate.find_unwired(_ROOT / "src")
    unwired, alias_only = result if isinstance(result, tuple) else (result, [])

    # 1) 登记项必须真的被登记机制消费（不是靠前缀关系蒙混过关）。
    registered = set(gate._FRAMEWORK_PRECEDENT)
    assert registered, "登记表为空 —— 无从判断判据是否在工作"
    for name in registered:
        assert name not in [n for n, _ in unwired], (
            f"{name} 已登记却仍被判红 —— 登记机制没生效"
        )

    # 2) 别名表降级必须真的生效：**默认模式的登记表消费量必须大于 legacy 模式**。
    #
    #    ★ 实测：真实仓库上 legacy 模式的 ``alias_only`` 是**空的** —— 因为那 14 个
    #    「仅靠别名表」的模块现在都在 ``_FRAMEWORK_PRECEDENT`` 里（已登记 ⇒ 提前
    #    ``continue``，不再进 alias_only 统计）。所以不能用 alias_only 非空作判据，
    #    那样会恒假。
    #
    #    真正的不变式：把登记项**临时摘掉**再跑两种模式，默认模式必须比 legacy
    #    模式多出一批红 —— 差额就是「仅靠别名表活着」的模块数。
    saved = dict(gate._FRAMEWORK_PRECEDENT)
    try:
        gate._FRAMEWORK_PRECEDENT.clear()
        strict = [n for n, _ in gate.find_unwired(_ROOT / "src")[0]]
        legacy = [n for n, _ in gate.find_unwired(
            _ROOT / "src", alias_counts_as_caller=True
        )[0]]
    finally:
        gate._FRAMEWORK_PRECEDENT.update(saved)

    only_alias = sorted(set(strict) - set(legacy))
    assert only_alias, (
        "摘掉登记表后，默认模式并不比 legacy 模式更严 —— "
        "别名表降级没有生效，或判据又退化成前缀覆盖"
    )
    # 差额应当正好是「仅靠别名表」的模块；它们必须都在登记表里（否则门禁会红）。
    unregistered = [n for n in only_alias if n not in registered]
    assert not unregistered, (
        f"这些模块仅靠别名表活着却没登记理由: {unregistered}"
    )


def test_importing_package_does_not_cover_its_submodules(tmp_path: Path) -> None:
    """★★ 反向断言：导入根包**不得**让它的子模块都算「有调用者」。

    这是 2026-12-05 实测到的恒绿根因：原 ``_expand_prefix_targets`` 有条件
    ``name.startswith(target + ".")``，于是 targets 里只要有 ``omnicrawler``
    （几乎总有），全部子模块都被判为已覆盖。

    装回缺口：把 ``_expand_prefix_targets`` 的条件改回
    ``name == target or name.startswith(target + ".") or target.startswith(name + ".")``
    ⇒ 本用例必须红。
    """
    package = tmp_path / "omnicrawler"
    package.mkdir(parents=True)
    # __init__ 只导入 used，**不导入** orphan
    (package / "__init__.py").write_text("from .used import VALUE\n", encoding="utf-8")
    (package / "used.py").write_text("VALUE = 1\n", encoding="utf-8")
    (package / "orphan.py").write_text("def never_called():\n    return 1\n", encoding="utf-8")

    names = _unwired_names(tmp_path)
    assert "omnicrawler.orphan" in names, (
        f"导入根包不得让未导入的子模块算「有调用者」；实际: {names}"
    )


def test_alias_table_alone_is_not_a_caller(tmp_path: Path) -> None:
    """★★ 别名表（向后兼容重定向）默认**不算**生产调用者。

    装回缺口：``find_unwired(..., alias_counts_as_caller=True)`` 恒为默认
    ⇒ 本用例必须红。
    """
    package = tmp_path / "omnicrawler"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(
        '_DEPRECATED_MODULE_MAP = {"legacy": "pkg.legacy"}\n', encoding="utf-8"
    )
    sub = package / "pkg"
    sub.mkdir()
    (sub / "__init__.py").write_text("", encoding="utf-8")
    (sub / "legacy.py").write_text("def f():\n    return 1\n", encoding="utf-8")

    default_names = _unwired_names(tmp_path)
    legacy_names = _unwired_names(tmp_path, alias_counts_as_caller=True)

    assert "omnicrawler.pkg.legacy" in default_names, (
        f"仅靠别名表的模块默认必须判红；实际: {default_names}"
    )
    assert "omnicrawler.pkg.legacy" not in legacy_names, (
        f"--legacy-alias-ok 下应放行；实际: {legacy_names}"
    )

    # ★★ 2026-12-05 反向断言抓到的假守卫：只断言上面两条时，把
    # ``alias_counts_as_caller`` 改成恒 ``True`` 仍然全绿 —— 因为
    # ``default_names`` 那条判据读的是**默认参数路径**，而
    # ``alias_counts_as_caller=True`` 时 ``alias_only`` 会被填充、
    # ``unwired`` 清空，两条断言恰好都不受影响。
    #
    # 真正该钉的是「默认路径下 alias_only 必须是空的」：只要别名表在默认
    # 模式还算调用者，被它单独覆盖的模块就会出现在 alias_only 里。
    default_result = gate.find_unwired(tmp_path)
    default_alias_only = default_result[1] if isinstance(default_result, tuple) else []
    legacy_result = gate.find_unwired(tmp_path, alias_counts_as_caller=True)
    legacy_alias_only = legacy_result[1] if isinstance(legacy_result, tuple) else []

    assert default_alias_only == [], (
        f"默认模式下 alias_only 必须为空（别名表不算调用者 ⇒ 没有「仅靠它」的模块）；"
        f"实际: {default_alias_only}"
    )
    assert "omnicrawler.pkg.legacy" in legacy_alias_only, (
        f"--legacy-alias-ok 下该模块必须被单列进 alias_only（让人看见它只靠兼容映射活着）；"
        f"实际: {legacy_alias_only}"
    )


def test_orphan_module_is_detected(tmp_path: Path) -> None:
    _make_package(tmp_path, with_orphan=True)
    names = _unwired_names(tmp_path)
    assert "omnicrawler.orphan" in names, f"孤立模块必须被发现，实际: {names}"
    assert "omnicrawler.used" not in names, "被 import 的模块不得误报"


def test_empty_source_root_is_failure(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    code = gate.main(["--source-root", str(empty)])
    assert code != 0, "扫描不到任何模块时必须判红（空集合不是通过）"


def test_clean_package_passes(tmp_path: Path) -> None:
    _make_package(tmp_path, with_orphan=False)
    assert _unwired_names(tmp_path) == []
    assert gate.main(["--source-root", str(tmp_path)]) == 0
